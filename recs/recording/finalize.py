"""Build common recording documents from capture evidence."""

import hashlib
import json
from pathlib import Path
from typing import Annotated

import soundfile
import tyro
from pydantic import BaseModel, ValidationError
from reccy.configuration.settings import write_text_atomically
from reccy.runtime import logging
from reccy.runtime.files import write_record
from ufor.assets import Asset
from ufor.codec import score_toml
from ufor.contribution import Contribution, ContributionFile
from ufor.journal import apply_file_event, audio_stream_parts, stored_count
from ufor.recording import (
    AudioFragment,
    AudioStream,
    EventFragment,
    EventStream,
    Gap,
    GapReason,
    MusicianAssignmentObservation,
    Recording,
    RecordingScore,
    UnfinishedFile,
    stream_outputs,
)
from ufor.streams import AudioType
from ufor.time import Rate, Timebase

from ..base.errors import RecsError
from ..musicians import SourceMusician, remove_assignment, replace_assignment
from . import session_record
from .files import asset_content, asset_path, sealed_asset, verify_events
from .losses import preserve_audio_losses
from .read import read_recording

LOGGER = logging.get_logger(__name__)


class FinalizeSession(BaseModel, frozen=True):
    """Hash and inspect a stopped recording and write its content index."""

    session: Annotated[Path, tyro.conf.Positional]


def main(argv: list[str] | None = None) -> int:
    config = tyro.cli(FinalizeSession, args=argv, prog='recs session finalize')
    print(finalize_recording(config.session / 'session-record.jsonl'))
    return 0


def read_capture_entries(
    journal: Path,
) -> tuple[list[session_record.Record], list[str]]:
    entries, errors = session_record.read_entries(journal)
    notes: list[str] = []
    if errors:
        # Only malformed JSON at the physical final line is recoverable. A
        # complete but invalid final record is still a schema error.
        recoverable = False
        if len(errors) == 1 and 'truncated final line' in errors[0]:
            try:
                json.loads(journal.read_text().splitlines()[-1])
            except json.JSONDecodeError:
                recoverable = True
        if not recoverable:
            raise RecsError('; '.join(errors))
        notes.append(
            'Original journal has a truncated final line; '
            'original capture is incomplete.'
        )
    if not entries or not isinstance(entries[0], session_record.SessionHeader):
        raise RecsError('Recording finalization requires a session header')
    for note in notes:
        LOGGER.warning('%s: %s', journal, note)
    return entries, notes


