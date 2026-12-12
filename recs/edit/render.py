from bisect import bisect_right
from collections.abc import Iterator, Mapping
from functools import cached_property

import numpy as np
from ufor.arrangement import ArrangementScore, ControlClip
from ufor.automation import ArrangementGainTarget, AutomationScore
from ufor.interface import MixBinding, NormalizeMode, Output, OutputSelection

from recs.base.errors import RecsError
from recs.edit import materialized
from recs.edit.automation import gain_values
from recs.edit.graph import EditGraph, FrameRange
from recs.edit.materialized import MaterializedAudio, SourceMaterializer
from recs.edit.record import ResolvedSource


class Renderer:
    def __init__(
        self,
        edit: ArrangementScore,
        sources: Mapping[OutputSelection, ResolvedSource | MaterializedAudio],
        graph: EditGraph,
        materializer: SourceMaterializer | None = None,
    ) -> None:
        self.edit = edit
        materializer = materializer or SourceMaterializer()
        self.sources = {
            k: v if isinstance(v, MaterializedAudio) else materializer.materialize(v)
            for k, v in sources.items()
        }
        self.graph = graph
        self.buses = {b.name: b for b in edit.body.buses}
        self.routes = {
            b.name: [r for r in edit.body.routes if r.destination == b.name]
            for b in edit.body.buses
        }
        source_width = max(
            (s.storage.channels for s in self.sources.values()), default=0
        )
        self.peak_memory_bytes = max(
            max(
                (s.storage.peak_buffer_bytes for s in self.sources.values()), default=0
            ),
            materialized.estimate_audio_buffers(graph.widths, source_width),
        )

    def render(self, output: Output) -> MaterializedAudio:
        return self.outputs[output.name]

    @cached_property
    def outputs(self) -> dict[str, MaterializedAudio]:
        ranges = output_ranges(
            self.edit,
            self.graph,
            {k: v.observed_ranges for k, v in self.sources.items()},
        )
        automation = self._automation()
        result: dict[str, MaterializedAudio] = {}
        mixes = []
        peaks: dict[str, float] = {}
        for output in self.edit.outputs:
            if isinstance(output.binding, OutputSelection):
                result[output.name] = self.sources[output.binding]
                continue
            binding = output.binding
            assert isinstance(binding, MixBinding)
            mixes.append(output)
            extent = self.graph.output_extents[output.name]
            node = str(binding.track or binding.bus)
            result[output.name] = MaterializedAudio(
                materialized.AudioStorage(ranges[output.name], self.graph.widths[node]),
                self.edit.timebases[0].rate.numerator,
                extent.start,
                ranges[output.name],
                end_frame=extent.end,
            )
            peaks[output.name] = 0.0
        if not mixes:
            return result
        # Gain automation must still be validated across silent intervals.
        if automation:
            spans = [
                FrameRange(
                    start=min(result[o.name].start_frame for o in mixes),
                    end=max(result[o.name].end_frame for o in mixes),
                )
            ]
        else:
            spans = materialized.merge_ranges(
                [r for o in mixes for r in ranges[o.name]]
            )
        for position, frames in _render_blocks(spans):
            parts = self._nodes(position, frames, automation)
            for output in mixes:
                binding = output.binding
                assert isinstance(binding, MixBinding)
                audio = result[output.name]
                left = max(position, audio.start_frame)
                right = min(position + frames, audio.end_frame)
                if left >= right:
                    continue
                samples = parts[str(binding.track or binding.bus)][
                    left - position : right - position
                ]
                if binding.normalize == NormalizeMode.none:
                    if binding.gain != 1:
                        samples = samples * np.float32(binding.gain)
                else:
                    peaks[output.name] = max(
                        peaks[output.name], float(np.max(np.abs(samples)))
                    )
                audio.storage.write(left, samples)
            # Do not retain the previous node buffers during the next allocation.
            samples = None
            del parts
        for output in mixes:
            binding = output.binding
            assert isinstance(binding, MixBinding)
            if binding.normalize == NormalizeMode.none:
                continue
            scale = binding.gain
            peak = peaks[output.name]
            if peak > 0 and (binding.normalize == NormalizeMode.normalize or peak > 1):
                scale /= peak
            if scale != 1:
                audio = result[output.name]
                for position, frames in _render_blocks(audio.observed_ranges):
                    block = audio.storage.read(position, frames)
                    block *= np.float32(scale)
                    audio.storage.write(position, block)
        return result

    def _nodes(
        self,
        start: int,
        frames: int,
        automation: dict[ArrangementGainTarget, tuple[ControlClip, AutomationScore]],
    ) -> dict[str, np.ndarray]:
        end = start + frames
        parts = {
            t.name: materialized.allocate_audio(
                frames, len(t.stream.channels), f'track {t.name}'
            )
            for t in self.edit.body.tracks
        }
        for clip in self.edit.body.clips:
            left = max(start, clip.timeline_start)
            right = min(end, clip.timeline_start + clip.source_end - clip.source_start)
            if left >= right:
                continue
            source_start = clip.source_start + left - clip.timeline_start
            samples = _source_samples(
                self.sources[clip.source], source_start, source_start + right - left
            )
            if automation:
                samples = (
                    samples
                    * gain_values(
                        automation.get(
                            ArrangementGainTarget(kind='clip', name=clip.name)
                        ),
                        clip.gain,
                        left,
                        right - left,
                    )[:, np.newaxis]
                )
            elif clip.gain != 1:
                samples = samples * np.float32(clip.gain)
            parts[clip.track][left - start : right - start] += samples
            del samples
        for bus_id in self.graph.bus_order:
            bus = self.buses[bus_id]
            block = materialized.allocate_audio(
                frames, len(bus.stream.channels), f'bus {bus.name}'
            )
            for route in self.routes[bus_id]:
                if not automation:
                    source = parts[route.source]
                    block += (
                        source if route.gain == 1 else source * np.float32(route.gain)
                    )
                    continue
                gains = gain_values(
                    automation.get(
                        ArrangementGainTarget(
                            kind='route',
                            name=route.source,
                            destination=route.destination,
                        )
                    ),
                    route.gain,
                    start,
                    frames,
                )
                block += parts[route.source] * gains[:, np.newaxis]
            if automation:
                block *= gain_values(
                    automation.get(ArrangementGainTarget(kind='bus', name=bus.name)),
                    bus.gain,
                    start,
                    frames,
                )[:, np.newaxis]
            elif bus.gain != 1:
                block *= np.float32(bus.gain)
            parts[bus_id] = block
        return parts

    def _automation(
        self,
    ) -> dict[ArrangementGainTarget, tuple[ControlClip, AutomationScore]]:
        parts = {p.name: p for p in self.edit.body.parts}
        result = {}
        for clip in self.edit.body.control_clips:
            part = parts[clip.source.part]
            if not isinstance(part.score, AutomationScore):
                raise RecsError(f'Control clip {clip.name}: source is not automation')
            score = part.score
            if score.timebases[0].rate != self.edit.timebases[0].rate:
                raise RecsError(
                    f'Control clip {clip.name}: automation rate must match audio rate'
                )
            if not isinstance(score.body.target, ArrangementGainTarget):
                raise RecsError(
                    f'Control clip {clip.name}: automation target is not an '
                    'arrangement gain'
                )
            result[score.body.target] = clip, score
        return result


