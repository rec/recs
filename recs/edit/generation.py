"""Select input tracks and generate arrangement scores and automation."""

import re
from pathlib import Path

from pydantic import BaseModel, ConfigDict, TypeAdapter
from reccy.configuration import units
from ufor.arrangement import (
    Arrangement,
    ArrangementScore,
    Bus,
    BusRoute,
    Clip,
    ControlClip,
    Track,
)
from ufor.automation import (
    ArrangementGainTarget,
    Automation,
    AutomationScore,
    Interpolation,
    Quantity,
    TimelineCurve,
    TimelineSegment,
)
from ufor.control import Scope
from ufor.encoding import Format, Subtype
from ufor.interface import (
    ControlBinding,
    ControlType,
    MixBinding,
    Output,
    OutputSelection,
    Part,
)
from ufor.modulation import Unit
from ufor.recording import RecordingScore
from ufor.streams import AudioType, FileDestination
from ufor.time import Rate, Timebase

from recs.base.errors import RecsError
from recs.edit.inputs import SourceSpec, export_source
from recs.edit.schema import CommandKind


class InputTrack(BaseModel, frozen=True):
    label: str
    selectors: list[str]
    source: SourceSpec
    channels: int
    sample_rate: int
    frame_count: int

    model_config = ConfigDict(extra='forbid')


def unique_identifier(selector: str, existing: list[str]) -> str:
    base = re.sub('[^a-z0-9_-]+', '-', selector.lower()).strip('-_') or 'track'
    if not base[0].islower():
        base = f'track-{base}'
    candidate = base
    index = 2
    while candidate in existing:
        candidate = f'{base}-{index}'
        index += 1
    return candidate


def select_tracks(tracks: list[InputTrack], selectors: list[str]) -> list[InputTrack]:
    if not selectors:
        return tracks
    result: list[InputTrack] = []
    for selector in selectors:
        exact = [t for t in tracks if selector in t.selectors]
        if len(exact) == 1:
            result.append(exact[0])
            continue
        base, separator, text_channel = selector.rpartition(':')
        candidates = [t for t in tracks if base in t.selectors]
        if separator and text_channel.isdigit() and len(candidates) == 1:
            result.append(_mono_track(candidates[0], int(text_channel), selector))
            continue
        available = ', '.join(t.label for t in tracks)
        raise RecsError(
            f'Unknown channel selectors: {selector!r}; available: {available}'
        )
    return result


def _mono_tracks(track: InputTrack) -> list[InputTrack]:
    if track.channels == 1:
        return [track]
    return [
        _mono_track(track, channel, f'{track.label}:{channel}')
        for channel in range(1, track.channels + 1)
    ]


def _mono_track(track: InputTrack, channel: int, label: str) -> InputTrack:
    if not 1 <= channel <= track.channels:
        raise RecsError(
            f'Channel {channel} exceeds width {track.channels}: {track.label}'
        )
    source = track.source
    if source.record is not None:
        assert source.selector is not None
        source = source.model_copy(
            update={
                'selector': source.selector.model_copy(update={'channel': channel - 1})
            }
        )
    else:
        source = source.model_copy(update={'channels': [source.channels[channel - 1]]})
    return track.model_copy(
        update={'label': label, 'selectors': [label], 'source': source, 'channels': 1}
    )