def prepare_recording(
    journal: Path,
    entries: list[session_record.Record] | None = None,
    *,
    verify_files: bool = True,
) -> tuple[RecordingScore, list[str]]:
    root = journal.absolute().parent
    if entries is None:
        entries, notes = read_capture_entries(journal)
    else:
        notes = []
    if not entries or not isinstance(entries[0], session_record.SessionHeader):
        raise RecsError('Recording finalization requires a session header')
    header = entries[0]
    footer = (
        entries[-1]
        if isinstance(entries[-1], session_record.SessionFooter) and not notes
        else None
    )
    opened: dict[
        tuple[str, str], session_record.AudioFileRecord | session_record.EventFileRecord
    ] = {}
    starts: dict[
        tuple[str, str], session_record.AudioFileRecord | session_record.EventFileRecord
    ] = {}
    finishes: list[session_record.AudioFileRecord | session_record.EventFileRecord] = []
    for entry in entries:
        if not isinstance(
            entry, session_record.AudioFileRecord | session_record.EventFileRecord
        ):
            continue
        key = entry.stream_id, entry.path
        if entry.type == 'file_finished' and key in starts:
            raise RecsError('Duplicate finished file identity in session record')
        try:
            start = apply_file_event(
                opened, entry.type, entry.stream_id, entry.path, entry
            )
        except ValueError as error:
            raise RecsError(str(error)) from error
        if entry.type == 'file_finished':
            if start is None:
                raise RecsError(f'Expected exactly one file start for {entry.path}')
            starts[key] = start
            finishes.append(entry)
    unfinished = list(opened.values())
    if unfinished:
        notes.append(
            f'{len(unfinished)} unfinished files are listed explicitly; '
            'no payload is claimed for them and the candidate remains open.'
        )
        footer = None
    original = sealed_asset(
        journal,
        root,
        'original-journal',
        f'recs-session-v{entries[0].version}',
        hash_files=verify_files,
        inspect_files=verify_files,
    )
    assets: list[Asset] = [original]
    streams: list[AudioStream | EventStream] = []
    clocks: list[Timebase] = []
    observations = [
        e.observation for e in entries if isinstance(e, session_record.ClockRecord)
    ]
    for entry in entries:
        if isinstance(entry, session_record.ClockRecord):
            clocks.extend(entry.timebases)
    timelines: dict[str, list[session_record.AudioTimelineRecord]] = {}
    device_rates: dict[str, int] = {}
    for entry in entries:
        if isinstance(entry, session_record.AudioTimelineRecord):
            timelines.setdefault(entry.stream_id, []).append(entry)
        if (
            isinstance(entry, session_record.EventRecord)
            and entry.type == 'source_online'
            and entry.clock_id is not None
            and entry.sample_rate is not None
        ):
            if (
                entry.clock_id in device_rates
                and device_rates[entry.clock_id] != entry.sample_rate
            ):
                raise RecsError(f'Device clock changes sample rate: {entry.clock_id}')
            device_rates[entry.clock_id] = entry.sample_rate

    for source_id in dict.fromkeys(f.stream_id for f in finishes):
        identity = 'stream-' + hashlib.sha256(source_id.encode()).hexdigest()[:16]
        files = [f for f in finishes if f.stream_id == source_id]
        audio: list[AudioFragment] = []
        events: list[EventFragment] = []
        descriptions: list[tuple[int, int, list[int] | None]] = []
        for finished in files:
            started = starts[source_id, finished.path]
            if type(started) is not type(finished):
                raise RecsError(f'File lifecycle metadata disagrees: {finished.path}')
            path = root / finished.path
            asset_id = (
                'asset-' + hashlib.sha256(finished.path.encode()).hexdigest()[:16]
            )
            format = (
                path.suffix.removeprefix('.').lower()
                if isinstance(finished, session_record.AudioFileRecord)
                else finished.format
            )
            asset = sealed_asset(
                path,
                root,
                asset_id,
                format,
                hash_files=verify_files,
                inspect_files=verify_files,
            )
            relative_path = asset_path(asset)
            assets.append(asset)
            try:
                quantity = stored_count(header.version, finished.quantity_count)
            except ValueError as error:
                raise RecsError(f'{error}: {finished.path}') from error
            if isinstance(finished, session_record.AudioFileRecord):
                assert isinstance(started, session_record.AudioFileRecord)
                if started.clock_id != finished.clock_id:
                    raise RecsError(f'Audio clock changes within {finished.path}')
                if started.frame_count is None or finished.frame_count is None:
                    raise RecsError(
                        f'Audio has no native frame interval: {finished.path}'
                    )
                if not finished.audio_spans and (
                    finished.frame_count - started.frame_count != quantity
                ):
                    raise RecsError(
                        f'Audio frame interval disagrees with count: {finished.path}'
                    )
                source_channels = finished.source_channels or started.source_channels
                rate = (
                    finished.sample_rate
                    or started.sample_rate
                    or device_rates.get(finished.clock_id)
                )
                channels = (
                    finished.channels
                    or started.channels
                    or (len(source_channels) if source_channels else None)
                )
                frames = quantity
                if verify_files or rate is None or channels is None:
                    info = soundfile.info(path)
                    rate, channels, frames = info.samplerate, info.channels, info.frames
                descriptions.append(
                    (
                        rate,
                        channels,
                        source_channels,
                    )
                )
                if finished.audio_spans:
                    offset = 0
                    for span in finished.audio_spans:
                        if span.asset_start != offset:
                            raise RecsError(
                                f'Audio spans do not cover the payload: {relative_path}'
                            )
                        offset += span.count
                    if offset != frames or offset != quantity:
                        raise RecsError(
                            f'Audio span count disagrees with payload: {relative_path}'
                        )
                    audio.extend(
                        AudioFragment(asset=asset.name, **s.model_dump())
                        for s in finished.audio_spans
                    )
                elif frames == quantity:
                    audio.append(
                        AudioFragment(
                            asset=asset.name,
                            start=started.frame_count,
                            count=frames,
                        )
                    )
                else:
                    raise RecsError(
                        f'Audio payload count disagrees with capture: {relative_path}'
                    )
            else:
                assert isinstance(finished, session_record.EventFileRecord)
                assert isinstance(started, session_record.EventFileRecord)
                if (
                    finished.timebase != started.timebase
                    or finished.format != 'recs_events'
                ):
                    raise RecsError(
                        f'Event clock or encoding disagrees: {finished.path}'
                    )
                clocks.append(finished.timebase)
                events.append(
                    EventFragment(
                        asset=asset.name,
                        event_count=quantity,
                        timing='recs_events',
                        start=finished.start_tick,
                        end=finished.end_tick,
                        observed_opened_at=started.timestamp,
                        timing_source=finished.timing_source,
                    )
                )
        if isinstance(files[0], session_record.EventFileRecord):
            if any(
                not isinstance(f, session_record.EventFileRecord)
                or f.timebase != files[0].timebase
                for f in files
            ):
                raise RecsError(f'Event clock changes within {source_id}')
            streams.append(
                EventStream(
                    name=identity,
                    source_id=source_id,
                    event_schema='recs_events',
                    event_kind=files[0].media_type,
                    timebase=files[0].timebase.name,
                    fragments=events,
                )
            )
            continue
        assert isinstance(files[0], session_record.AudioFileRecord)
        if any(
            not isinstance(f, session_record.AudioFileRecord)
            or f.clock_id != files[0].clock_id
            for f in files
        ):
            raise RecsError(f'Audio clock changes within {source_id}')
        if any(d != descriptions[0] for d in descriptions):
            raise RecsError(f'Audio layout or sample rate changes within {source_id}')
        rate, channels, source_channels = descriptions[0]
        if header.version == 5:
            device_rate = device_rates.get(files[0].clock_id)
            if device_rate is None:
                if files[0].sample_rate is None:
                    raise RecsError(f'Audio stream has no device rate: {source_id}')
            elif device_rate != rate:
                raise RecsError(
                    f'Audio payload rate disagrees with device: {source_id}'
                )
            else:
                rate = device_rate
        clock = Timebase(name=files[0].clock_id, rate=Rate(numerator=rate))
        clocks.append(clock)
        audio.sort(key=lambda f: (f.start, f.count))
        ranges = [(f.start, f.count) for f in audio]
        audio = [
            f.model_copy(update={'variant_group': f'range-{f.start}-{f.count}'})
            if ranges.count((f.start, f.count)) > 1
            else f
            for f in audio
        ]
        gaps: list[Gap] = []
        end = 0
        intervals = sorted([(f.start, f.start + f.count) for f in audio])
        for start, finish in intervals:
            if start > end:
                gaps.append(Gap(start=end, end=start, reason=GapReason.unknown))
            end = max(end, finish)
        if captures := timelines.get(source_id):
            if any(t.clock_id != clock.name for t in captures):
                raise RecsError(f'Audio timeline clock disagrees: {source_id}')
            end = max(end, *(t.end for t in captures))
            gaps = recorded_gaps(end, audio, captures)
        labels = (
            [f'input-{i}' for i in source_channels]
            if source_channels
            else [f'channel-{i}' for i in range(channels)]
        )
        if len(labels) != channels:
            raise RecsError(
                f'Source channel labels disagree with audio width: {source_id}'
            )
        source_name, track_name = audio_stream_parts(source_id)
        source_name = files[0].source or source_name
        track_name = files[0].track_name or track_name
        streams.append(
            AudioStream(
                name=identity,
                source_id=source_id,
                source_name=source_name,
                track_name=track_name,
                stream=AudioType(timebase=clock.name, channels=labels),
                end=end,
                fragments=audio,
                gaps=gaps,
            )
        )
    notes.append(
        'Media files are unchanged. '
        'Original stream IDs and native frame positions are retained.'
    )
    notes.append(
        'Gap causes and clock relationships are retained only where '
        'capture evidence establishes them.'
    )
    for source_id, captures in timelines.items():
        timeline = captures[-1]
        if any(s.source_id == source_id for s in streams):
            continue
        identity = 'stream-' + hashlib.sha256(source_id.encode()).hexdigest()[:16]
        rate = device_rates.get(timeline.clock_id, timeline.sample_rate)
        if rate is None:
            raise RecsError(f'Audio timeline has no device rate: {source_id}')
        clock = Timebase(name=timeline.clock_id, rate=Rate(numerator=rate))
        source_name, track_name = audio_stream_parts(source_id)
        clocks.append(clock)
        streams.append(
            AudioStream(
                name=identity,
                source_id=source_id,
                source_name=source_name,
                track_name=track_name,
                stream=AudioType(
                    timebase=clock.name,
                    channels=[f'input-{i}' for i in timeline.source_channels],
                ),
                end=timeline.end,
                gaps=recorded_gaps(timeline.end, [], captures),
            )
        )
    unique_clocks: dict[str, Timebase] = {}
    for clock in clocks:
        if clock.name in unique_clocks and unique_clocks[clock.name] != clock:
            raise RecsError(f'Conflicting clock score: {clock.name}')
        unique_clocks[clock.name] = clock
    document = RecordingScore(
        name=header.session_id
        or asset_content(original).sha256
        or hashlib.sha256(header.model_dump_json().encode()).hexdigest(),
        title=root.name,
        assets=assets,
        outputs=stream_outputs(streams),
        timebases=list(unique_clocks.values()),
        body=Recording(
            state='sealed' if footer else 'open',
            project_name=header.project_name,
            started_at=header.started_at,
            ended_at=footer.ended_at if footer else None,
            observed_duration_seconds=footer.duration_seconds if footer else None,
            journal=original.name,
            clock_observations=observations,
            musician_assignments=_musician_assignment_observations(entries, header),
            streams=streams,
            unfinished_files=[
                UnfinishedFile(
                    source_id=f.stream_id,
                    journal_path=f.path,
                    observed_opened_at=f.timestamp,
                )
                for f in unfinished
            ],
            continued_from=str(Path(header.continued_from).with_name('recording.toml'))
            if header.continued_from
            else None,
            continued_at=[
                str(Path(e.continued_at).with_name('recording.toml'))
                for e in entries
                if isinstance(e, session_record.EventRecord) and e.continued_at
            ],
        ),
    )
    paths = {a.name: root / asset_path(a) for a in assets}
    for stream in streams:
        if verify_files and isinstance(stream, EventStream):
            verify_events(stream, paths)
    return preserve_audio_losses(document, entries), notes


