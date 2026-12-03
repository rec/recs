"""Full-duration stereo evidence on the recording's native capture clocks."""

from collections.abc import Iterator
from pathlib import Path
from statistics import median

import numpy as np
from numpy.typing import NDArray
from pydantic import BaseModel
from soundfile import SoundFileError
from ufor.assets import Asset
from ufor.recording import AudioDiscontinuity, AudioFragment, AudioStream, GapReason

from ..base.errors import RecsError
from .audio_quality import (
    STEREO_ACTIVITY_RMS,
    CoherenceSpectrum,
    StereoWindow,
    audio_blocks,
    measure_coherence,
    stereo_window,
)
from .files import asset_path
from .markers import Marker, read_markers
from .read import read_recording


class TimelineWindow(StereoWindow, frozen=True):
    start: int
    end: int


class TimelineGap(BaseModel, frozen=True):
    start: int
    end: int
    reason: GapReason


class Lane(BaseModel, frozen=True):
    name: str
    label: str
    source: str
    clock: str
    rate: float
    end: int
    windows: list[TimelineWindow]
    gaps: list[TimelineGap]
    discontinuities: list[int | None]
    unmapped_frames: int


class Change(BaseModel, frozen=True):
    lane: str
    start: int
    end: int
    state: str
    correlation: float | None = None


class Finding(BaseModel, frozen=True):
    clock: str
    start: int
    changes: list[Change]


class PositionedMarker(BaseModel, frozen=True):
    clock: str
    frame: int
    number: int
    label: str


class IntervalSpectrum(BaseModel, frozen=True):
    lane: str
    start: int
    end: int
    spectrum: CoherenceSpectrum | None


class TimelineReport(BaseModel, frozen=True):
    path: str
    activity_floor_rms: float = STEREO_ACTIVITY_RMS
    lanes: list[Lane]
    markers: list[PositionedMarker]
    unpositioned: list[Marker]
    findings: list[Finding]
    omitted_findings: int
    errors: list[str]
    coherence: IntervalSpectrum | None = None


def inspect_timeline(
    path: Path, spectrum_interval: tuple[str, int, int] | None = None
) -> TimelineReport:
    path = (path / 'recording.toml' if path.is_dir() else path).resolve()
    document = read_recording(path)
    assets = {a.name: a for a in document.assets}
    rates = {t.name: t.rate.numerator / t.rate.denominator for t in document.timebases}
    lanes: list[Lane] = []
    errors: list[str] = []
    selection = None
    for stream in document.body.streams:
        if not isinstance(stream, AudioStream) or len(stream.stream.channels) != 2:
            continue
        rate = rates[stream.stream.timebase]
        fragments = _unique_fragments(stream)
        windows: list[TimelineWindow] = []
        for fragment in fragments:
            try:
                # A partially decoded fragment must not appear fully measured.
                decoded = list(
                    _windows(
                        path,
                        assets[fragment.asset],
                        fragment,
                        rate,
                        stream.discontinuities,
                    )
                )
                windows.extend(decoded)
            except (OSError, ValueError, RecsError, SoundFileError) as error:
                errors.append(f'{stream.name}/{fragment.asset}: {error}')
        lanes.append(
            Lane(
                name=stream.name,
                label=f'{stream.source_name or stream.source_id} / '
                f'{stream.track_name or "–".join(stream.stream.channels)}',
                source=stream.source_id,
                clock=stream.stream.timebase,
                rate=rate,
                end=stream.end,
                windows=windows,
                gaps=[
                    TimelineGap(start=g.start, end=g.end, reason=g.reason)
                    for g in stream.gaps
                ],
                discontinuities=[d.frame for d in stream.discontinuities],
                unmapped_frames=sum(f.count for f in stream.unmapped_fragments),
            )
        )
        if spectrum_interval is not None and spectrum_interval[0] == stream.name:
            _, start, end = spectrum_interval
            if not 0 <= start < end <= stream.end:
                raise RecsError(f'Spectrum requires 0 <= START < END <= {stream.end}')
            try:
                spectrum = measure_coherence(
                    _interval_blocks(
                        path,
                        assets,
                        fragments,
                        rate,
                        start,
                        end,
                        stream.discontinuities,
                    ),
                    rate,
                )
            except (OSError, ValueError, RecsError, SoundFileError) as error:
                raise RecsError(
                    f'Cannot measure spectrum on {stream.name}: {error}'
                ) from error
            selection = IntervalSpectrum(
                lane=stream.name, start=start, end=end, spectrum=spectrum
            )
    if spectrum_interval is not None and selection is None:
        raise RecsError(f'Unknown stereo lane: {spectrum_interval[0]}')

    markers: list[PositionedMarker] = []
    unpositioned: list[Marker] = []
    try:
        for marker in read_markers(path, document):
            positions = {
                (p.clock_id, p.frame)
                for p in marker.positions
                if any(
                    p.clock_id == a.clock
                    and p.source == a.source
                    and p.sample_rate == a.rate
                    and p.frame <= a.end
                    for a in lanes
                )
            }
            markers.extend(
                PositionedMarker(
                    clock=clock, frame=frame, number=marker.number, label=marker.label
                )
                for clock, frame in sorted(positions)
            )
            if not positions:
                unpositioned.append(marker)
    except (OSError, ValueError, RecsError) as error:
        errors.append(f'Markers: {error}')

    grouped = _group_findings(lanes, rates)
    marker_count = len(markers) + len(unpositioned)
    selected = grouped[: max(0, _REPORT_ROWS - marker_count)]
    return TimelineReport(
        path=str(path),
        lanes=lanes,
        markers=markers,
        unpositioned=unpositioned,
        findings=sorted(selected, key=lambda f: (f.clock, f.start)),
        omitted_findings=len(grouped) - len(selected),
        errors=errors,
        coherence=selection,
    )