def output_ranges(
    edit: ArrangementScore,
    graph: EditGraph,
    sources: Mapping[OutputSelection, list[FrameRange]],
) -> dict[str, list[FrameRange]]:
    ranges: dict[str, list[FrameRange]] = {t.name: [] for t in edit.body.tracks}
    for clip in edit.body.clips:
        ranges[clip.track].extend(
            _map_ranges(
                sources[clip.source],
                clip.source_start,
                clip.source_end,
                clip.timeline_start,
            )
        )
    for track in edit.body.tracks:
        ranges[track.name] = materialized.merge_ranges(ranges[track.name])
    for bus in graph.bus_order:
        ranges[bus] = materialized.merge_ranges(
            [
                r
                for route in edit.body.routes
                if route.destination == bus
                for r in ranges[route.source]
            ]
        )
    result = {}
    for output in edit.outputs:
        binding = output.binding
        if isinstance(binding, OutputSelection):
            result[output.name] = sources[binding]
        else:
            assert isinstance(binding, MixBinding)
            node = str(binding.track or binding.bus)
            result[output.name] = _intersect_ranges(
                ranges[node], graph.output_extents[output.name]
            )
    return result


def _render_blocks(spans: list[FrameRange]) -> Iterator[tuple[int, int]]:
    for span in spans:
        for start in range(span.start, span.end, materialized.BLOCK_FRAMES):
            yield start, min(materialized.BLOCK_FRAMES, span.end - start)


def _map_ranges(
    values: list[FrameRange], source_start: int, source_end: int, timeline_start: int
) -> list[FrameRange]:
    return [
        FrameRange(
            start=timeline_start + max(source_start, r.start) - source_start,
            end=timeline_start + min(source_end, r.end) - source_start,
        )
        for r in values
        if max(source_start, r.start) < min(source_end, r.end)
    ]


def _intersect_ranges(
    values: list[FrameRange], frame_range: FrameRange
) -> list[FrameRange]:
    return [
        FrameRange(
            start=max(frame_range.start, r.start), end=min(frame_range.end, r.end)
        )
        for r in values
        if max(frame_range.start, r.start) < min(frame_range.end, r.end)
    ]


def _source_samples(source: MaterializedAudio, start: int, end: int) -> np.ndarray:
    ranges = source.observed_ranges
    first = bisect_right(ranges, start, key=lambda r: r.end)
    if (
        first < len(ranges)
        and ranges[first].start <= start
        and end <= ranges[first].end
    ):
        return source.read(start, end - start)
    result = materialized.allocate_audio(
        end - start, source.channels, 'clip source interval'
    )
    for index in range(first, len(ranges)):
        observed = ranges[index]
        if observed.start >= end:
            break
        left = max(start, observed.start)
        right = min(end, observed.end)
        result[left - start : right - start] = source.read(left, right - left)
    return result
