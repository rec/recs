"""Replay a synthetic show through recs on macOS and compare disk load."""

import json
import multiprocessing
import os
import resource
import sys
import threading
from collections.abc import Callable, Sequence
from functools import partial
from multiprocessing.connection import Connection
from multiprocessing.synchronize import Event
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import monotonic, time
from typing import Annotated
from unittest.mock import patch

import numpy as np
import soundfile
import tyro
from dvice.device import DeviceDict
from dvice.health import DiscoveryHealth, DiscoveryStatus
from pydantic import BaseModel
from reccy.configuration.units import Seconds
from threa import HasThread
from ufor.recording import GapReason

from recs.cfg import device
from recs.cfg.cfg import Cfg
from recs.cfg.source import Update
from recs.cfg.track import Track
from recs.cfg.track_names import SourceTrackNames
from recs.recording import session_record
from recs.runtime import recorder, source_process
from recs.runtime.recorder import Recorder
from recs.runtime.source_messages import SourceFailure, SourceUpdate
from recs.runtime.source_process import _run_source_recorder

RATE = 48_000
BLOCK = 960
CHANNELS = 18
ACTIVE_PAIRS = {1, 3, 5, 17}
MIB = 1024**2


class Soak(BaseModel, frozen=True):
    directory: Annotated[Path, tyro.conf.Positional]
    duration: Annotated[Seconds, tyro.conf.arg(help='Capture duration in seconds')] = (
        900
    )
    disk_load: bool = False


def main() -> int:
    config = tyro.cli(Soak, prog='capture-soak.py')
    if sys.platform != 'darwin':
        sys.exit('This harness uses macOS RSS accounting')
    frames = round(config.duration * RATE)
    if frames < RATE:
        sys.exit('The soak must be at least one second')
    output = config.directory.resolve()
    output.mkdir(parents=True, exist_ok=False)
    run_soak(output, frames, config.disk_load)
    return 0


def run_soak(output: Path, frames: int, disk_load: bool) -> None:
    context = multiprocessing.get_context('spawn')
    complete, load_stop, load_ready = context.Event(), context.Event(), context.Event()
    workload = context.Process(
        target=write_bursts, args=(output, load_stop, load_ready), name='SoakDiskLoad'
    )
    devices: list[DeviceDict] = [
        {'name': 'Soak X18', 'default_samplerate': RATE, 'max_input_channels': CHANNELS}
    ]
    poller = SyntheticPoller(devices)
    with (
        patch.object(device, 'query_devices', return_value=devices),
        patch.object(recorder, 'DevicePoller', return_value=poller),
    ):
        parent = Recorder(
            Cfg(
                output_directory=str(output),
                formats=['flac'],
                subtype='pcm_24',
                sdtype='float32',
                record_midi=False,
                quiet_before_start=0.5,
                quiet_after_end=0.5,
                stop_after_quiet=1,
                shortest_file_time=1,
            ),
            display=False,
        )
    (source,) = parent._devices.hardware.values()
    final_update: SourceUpdate | None = None
    failures: list[str] = []
    peak_queue_age = 0.0
    max_window = 0.0
    max_write = 0.0

    def consume(update: SourceUpdate | SourceFailure) -> None:
        nonlocal final_update, peak_queue_age, max_window, max_write
        if isinstance(update, SourceFailure):
            failures.append(update.message)
        else:
            if stats := update.buffer_stats:
                peak_queue_age = max(peak_queue_age, stats.oldest_buffer_seconds)
                max_window = max(max_window, stats.max_window_seconds)
                max_write = max(max_write, stats.max_write_seconds)
            if update.capture_complete:
                final_update = update
        parent._devices.receive_message(update)

    parent._start_record()
    try:
        if disk_load:
            workload.start()
            if not load_ready.wait(15):
                raise RuntimeError('Disk load did not start')
        target = partial(run_capture, frames=frames, complete=complete, output=output)
        with (
            patch.object(source_process, 'mp', context),
            patch.object(source_process, '_run_source_recorder', target),
        ):
            parent._devices.poll(paused=False, expired=False)
        deadline = monotonic() + frames / RATE + 30
        while not complete.wait(0.02) and source.is_alive:
            for update in source.take_updates():
                consume(update)
            if monotonic() > deadline:
                raise RuntimeError('Synthetic input failed to complete on schedule')
        shutdown = monotonic()
        source.stop()
        source.join(consume=consume)
        source_shutdown = monotonic() - shutdown
    finally:
        if source.is_alive:
            source.stop()
            source.join(consume=consume)
        load_stop.set()
        if workload.pid is not None:
            workload.join(10)
            if workload.is_alive():
                workload.kill()
                workload.join()
        parent._finish_record()
    end_to_end_shutdown = monotonic() - shutdown

    if failures or final_update is None or final_update.buffer_stats is None:
        raise RuntimeError(f'Incomplete capture: {failures}')
    if disk_load and workload.exitcode != 0:
        raise RuntimeError('Competing disk writer failed')
    stats = final_update.buffer_stats
    root = parent.session_directory
    summary = {
        'session': str(root),
        'disk_load': disk_load,
        'offered_frames': final_update.frame_count,
        'processed_frames': stats.processed_frames,
        'dropped_frames': stats.dropped_frames,
        'peak_queue_seconds': stats.max_queued_seconds,
        'peak_sampled_queue_age_seconds': peak_queue_age,
        'max_window_seconds': max_window,
        'max_write_seconds': max_write,
        'source_shutdown_seconds': source_shutdown,
        'shutdown_through_journal_close_seconds': end_to_end_shutdown,
    }
    summary_path = output / 'summary.json'
    summary_path.write_text(json.dumps(summary, indent=2) + '\n')
    print(json.dumps(summary, indent=2), flush=True)
    if (
        final_update.frame_count != frames
        or stats.processed_frames != frames
        or stats.dropped_frames
    ):
        raise RuntimeError('Capture did not retain every offered frame')
    verify_capture(root, frames)
    print(
        'Verified FLAC samples, continuous main mix, and all journal timelines.',
        flush=True,
    )