def timeline_text(report: TimelineReport) -> str:
    rates = {a.clock: a.rate for a in report.lanes}
    lanes = {a.name: a for a in report.lanes}
    rows: list[tuple[str, int, str]] = []
    saved = sorted(report.markers, key=lambda m: (m.number, m.clock, m.frame))
    for marker in saved[:_REPORT_ROWS]:
        rows.append(
            (
                marker.clock,
                marker.frame,
                f'{_elapsed(marker.frame / rates[marker.clock])}  '
                f'Marker {marker.number}  {_one_line(marker.label)}',
            )
        )
    for finding in report.findings:
        rate = rates[finding.clock]
        details = ', '.join(
            f'{_one_line(lanes[c.lane].label)} {c.state}'
            f'{"" if c.correlation is None else f" {c.correlation:+.2f}"}'
            f' until {_elapsed(c.end / rate)}'
            for c in finding.changes[:2]
        )
        if len(finding.changes) > 2:
            details += f', +{len(finding.changes) - 2} changes (HTML or JSON)'
        rows.append(
            (
                finding.clock,
                finding.start,
                f'{_elapsed(finding.start / rate)}  {details}',
            )
        )
    lines = [f'Stereo timeline: {_one_line(report.path)}']
    for clock, _, label in sorted(rows):
        lines.append(f'{_one_line(clock)}  {label}')
    for marker in report.unpositioned[: max(0, _REPORT_ROWS - len(rows))]:
        lines.append(
            f'Marker {marker.number}  {_one_line(marker.label)}  '
            f'({_one_line(marker.timestamp)}, unpositioned)'
        )
    if report.coherence is not None:
        value = report.coherence
        bins = 0 if value.spectrum is None else len(value.spectrum.magnitude_squared)
        lines.append(
            f'Coherence for {value.lane} [{value.start}, {value.end}): '
            f'{bins} bins (JSON or HTML)'
        )
    measured = sum(
        sum(w.end - w.start for w in a.windows) / a.rate for a in report.lanes
    )
    unmapped = sum(a.unmapped_frames / a.rate for a in report.lanes)
    missing = sum(
        (
            a.end
            - sum(w.end - w.start for w in a.windows)
            - sum(
                g.end - g.start
                for g in a.gaps
                if g.reason == GapReason.silence_suppressed
            )
        )
        / a.rate
        for a in report.lanes
    )
    omitted_markers = max(0, len(saved) + len(report.unpositioned) - _REPORT_ROWS)
    lines.append(
        f'{len(lanes)} pairs, {measured:.1f} pair-seconds analyzed, '
        f'{missing:.1f} missing or unmeasured, {unmapped:.1f} unmapped. '
        f'Omitted {report.omitted_findings} findings and {omitted_markers} markers. '
        f'{len(report.errors)} errors.'
    )
    if report.errors:
        lines[-1] += f' First error: {_one_line(report.errors[0])}'
    return '\n'.join(lines)


def write_timeline_html(report: TimelineReport, output: Path) -> None:
    template = Path(__file__).with_name('stereo_timeline.html').read_bytes().decode()
    data = report.model_dump_json().replace('<', '\\u003c')
    with output.open('x', encoding='utf-8') as file:
        file.write(template.replace('__TIMELINE_DATA__', data, 1))


def _unique_fragments(stream: AudioStream) -> list[AudioFragment]:
    spans: dict[tuple[int, int], AudioFragment] = {}
    for fragment in sorted(stream.fragments, key=lambda f: (f.start, f.asset)):
        spans.setdefault((fragment.start, fragment.count), fragment)
    return list(spans.values())


def _windows(
    path: Path,
    asset: Asset,
    fragment: AudioFragment,
    rate: float,
    discontinuities: list[AudioDiscontinuity],
) -> Iterator[TimelineWindow]:
    start = fragment.start
    end = start + fragment.count
    for block in _blocks(path, asset, fragment, rate, start, end, discontinuities):
        stop = start + len(block)
        yield TimelineWindow(start=start, end=stop, **stereo_window(block).model_dump())
        start = stop