def finalize_recording(journal: Path) -> Path:
    path = journal.parent / 'recording.toml'
    if path.is_file():
        document = read_recording(path)
        original = next(
            (a for a in document.assets if a.name == document.body.journal), None
        )
        if original is None or asset_path(original) != journal.name:
            raise RecsError('Existing index refers to a different capture journal')
        prepared, _ = prepare_recording(journal)
        measured = {asset_path(a): asset_content(a) for a in prepared.assets}
        assets: list[Asset] = []
        for asset in document.assets:
            relative = asset_path(asset)
            if relative not in measured:
                measured[relative] = asset_content(
                    sealed_asset(
                        path.parent / relative, path.parent, asset.name, asset.encoding
                    )
                )
            assets.append(asset.model_copy(update={'content': measured[relative]}))
        document = document.model_copy(update={'assets': assets})
        write_text_atomically(path, score_toml(document))
    else:
        document, _ = prepare_recording(journal)
        write_recording(journal, document)
    if document.body.state == 'sealed' and not document.body.continued_from:
        directory = journal.resolve().parent
        sidecar = directory.with_name(directory.name + '.contribution.json')
        contribution = Contribution(
            version=1,
            host='recs',
            run=document.name,
            files=[ContributionFile(role='session', path=directory.name)],
        )
        if sidecar.exists():
            if Contribution.model_validate_json(sidecar.read_bytes()) != contribution:
                raise RecsError(f'Recording saved, unrelated contribution at {sidecar}')
        else:
            write_record(sidecar, contribution)
    return path