class SyntheticPoller:
    def __init__(self, devices: list[DeviceDict]) -> None:
        self.status = DiscoveryStatus(
            devices=devices, sequence=1, health=DiscoveryHealth.healthy
        )

    def poll(self) -> None:
        pass


def run_capture(
    cfg: Cfg,
    control_connection: Connection,
    session_directory: Path,
    stop_event: Event,
    tracks: Sequence[Track],
    update_connection: Connection,
    *,
    frames: int,
    complete: Event,
    output: Path,
    track_names: SourceTrackNames | None,
    process_name: str,
    waveforms_enabled: bool,
    waveform_generation: int,
    writing_enabled: bool,
) -> None:
    monitor_stop = threading.Event()

    def sample_memory() -> None:
        started = monotonic()
        with (output / 'source-peak-rss.jsonl').open('w') as log:
            while True:
                log.write(
                    json.dumps(
                        {
                            'seconds': monotonic() - started,
                            'peak_rss_bytes': resource.getrusage(
                                resource.RUSAGE_SELF
                            ).ru_maxrss,
                        }
                    )
                    + '\n'
                )
                log.flush()
                if monitor_stop.wait(15):
                    break

    def input_stream(
        sdtype: object, update_callback: Callable[[Update], None]
    ) -> HasThread:
        def capture() -> None:
            started = monotonic()
            wall = time()
            for start in range(0, frames, BLOCK):
                if stop_event.wait(max(0, started + start / RATE - monotonic())):
                    return
                end = min(frames, start + BLOCK)
                update_callback(Update(show_samples(start, end), wall + start / RATE))
            stop_event.wait(max(0, started + frames / RATE - monotonic()))
            complete.set()
            stop_event.set()

        return HasThread(capture, daemon=True)

    monitor = threading.Thread(target=sample_memory, daemon=True)
    monitor.start()
    try:
        with patch.object(tracks[0].source, 'input_stream', input_stream):
            _run_source_recorder(
                cfg,
                control_connection,
                session_directory,
                stop_event,
                tracks,
                update_connection,
                track_names=track_names,
                process_name=process_name,
                waveforms_enabled=waveforms_enabled,
                waveform_generation=waveform_generation,
                writing_enabled=writing_enabled,
            )
    finally:
        monitor_stop.set()
        monitor.join()
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        (output / 'source-final-peak-rss.txt').write_text(f'{peak}\n')


def write_bursts(output: Path, stop: Event, ready: Event) -> None:
    block = os.urandom(MIB)
    total = 0
    bursts = 0
    started = monotonic()
    with NamedTemporaryFile(dir=output, prefix='disk-load-') as scratch:
        ready.set()
        while not stop.is_set():
            end = monotonic() + 5
            while not stop.is_set() and monotonic() < end:
                target = monotonic() + 1 / 128
                scratch.write(block)
                total += len(block)
                if scratch.tell() >= 256 * MIB:
                    scratch.flush()
                    os.fsync(scratch.fileno())
                    scratch.seek(0)
                stop.wait(max(0, target - monotonic()))
            scratch.flush()
            os.fsync(scratch.fileno())
            bursts += 1
            stop.wait(5)
    (output / 'disk-load.json').write_text(
        json.dumps(
            {
                'bytes_written': total,
                'bursts': bursts,
                'elapsed_seconds': monotonic() - started,
            }
        )
        + '\n'
    )