def _interval_blocks(
    path: Path,
    assets: dict[str, Asset],
    fragments: list[AudioFragment],
    rate: float,
    start: int,
    end: int,
    discontinuities: list[AudioDiscontinuity],
) -> Iterator[NDArray[np.float64]]:
    for fragment in fragments:
        left = max(start, fragment.start)
        right = min(end, fragment.start + fragment.count)
        if left < right:
            yield from _blocks(
                path,
                assets[fragment.asset],
                fragment,
                rate,
                left,
                right,
                discontinuities,
            )


def _blocks(
    path: Path,
    asset: Asset,
    fragment: AudioFragment,
    rate: float,
    start: int,
    end: int,
    discontinuities: list[AudioDiscontinuity],
) -> Iterator[NDArray[np.float64]]:
    media = (path.parent / asset_path(asset)).resolve()
    if not media.is_relative_to(path.parent):
        raise RecsError('Asset escapes the session directory')
    cuts = [
        d.frame
        for d in discontinuities
        if d.frame is not None and start < d.frame < end
    ]
    for boundary in [*cuts, end]:
        yield from audio_blocks(
            media,
            fragment.asset_start + start - fragment.start,
            boundary - start,
            2,
            rate,
        )
        start = boundary


def _group_findings(lanes: list[Lane], rates: dict[str, float]) -> list[Finding]:
    changes = sorted(
        (a.clock, start, -score, change.lane, change)
        for a in lanes
        for start, score, change in _lane_changes(a)
    )
    groups: list[tuple[float, Finding]] = []
    for clock, start, negative_score, _, change in changes:
        score = -negative_score
        if (
            groups
            and (previous := groups[-1][1]).clock == clock
            and start - previous.start <= 2 * rates[clock]
        ):
            previous.changes.append(change)
            groups[-1] = (max(score, groups[-1][0]), previous)
        else:
            groups.append((score, Finding(clock=clock, start=start, changes=[change])))
    return [f for _, f in sorted(groups, key=lambda g: (-g[0], g[1].clock, g[1].start))]


def _lane_changes(lane: Lane) -> Iterator[tuple[int, float, Change]]:
    boundaries = set(lane.discontinuities)
    runs: list[tuple[str, list[TimelineWindow]]] = []
    for window in lane.windows:
        continuous = bool(
            runs
            and runs[-1][1][-1].end == window.start
            and window.start not in boundaries
        )
        state = _state(window, runs[-1][0] if continuous else '')
        if continuous and runs[-1][0] == state:
            runs[-1][1].append(window)
        else:
            runs.append((state, [window]))

    sustained: list[tuple[str, list[TimelineWindow]]] = []
    minimum = 3 * lane.rate
    for index, (state, run) in enumerate(runs):
        if (
            sustained
            and (prior := sustained[-1])[1][-1].end == run[0].start
            and run[0].start not in boundaries
        ):
            if prior[0] == state:
                prior[1].extend(run)
                continue
            if run[-1].end - run[0].start < minimum and index + 1 < len(runs):
                next_state, next_run = runs[index + 1]
                if (
                    next_state == prior[0]
                    and run[-1].end == next_run[0].start
                    and next_run[0].start not in boundaries
                ):
                    prior[1].extend(run)
                    continue
        sustained.append((state, run))

    previous_state = ''
    previous_end = -1
    previous_value = None
    for state, run in sustained:
        start, end = run[0].start, run[-1].end
        if start != previous_end or start in boundaries:
            previous_state = ''
            previous_value = None
        previous_end = end
        duration = end - start
        if duration < minimum or state == previous_state:
            continue
        if state != 'Quiet' or previous_state:
            correlations = [w.correlation for w in run if w.correlation is not None]
            value = median(correlations) if correlations else None
            strength = 1.0 if state in {'Left only', 'Right only', 'Inverted'} else 0.6
            if previous_value is not None and value is not None:
                strength += abs(value - previous_value)
            yield (
                start,
                duration / lane.rate * strength,
                Change(
                    lane=lane.name, start=start, end=end, state=state, correlation=value
                ),
            )
            previous_value = value
        previous_state = state


def _state(window: TimelineWindow, previous: str) -> str:
    left = window.left_rms >= STEREO_ACTIVITY_RMS
    right = window.right_rms >= STEREO_ACTIVITY_RMS
    if not (left or right):
        return 'Quiet'
    if not right:
        return 'Left only'
    if not left:
        return 'Right only'
    if (value := window.correlation) is not None:
        if value >= (0.7 if previous == 'Matched' else 0.8):
            return 'Matched'
        if value <= (-0.7 if previous == 'Inverted' else -0.8):
            return 'Inverted'
        if abs(value) <= (0.4 if previous == 'Weak correlation' else 0.3):
            return 'Weak correlation'
    return 'Both active'


def _elapsed(seconds: float) -> str:
    whole = int(seconds)
    return f'{whole // 3600:02}:{whole // 60 % 60:02}:{whole % 60:02}'


def _one_line(value: str) -> str:
    return ' '.join(value.split())


_REPORT_ROWS = 97