def write_recording(journal: Path, document: RecordingScore) -> Path:
    """Persist a recording index without measuring or verifying its media."""
    path = journal.parent / 'recording.toml'
    with path.open('x') as target:
        target.write(score_toml(document))
    return path


def recorded_gaps(
    end: int,
    fragments: list[AudioFragment],
    timelines: list[session_record.AudioTimelineRecord],
) -> list[Gap]:
    known = [g for t in timelines for g in t.gaps]
    boundaries = sorted(
        {
            0,
            end,
            *(p for f in fragments for p in (f.start, f.start + f.count)),
            *(p for g in known for p in (g.start, g.end)),
        }
    )
    gaps: list[Gap] = []
    for start, finish in zip(boundaries, boundaries[1:], strict=False):
        if any(f.start <= start < f.start + f.count for f in fragments):
            continue
        reasons = {g.reason for g in known if g.start <= start < g.end}
        if len(reasons) > 1:
            raise RecsError('Conflicting capture gap observations')
        reason = next(iter(reasons), GapReason.unknown)
        if gaps and gaps[-1].end == start and gaps[-1].reason == reason:
            gaps[-1] = Gap(start=gaps[-1].start, end=finish, reason=reason)
        else:
            gaps.append(Gap(start=start, end=finish, reason=reason))
    return gaps