def show_samples(start: int, end: int) -> np.ndarray:
    positions = np.arange(start, end) / RATE
    cycle = positions % 8
    samples = np.zeros((end - start, CHANNELS), dtype=np.float32)
    for channel, active in (
        (1, ((cycle >= 1) & (cycle < 2.5)) | ((cycle >= 3) & (cycle < 4.5))),
        (3, ((cycle >= 1) & (cycle < 2)) | ((cycle >= 4) & (cycle < 5))),
        (5, (cycle >= 5.5) & (cycle < 7)),
        (17, True),
    ):
        for i in range(channel - 1, channel + 1):
            samples[:, i] = (
                0.25 * np.sin(2 * np.pi * (110 + 19 * i) * positions) * active
            )
    return samples


def verify_capture(root: Path, frames: int) -> None:
    entries, errors = session_record.read_entries(root / 'session-record.jsonl')
    if (
        errors
        or not entries
        or not isinstance(entries[-1], session_record.SessionFooter)
    ):
        raise RuntimeError(f'Invalid capture journal: {errors}')
    starts = {
        e.path: e
        for e in entries
        if isinstance(e, session_record.AudioFileRecord) and e.type == 'file_started'
    }
    finishes = [
        e
        for e in entries
        if isinstance(e, session_record.AudioFileRecord) and e.type == 'file_finished'
    ]
    if starts.keys() != {e.path for e in finishes} or set(root.rglob('*.flac')) != {
        root / e.path for e in finishes
    }:
        raise RuntimeError('Journal and FLAC file inventory differ')
    ranges: dict[int, list[tuple[int, int]]] = {}
    for finish in finishes:
        start = starts[finish.path].frame_count
        end = finish.frame_count
        channels = finish.source_channels
        if (
            start is None
            or end is None
            or not channels
            or finish.quantity_count != end - start
        ):
            raise RuntimeError(f'Unexpected file interval: {finish.path}')
        channel = channels[0]
        if channel not in ACTIVE_PAIRS or channels != [channel, channel + 1]:
            raise RuntimeError(f'Silent or unexpected channels wrote {finish.path}')
        if finish.audio_spans is not None and [
            (s.asset_start, s.start, s.count) for s in finish.audio_spans
        ] != [(0, start, end - start)]:
            raise RuntimeError(f'Noncontiguous file: {finish.path}')
        ranges.setdefault(channel, []).append((start, end))
        with soundfile.SoundFile(root / finish.path) as audio:
            if (audio.samplerate, audio.channels, audio.frames) != (
                RATE,
                2,
                end - start,
            ):
                raise RuntimeError(f'Unexpected FLAC headers: {finish.path}')
            for offset in range(start, end, RATE):
                limit = min(offset + RATE, end)
                expected = show_samples(offset, limit)[:, channel - 1 : channel + 1]
                actual = audio.read(limit - offset, dtype='float32', always_2d=True)
                np.testing.assert_allclose(actual, expected, rtol=0, atol=2**-23)
    if ranges.get(17) != [(0, frames)]:
        raise RuntimeError('Main mix was split or incomplete')
    timelines = {
        e.source_channels[0]: e
        for e in entries
        if isinstance(e, session_record.AudioTimelineRecord)
    }
    if set(timelines) != set(range(1, CHANNELS, 2)):
        raise RuntimeError('Missing source timelines')
    for channel, timeline in timelines.items():
        if (timeline.start, timeline.end) != (0, frames):
            raise RuntimeError(f'Wrong timeline extent for channel {channel}')
        if any(g.reason != GapReason.silence_suppressed for g in timeline.gaps):
            raise RuntimeError(f'Unexpected timeline loss for channel {channel}')
        partitions = sorted(
            ranges.get(channel, []) + [(g.start, g.end) for g in timeline.gaps]
        )
        position = 0
        for start, end in partitions:
            if start != position or end <= start:
                raise RuntimeError(
                    f'Timeline coverage differs at channel {channel}, frame {position}'
                )
            position = end
        if position != frames:
            raise RuntimeError(f'Incomplete timeline for channel {channel}')


if __name__ == '__main__':
    sys.exit(main())