def generate(
    operation: CommandKind,
    input_tracks: list[InputTrack],
    requested_selectors: list[str],
    start_seconds: float,
    end_seconds: float | None,
    intervals: list[str],
    output_format: Format | None,
    subtype: Subtype | None,
    route_gains: list[float],
    crossfade: float | None,
    definitions: dict[Path, RecordingScore] | None = None,
) -> dict[str, object]:
    selected = select_tracks(input_tracks, requested_selectors)
    if operation == CommandKind.split:
        selected = [m for t in selected for m in _mono_tracks(t)]
    sample_rates = {t.sample_rate for t in selected}
    if len(sample_rates) != 1:
        raise RecsError(f'Inputs have mixed sample rates: {sorted(sample_rates)}')
    sample_rate = next(iter(sample_rates))
    output_format = output_format or Format.flac
    format_subtype = subtype or (
        Subtype.pcm_24 if output_format == Format.flac else None
    )
    parts: list[Part] = []
    output_tracks: list[Track] = []
    clips: list[Clip] = []
    outputs: list[Output] = []
    identifiers: list[str] = []
    timeline_start = 0
    for input_index, input_track in enumerate(selected):
        identity = unique_identifier(input_track.label, identifiers)
        identifiers.append(identity)
        source_id = f'{identity}-source'
        node, channel_names = export_source(
            input_track.source.model_copy(update={'name': source_id}),
            definitions,
        )
        parts.append(node)
        ranges = _input_ranges(
            operation,
            input_index,
            len(selected),
            input_track.frame_count,
            sample_rate,
            start_seconds,
            end_seconds,
            intervals,
        )
        track_id = 'stitch' if operation == CommandKind.stitch else identity
        if operation != CommandKind.stitch:
            output_tracks.append(
                Track(
                    name=track_id,
                    stream=AudioType(
                        timebase='audio',
                        channels=channel_names,
                    ),
                )
            )
        for range_index, (source_start, source_end) in enumerate(ranges):
            clips.append(
                Clip(
                    name=f'{identity}-{range_index + 1}',
                    source=OutputSelection(part=source_id, output='audio'),
                    track=track_id,
                    source_start=source_start,
                    source_end=source_end,
                    timeline_start=(
                        timeline_start
                        if operation == CommandKind.stitch
                        else source_start - ranges[0][0]
                    ),
                )
            )
            if operation == CommandKind.stitch:
                timeline_start += source_end - source_start
        if operation not in (CommandKind.mix, CommandKind.stitch):
            outputs.append(
                Output(
                    name=identity,
                    stream=output_tracks[-1].stream,
                    binding=MixBinding(track=track_id),
                )
            )
    if operation == CommandKind.stitch:
        widths = {t.channels for t in selected}
        if len(widths) != 1:
            raise RecsError('Stitch inputs must have matching channel widths')
        output_tracks = [
            Track(
                name='stitch',
                stream=AudioType(
                    timebase='audio',
                    channels=[f'channel-{i}' for i in range(next(iter(widths)))],
                ),
            )
        ]
        outputs = [
            Output(
                name='stitch',
                stream=output_tracks[0].stream,
                binding=MixBinding(track='stitch'),
            )
        ]
    buses: list[Bus] = []
    routes: list[BusRoute] = []
    control_clips: list[ControlClip] = []
    if operation == CommandKind.mix:
        widths = {len(t.stream.channels) for t in output_tracks}
        if len(widths) != 1:
            raise RecsError('Mix inputs must have matching channel widths')
        buses = [Bus(name='master', stream=output_tracks[0].stream)]
        if route_gains and len(route_gains) != len(output_tracks):
            raise RecsError('Mix requires one --route-gain for each selected channel')
        gains = route_gains or [1.0] * len(output_tracks)
        routes = [
            BusRoute(source=t.name, destination='master', gain=g)
            for t, g in zip(output_tracks, gains, strict=False)
        ]
        if crossfade is not None:
            if len(routes) != 2:
                raise RecsError('--crossfade requires exactly two selected channels')
            fade_end = round(crossfade * sample_rate)
            if fade_end <= 0:
                raise RecsError('--crossfade must be greater than zero')
            for name, route, start, end in (
                ('crossfade-out', routes[0], routes[0].gain, 0.0),
                ('crossfade-in', routes[1], 0.0, routes[1].gain),
            ):
                parts.append(
                    Part(
                        name=name,
                        score=_crossfade_automation(
                            name,
                            sample_rate,
                            ArrangementGainTarget(
                                kind='route',
                                name=route.source,
                                destination=route.destination,
                            ),
                            start,
                            end,
                            fade_end,
                        ),
                    )
                )
                control_clips.append(
                    ControlClip(
                        name=name,
                        source=OutputSelection(part=name, output='control'),
                        source_start=0,
                        source_end=fade_end,
                        timeline_start=0,
                    )
                )
        outputs = [
            Output(
                name='mix',
                stream=output_tracks[0].stream,
                binding=MixBinding(bus='master'),
            )
        ]
    return ArrangementScore(
        name='edit',
        title='Audio edit',
        outputs=outputs,
        timebases=[Timebase(name='audio', rate=Rate(numerator=sample_rate))],
        destinations=[
            FileDestination(
                output=o.name,
                path=Path(f'audio/{o.name}.{output_format}'),
                format=output_format,
                subtype=format_subtype,
            )
            for o in outputs
        ],
        body=Arrangement(
            timebase='audio',
            parts=parts,
            tracks=output_tracks,
            buses=buses,
            clips=clips,
            routes=routes,
            control_clips=control_clips,
        ),
    ).model_dump(mode='json', exclude_none=True)


def _crossfade_automation(
    name: str,
    sample_rate: int,
    target: ArrangementGainTarget,
    start: float,
    end: float,
    duration: int,
) -> AutomationScore:
    return AutomationScore(
        name=name,
        title=f'{name.title()} automation',
        timebases=[Timebase(name='audio', rate=Rate(numerator=sample_rate))],
        outputs=[
            Output(
                name='control',
                stream=ControlType(
                    timebase='audio',
                    quantity='gain',
                    unit=Unit.ratio,
                    scope=Scope.part,
                ),
                binding=ControlBinding(),
            )
        ],
        body=Automation(
            target=target,
            scope=Scope.part,
            quantity=Quantity.gain,
            unit=Unit.ratio,
            default=0,
            curves=[
                TimelineCurve(
                    name='gain',
                    unit=Unit.ratio,
                    interpolation=Interpolation.equal_power,
                    at=0,
                    initial=start,
                    segments=[TimelineSegment(duration=duration, to=end)],
                )
            ],
        ),
    )


def _input_ranges(
    operation: CommandKind,
    input_index: int,
    input_count: int,
    frame_count: int,
    sample_rate: int,
    start_seconds: float,
    end_seconds: float | None,
    intervals: list[str],
) -> list[tuple[int, int]]:
    if operation == CommandKind.stitch and intervals:
        if input_count == 1:
            result = [_parse_interval(v, sample_rate) for v in intervals]
        elif len(intervals) == input_count:
            result = [_parse_interval(intervals[input_index], sample_rate)]
        else:
            raise RecsError(
                'Stitch requires one --interval per input when using multiple inputs'
            )
    else:
        start = round(start_seconds * sample_rate)
        end = frame_count if end_seconds is None else round(end_seconds * sample_rate)
        result = [(start, end)]
    if any(a < 0 or b <= a or b > frame_count for a, b in result):
        raise RecsError(f'Invalid source intervals: {result}')
    return result


def _parse_interval(value: str, sample_rate: int) -> tuple[int, int]:
    try:
        start, end = value.split(':', 1)
        adapter = TypeAdapter(units.Seconds)
        return (
            round(adapter.validate_python(start) * sample_rate),
            round(adapter.validate_python(end) * sample_rate),
        )
    except ValueError:
        raise RecsError(f'Invalid interval {value!r}; expected START:END') from None