def _musician_assignment_observations(
    entries: list[session_record.Record], header: session_record.SessionHeader
) -> list[MusicianAssignmentObservation]:
    assignments = dict(header.channel_musicians or {})
    result: list[MusicianAssignmentObservation] = []

    def observe(source: str, timestamp: str, *, clear: bool = False) -> None:
        current = assignments.get(source, [])
        if clear or not current:
            result.append(
                MusicianAssignmentObservation(observed_at=timestamp, source_name=source)
            )
        result.extend(
            MusicianAssignmentObservation(
                observed_at=timestamp,
                source_name=source,
                musician=a.musician,
                channels=a.channels,
            )
            for a in current
        )

    for source in sorted(assignments):
        observe(source, header.started_at)
    for entry in entries:
        if not isinstance(entry, session_record.EventRecord):
            continue
        if entry.type == 'musician_assigned':
            if entry.source is None:
                raise RecsError('Musician assignment has no source')
            try:
                assignment = SourceMusician.model_validate(entry.value)
            except ValidationError as error:
                raise RecsError(f'Invalid musician assignment: {error}') from error
            previous = assignments.get(entry.source, [])
            replace_assignment(assignments, entry.source, assignment)
            observe(
                entry.source,
                entry.timestamp,
                clear=bool(previous and len(assignments[entry.source]) > 1),
            )
        elif entry.type == 'musician_removed_from_channels':
            if entry.source is None or not isinstance(entry.value, dict):
                raise RecsError('Musician removal has no source or value')
            name = entry.value.get('name')
            channels = entry.value.get('channels')
            previous = assignments.get(entry.source, [])
            assigned = {c for a in previous if a.musician == name for c in a.channels}
            if (
                not isinstance(name, str)
                or not assigned
                or not isinstance(channels, list)
                or any(type(c) is not int for c in channels)
                or not set(channels) <= assigned
            ):
                raise RecsError('Musician removal disagrees with its assignment')
            remove_assignment(assignments, entry.source, name, channels)
            observe(entry.source, entry.timestamp, clear=len(previous) > 1)
        elif entry.type == 'musician_deleted':
            if not isinstance(entry.value, dict) or not isinstance(
                entry.value.get('sources'), list
            ):
                raise RecsError('Musician deletion has no sources')
            name = entry.value.get('name')
            for source in entry.value['sources']:
                if (
                    not isinstance(name, str)
                    or not isinstance(source, str)
                    or not any(a.musician == name for a in assignments.get(source, []))
                ):
                    raise RecsError('Musician deletion disagrees with its assignment')
                previous_count = len(assignments[source])
                remove_assignment(assignments, source, name, [])
                observe(source, entry.timestamp, clear=previous_count > 1)
    return result
