import contextlib
import socket
import uuid
from collections import deque
from collections.abc import MutableSequence, Sequence
from multiprocessing.connection import Connection
from pathlib import Path
from queue import Empty
from time import perf_counter, sleep
from typing import Any, cast

import numpy as np
from soundfile import SoundFileError
from threa import Runnables
from ufor.encoding import Format

from recs.audio.channel_writer import ChannelWriter
from recs.audio.live_waveform import LiveWaveform
from recs.base.memory import array_owners_bytes
from recs.base.signals import handle_termination_signals
from recs.base.state import ChannelState
from recs.base.types import SDTYPE, Active, SdType
from recs.base.waveform import (
    WaveformBatchData,
    WaveformLayoutData,
    WaveformTrackLayout,
)
from recs.cfg.cfg import Cfg
from recs.cfg.device import InputDevice
from recs.cfg.file_source import BLOCKSIZE, FileInputStream, FileSource
from recs.cfg.source import Update
from recs.cfg.time_settings import db_to_amplitude
from recs.cfg.track import Track
from recs.cfg.track_names import SourceTrackNames, track_name
from recs.recording.capture_events import SourceFileEvents, capture_clock_id
from recs.recording.session_record import EventRecord, MarkerPosition, timestamp_to_json
from recs.runtime.input_buffer import BufferedUpdate, InputBuffer
from recs.runtime.source_calibration import SourceCalibration
from recs.runtime.source_messages import BufferStats, SourceUpdate
from recs.runtime.source_transport import SourceControlReceiver, SourceUpdateSender

from .audio_forwarding import ERROR, FAILED, STATE, AudioForwarder
from .capture_windows import CaptureWindows

POLL_TIMEOUT = 0.05


class SourceControlApplier:
    def __init__(self, recorder: 'SourceRecorder', connection: Connection) -> None:
        self.recorder = recorder
        self.handler = SourceControlReceiver(
            connection,
            self.set_cfg,
            self.set_session_directory,
            self.set_track_names,
            recorder.calibration.start,
            self.set_tracks,
            recorder.set_waveforms_enabled,
            self.set_writing_enabled,
        )

    def receive(self) -> None:
        self.handler.receive()

    def set_track_names(self, track_names: SourceTrackNames) -> None:
        self.recorder.track_names = track_names
        for writer in self.recorder.channel_writers:
            writer.set_track_names(track_names)
        self.recorder.reset_waveform()

    def set_session_directory(self, session_directory: Path) -> None:
        recorder = self.recorder
        recorder.flush_pending_audio()
        recorder.session_directory = session_directory
        for writer in recorder.channel_writers:
            writer.set_session_directory(session_directory)

    def set_cfg(self, cfg: Cfg, revision: int | None = None) -> None:
        recorder = self.recorder
        recorder.flush_pending_audio()
        recorder.cfg = cfg
        recorder.buffer.cfg = cfg
        recorder.times = cfg.times.scale(recorder.source.samplerate)
        for writer in recorder.channel_writers:
            writer.set_cfg(cfg, recorder.times)
        if revision is not None:
            recorder.pending_config_revisions.append(revision)

    def set_tracks(self, tracks: list[Track], track_names: SourceTrackNames) -> None:
        recorder = self.recorder
        recorder.flush_pending_audio()
        for writer in recorder.channel_writers:
            if writer.active == Active.active:
                recorder.pending_active_channels.update(writer.track.channels)
            writer.stop()
        recorder.file_events.remember_finished_files(recorder.channel_writers)
        recorder.remember_writer_stats()
        recorder.channel_writers = tuple(
            ChannelWriter(
                cfg=recorder.cfg,
                times=recorder.times,
                track=track,
                session_directory=recorder.session_directory,
            )
            for track in tracks
        )
        self.set_track_names(track_names)
        recorder.file_events.reset_writers(recorder.channel_writers)
        recorder.runnables = recorder.input_stream, *recorder.channel_writers
        recorder.pending_track_layout = [track.name for track in tracks]

    def set_writing_enabled(
        self, enabled: bool, recovery_failover: bool = False
    ) -> None:
        recorder = self.recorder
        if enabled == recorder.writing_enabled:
            return
        if not enabled:
            recorder.flush_pending_audio()
            recorder.suspended_directory = recorder.session_directory
            for writer in recorder.channel_writers:
                try:
                    writer.stop()
                except (OSError, SoundFileError) as error:
                    self.suspend_after_write_error(error)
                    return
            recorder.file_events.remember_finished_files(recorder.channel_writers)
            files, file_records = recorder.file_events.new_files(
                recorder.channel_writers, recorder.sample_bit_depth
            )
            recorder.writing_enabled = False
            recorder.update_transport.publish(
                SourceUpdate(
                    channels=recorder.final_size_updates(),
                    files=files,
                    file_end_frames=recorder.file_events.end_frames(
                        recorder.channel_writers
                    ),
                    file_end_timestamps=recorder.file_events.end_timestamps(
                        recorder.channel_writers
                    ),
                    file_records=file_records,
                    file_spans=recorder.file_events.spans(recorder.channel_writers),
                    timelines=recorder.file_events.timelines(),
                    finished_files=recorder.file_events.finished(
                        recorder.channel_writers
                    ),
                    discarded_files=recorder.file_events.discarded(
                        recorder.channel_writers
                    ),
                    frames=0,
                    source_name=recorder.source.key,
                    writing_enabled=False,
                )
            )
            return
        previous_writers = recorder.channel_writers
        recorder.remember_writer_stats()
        replay = (
            recovery_failover
            and recorder.suspended_directory is not None
            and recorder.session_directory != recorder.suspended_directory
        )
        tracks = [writer.track for writer in previous_writers]
        recorder.channel_writers = tuple(
            ChannelWriter(
                cfg=recorder.cfg,
                times=recorder.times,
                track=track,
                session_directory=recorder.session_directory,
            )
            for track in tracks
        )
        for writer in recorder.channel_writers:
            writer.set_track_names(recorder.track_names)
        if replay:
            recorder.file_events = SourceFileEvents(
                recorder.channel_writers, recorder.file_events.capture_id
            )
        else:
            recorder.file_events.reset_writers(recorder.channel_writers)
        recorder.runnables = recorder.input_stream, *recorder.channel_writers
        recorder.writing_enabled = True
        if replay:
            try:
                for previous, replacement in zip(
                    previous_writers, recorder.channel_writers, strict=True
                ):
                    previous.replay_to(replacement)
            except (OSError, SoundFileError) as error:
                self.suspend_after_write_error(error)
                return
            files, file_records = recorder.file_events.new_files(
                recorder.channel_writers, recorder.sample_bit_depth
            )
            recorder.update_transport.publish(
                SourceUpdate(
                    channels={},
                    files=files,
                    frames=0,
                    source_name=recorder.source.key,
                    file_records=file_records,
                    file_end_frames=recorder.file_events.end_frames(
                        recorder.channel_writers
                    ),
                    file_end_timestamps=recorder.file_events.end_timestamps(
                        recorder.channel_writers
                    ),
                    file_spans=recorder.file_events.spans(recorder.channel_writers),
                    frame_count=recorder.buffer.timeline_frames,
                    writing_enabled=True,
                )
            )
        recorder.suspended_directory = None

    def suspend_after_write_error(self, error: OSError | SoundFileError) -> None:
        recorder = self.recorder
        recorder.suspended_directory = recorder.session_directory
        for writer in recorder.channel_writers:
            writer.stop_after_write_error()
        recorder.file_events.remember_finished_files(recorder.channel_writers)
        recorder.writing_enabled = False
        recorder.update_transport.publish(
            SourceUpdate(
                channels={},
                files=[],
                frames=0,
                source_name=recorder.source.key,
                writing_enabled=False,
                write_error=str(error),
            )
        )


class SourceRecorder(Runnables):
    sample_count: int = 0

    def __init__(
        self,
        cfg: Cfg,
        control_connection: Connection,
        session_directory: Path,
        stop_event: Any,
        tracks: Sequence[Track],
        update_transport: SourceUpdateSender,
        track_names: SourceTrackNames | None = None,
        waveforms_enabled: bool = False,
        waveform_generation: int = 0,
        writing_enabled: bool = True,
        audio_listener: socket.socket | None = None,
        audio_key: bytes = b'',
        audio_counters: MutableSequence[int] | None = None,
        capture_id: str | None = None,
    ) -> None:
        self.cfg = cfg
        self.session_directory = session_directory
        self.stop_event = stop_event
        self.update_transport = update_transport

        self.source = tracks[0].source
        assert all(t.source == self.source for t in tracks)

        self.name = self.cfg.aliases.display_name(self.source)
        self.buffer = InputBuffer(self.cfg, self.source.samplerate)
        self.windows = CaptureWindows(
            self.source.samplerate,
            cfg.recording.silence_window_seconds,
            cfg.recording.processing_batch_seconds,
        )
        self.ready_audio: deque[BufferedUpdate] = deque()
        self.retained_audio_bytes: dict[str, int] = {}
        self.next_memory_report = 0.0
        self.coalesce_seconds = 0.0
        self.detection_seconds = 0.0
        self.writing_seconds = 0.0
        self.max_window_seconds = 0.0
        self.previous_written_frames = 0
        self.previous_suppressed_frames = 0
        self.previous_max_flush_seconds = 0.0
        self.waveform_skipped = False
        self.batch_frames = max(
            1, round(self.source.samplerate * cfg.recording.processing_batch_seconds)
        )
        self.times = self.cfg.times.scale(self.source.samplerate)
        self.channel_writers = tuple(
            ChannelWriter(
                cfg=self.cfg,
                times=self.times,
                track=t,
                session_directory=self.session_directory,
            )
            for t in tracks
        )
        self.file_events = SourceFileEvents(
            self.channel_writers, capture_id or uuid.uuid4().hex
        )
        self.audio_forwarder: AudioForwarder | None = None
        if audio_listener is not None and audio_counters is not None:
            try:
                self.audio_forwarder = AudioForwarder(
                    audio_listener,
                    audio_key,
                    audio_counters,
                    capture_clock_id(capture_id or self.source.key),
                    self.source.key,
                    self.source.samplerate,
                    self.source.channels,
                    stop_event,
                    self.source.name,
                )
                self.buffer.forward_audio = self.audio_forwarder.offer
            except (OSError, MemoryError):
                audio_counters[ERROR] = 2
                audio_counters[STATE] = FAILED
        self.pending_active_channels: set[int] = set()
        self.pending_config_revisions: list[int] = []
        self.pending_track_layout: list[str] | None = None
        self.track_names: SourceTrackNames = {}
        self.waveform_generation = max(0, waveform_generation - int(waveforms_enabled))
        self.waveforms_enabled = False
        self.writing_enabled = writing_enabled
        self.suspended_directory: Path | None = None
        self.waveform: LiveWaveform | None = None
        self.pending_waveform_layout: WaveformLayoutData | None = None
        self.calibration = SourceCalibration(self.source.samplerate)
        self.control = SourceControlApplier(self, control_connection)
        self.control.set_track_names(track_names or {})
        self.set_waveforms_enabled(waveforms_enabled)

        if isinstance(self.source, InputDevice) and (
            self.cfg.audio.capture_block_frames is not None
            or self.cfg.audio.capture_latency is not None
        ):
            self.input_stream = self.source.input_stream(
                sdtype=cast(SdType, self.cfg.audio.sdtype),
                update_callback=self.buffer.put,
                blocksize=self.cfg.audio.capture_block_frames,
                latency=self.cfg.audio.capture_latency,
            )
        elif isinstance(self.source, FileSource):
            self.input_stream = self.source.input_stream(
                blocksize=min(BLOCKSIZE, self.buffer.capacity_frames),
                sdtype=cast(SdType, self.cfg.audio.sdtype),
                update_callback=lambda update: self.buffer.put(
                    update,
                    cancelled=lambda: (
                        self.stop_event.is_set() or not self.input_stream.running
                    ),
                ),
            )
        else:
            self.input_stream = self.source.input_stream(
                sdtype=cast(SdType, self.cfg.audio.sdtype),
                update_callback=self.buffer.put,
            )
        super().__init__(self.input_stream, *self.channel_writers)
        self.sample_bit_depth = (
            np.dtype((self.cfg.audio.sdtype or SDTYPE).value).itemsize * 8
        )

    def run(self) -> None:
        stop_requested = False

        def request_stop() -> None:
            nonlocal stop_requested
            stop_requested = True

        with (
            handle_termination_signals(request_stop),
            contextlib.suppress(KeyboardInterrupt),
            self,
            self.audio_forwarder or contextlib.nullcontext(),
        ):
            # A finite input may finish before all runnables report running.
            self.running = True
            pending: list[BufferedUpdate] = []
            try:
                while (
                    self.running and not stop_requested and not self.stop_event.is_set()
                ):
                    self.control.receive()
                    if not self.writing_enabled:
                        sleep(POLL_TIMEOUT)
                        continue
                    self._write_ready_audio()
                    if not self.writing_enabled:
                        continue
                    try:
                        pending = pending or self.buffer.get_batch(
                            self.batch_frames,
                            timeout=min(POLL_TIMEOUT, self.windows.wait_seconds),
                        )
                    except Empty:
                        if self.windows.expired:
                            self.flush_pending_audio()
                        if self.input_stream.stopped:
                            break
                    else:
                        self.control.receive()
                        if self.writing_enabled:
                            self.consume_audio(pending)
                            pending = []
            finally:
                # Stop callbacks, then drain accepted audio before closing writers.
                self.control.handler.close()
                self.input_stream.stop()
                if isinstance(self.input_stream, FileInputStream):
                    self.input_stream.join()
                if self.writing_enabled:
                    self.consume_audio(pending)
                    with contextlib.suppress(Empty):
                        while self.writing_enabled:
                            self.consume_audio(
                                self.buffer.get_batch(self.batch_frames, block=False)
                            )
                    self.flush_pending_audio()
                if self.writing_enabled:
                    for writer in self.channel_writers:
                        try:
                            writer.stop()
                        except (OSError, SoundFileError) as error:
                            self.control.suspend_after_write_error(error)
                            break
        self.file_events.remember_finished_files(self.channel_writers)
        files, records = self.file_events.new_files(
            self.channel_writers, self.sample_bit_depth
        )
        self.update_transport.publish(
            SourceUpdate(
                channels=self.final_size_updates() if self.writing_enabled else {},
                files=files,
                frames=0,
                source_name=self.source.key,
                file_records=records,
                file_end_frames=self.file_events.end_frames(self.channel_writers),
                file_end_timestamps=self.file_events.end_timestamps(
                    self.channel_writers
                ),
                file_spans=self.file_events.spans(self.channel_writers),
                timelines=self.file_events.timelines(),
                finished_files=self.file_events.finished(self.channel_writers),
                discarded_files=self.file_events.discarded(self.channel_writers),
                frame_count=self.buffer.timeline_frames,
                capture_events=self.input_loss_events(),
                capture_complete=True,
                buffer_stats=self.capture_stats(),
            )
        )
        if (
            isinstance(self.input_stream, FileInputStream)
            and self.input_stream.error is not None
        ):
            raise self.input_stream.error

    def final_size_updates(self) -> dict[str, ChannelState]:
        updates: dict[str, ChannelState] = {}
        for writer in self.channel_writers:
            if writer.created_files and writer.stopped:
                size = writer.files_written.cached_total_size
                updates[writer.track.name] = ChannelState(
                    file_size=size - writer.reported_size, timestamp=writer.timestamp
                )
                writer.reported_size = size
        return updates

    def input_loss_events(self) -> list[EventRecord]:
        return [
            EventRecord(
                type='input_overflow_unknown',
                timestamp=timestamp_to_json(t),
                source=self.source.key,
                clock_id=capture_clock_id(
                    self.file_events.capture_id or self.source.key
                ),
                frame_count=f,
                reason='unknown_lost_frame_count',
            )
            for f, t in self.buffer.take_unknown_losses()
        ]

    def remember_writer_stats(self) -> None:
        self.previous_written_frames += sum(
            w.frames_written for w in self.channel_writers
        )
        self.previous_suppressed_frames += sum(
            w.suppressed_frames for w in self.channel_writers
        )
        self.previous_max_flush_seconds = max(
            self.previous_max_flush_seconds,
            *(w.max_flush_seconds for w in self.channel_writers),
        )

    def capture_stats(self) -> BufferStats:
        if (now := perf_counter()) >= self.next_memory_report:
            retained = {
                'consumer_windows': array_owners_bytes(
                    [u.update.array for u in self.ready_audio]
                    + ([self.windows.array] if self.windows.array is not None else [])
                ),
            }
            for writer in self.channel_writers:
                for name, size in writer.retained_audio_bytes().items():
                    retained[f'{writer.track.name}:{name}'] = size
            if self.audio_forwarder is not None:
                mailbox = self.audio_forwarder.mailbox
                with mailbox.lock:
                    retained['forwarding'] = array_owners_bytes(
                        b.update.array for b, _ in mailbox.blocks
                    )
            self.retained_audio_bytes = retained
            self.next_memory_report = (
                now + self.cfg.recording.diagnostics_interval_seconds
            )
        return self.buffer.stats.model_copy(
            update=dict(
                retained_audio_bytes=self.retained_audio_bytes,
                processed_frames=self.sample_count,
                written_track_frames=self.previous_written_frames
                + sum(w.frames_written for w in self.channel_writers),
                suppressed_track_frames=self.previous_suppressed_frames
                + sum(w.suppressed_frames for w in self.channel_writers),
                coalesce_seconds=self.coalesce_seconds,
                detection_seconds=self.detection_seconds,
                writing_seconds=self.writing_seconds,
                max_window_seconds=self.max_window_seconds,
                max_flush_seconds=max(
                    self.previous_max_flush_seconds,
                    *(w.max_flush_seconds for w in self.channel_writers),
                ),
            )
        )

    def consume_audio(self, updates: list[BufferedUpdate]) -> None:
        started = perf_counter()
        for update in updates:
            if limit := self.times.total_run_time:
                if update.start_frame >= limit:
                    self.running = False
                    break
                if update.end_frame >= limit:
                    self.running = False
                    update = update._replace(
                        update=Update(
                            update.update.array[: limit - update.start_frame],
                            update.update.timestamp,
                            update.update.status,
                        ),
                        end_frame=limit,
                    )
            self.ready_audio.extend(self.windows.receive(update))
        self.coalesce_seconds += perf_counter() - started
        self._write_ready_audio()

    def flush_pending_audio(self) -> None:
        if not self.writing_enabled:
            return
        if (pending := self.windows.flush()) is not None:
            self.ready_audio.append(pending)
        self._write_ready_audio()

    def set_waveforms_enabled(self, enabled: bool) -> None:
        if enabled == self.waveforms_enabled:
            return
        self.waveforms_enabled = enabled
        if not enabled:
            self.waveform = None
            self.pending_waveform_layout = None
            return
        self.reset_waveform()

    def reset_waveform(self) -> None:
        if not self.waveforms_enabled:
            return
        self.waveform_generation += 1
        tracks = [
            WaveformTrackLayout(
                channels=list(writer.track.channels),
                name=track_name(self.track_names, writer.track) or writer.track.name,
            )
            for writer in self.channel_writers
        ]
        self.waveform = LiveWaveform(
            source=self.source.key,
            sample_rate=self.source.samplerate,
            tracks=tracks,
            generation=self.waveform_generation,
            bucket_milliseconds=self.cfg.console.waveform_bucket_milliseconds,
            batch_milliseconds=self.cfg.console.waveform_batch_milliseconds,
        )
        self.pending_waveform_layout = self.waveform.layout
        self.waveform_skipped = False

    def _write_ready_audio(self) -> None:
        while self.ready_audio and self.writing_enabled:
            self._receive_update(self.ready_audio.popleft())

    def _receive_update(self, u: BufferedUpdate) -> None:
        window_started = perf_counter()
        update = u.update
        invalid = 0
        if update.array.dtype.kind == 'f':
            finite = np.isfinite(update.array)
            invalid = finite.size - np.count_nonzero(finite)
            if invalid:
                update = update._replace(array=np.where(finite, update.array, 0))
        if Format.mp3 in self.cfg.audio.formats and update.array.dtype == np.float32:
            # mp3 and float32 crashes every time on my machine
            update = update._replace(array=update.array.astype(np.float64))
        u = u._replace(update=update)

        end_timestamp = update.timestamp + len(update.array) / self.source.samplerate
        cb = {c: c.to_block(update.array) for c in self.channel_writers}
        self.detection_seconds += perf_counter() - window_started
        waveform_batches: list[WaveformBatchData] = []
        waveform_warning: str | None = None
        if (
            self.waveform is not None
            and self.buffer.stats.oldest_buffer_seconds
            >= self.cfg.recording.processing_batch_seconds
        ):
            self.waveform_skipped = True
        elif self.waveform is not None:
            if self.waveform_skipped:
                self.reset_waveform()
            try:
                waveform_batches = self.waveform.receive(
                    list(cb.values()), u.start_frame, update.timestamp
                )
            except ValueError as e:
                self.waveforms_enabled = False
                self.waveform = None
                self.pending_waveform_layout = None
                waveform_warning = (
                    f'Device {self.source.name}: Live waveforms disabled: {e}'
                )
        detection_started = perf_counter()
        should_record = {
            c: c.should_record(b)
            or (
                u.uncertain
                and max(abs(float(min(b.min))), abs(float(max(b.max)))) / b.scale
                >= db_to_amplitude(c.noise_floor)
            )
            for c, b in cb.items()
        }
        band_should_record = self.cfg.recording.band_mode and any(
            should_record.values()
        )
        self.detection_seconds += perf_counter() - detection_started
        msgs: dict[str, ChannelState] = {}
        write_started = perf_counter()
        pending = iter(cb.items())
        try:
            for writer, block in pending:
                forced = bool(set(writer.track.channels) & self.pending_active_channels)
                msgs[writer.track.name] = writer.receive_update(
                    block,
                    end_timestamp,
                    should_record[writer]
                    or band_should_record
                    or forced
                    or bool(invalid)
                    or bool(update.status),
                    u.end_frame,
                )
        except (OSError, SoundFileError) as error:
            for writer, block in pending:
                writer.retain_unwritten(block, u.start_frame, update.timestamp)
            self.control.suspend_after_write_error(error)
            return
        self.writing_seconds += perf_counter() - write_started
        self.max_window_seconds = max(
            self.max_window_seconds, perf_counter() - window_started
        )
        self.pending_active_channels = set()
        calibration = self.calibration.update(cb)
        files, file_records = self.file_events.new_files(
            self.channel_writers, update.array.dtype.itemsize * 8
        )
        self.sample_count += len(update.array)
        stats = self.capture_stats()
        stats.max_write_seconds = max(
            stats.max_write_seconds,
            *(state.max_write_seconds for state in msgs.values()),
        )
        buffer_warnings = self.buffer.warnings(self.source.name, update.timestamp)
        if invalid:
            buffer_warnings.append(
                f'Device {self.source.name}: replaced {invalid} non-finite '
                f'samples with zero in frames [{u.start_frame}, {u.end_frame})'
            )
        if waveform_warning is not None:
            buffer_warnings.append(waveform_warning)
        if update.status:
            if update.status == 'input overflow':
                buffer_warnings.append(
                    f'Device {self.source.name}: PortAudio input overflow; '
                    'lost frame count unknown'
                )
            else:
                buffer_warnings.append(
                    f'Device {self.source.name} input status: {update.status}'
                )
        track_layout, self.pending_track_layout = self.pending_track_layout, None
        config_revisions, self.pending_config_revisions = (
            self.pending_config_revisions,
            [],
        )
        file_end_frames = self.file_events.end_frames(self.channel_writers)
        file_end_timestamps = self.file_events.end_timestamps(self.channel_writers)
        waveform_layout, self.pending_waveform_layout = (
            self.pending_waveform_layout,
            None,
        )
        self.update_transport.publish(
            SourceUpdate(
                channels=msgs,
                files=files,
                frames=len(update.array),
                source_name=self.source.key,
                timestamp=end_timestamp,
                buffer_stats=stats,
                buffer_warnings=buffer_warnings,
                file_records=file_records,
                file_end_frames=file_end_frames,
                file_spans=self.file_events.spans(self.channel_writers),
                timelines=self.file_events.timelines(),
                finished_files=self.file_events.finished(self.channel_writers),
                discarded_files=self.file_events.discarded(self.channel_writers),
                file_end_timestamps=file_end_timestamps,
                frame_count=u.end_frame,
                marker_position=MarkerPosition(
                    source=self.source.key,
                    clock_id=capture_clock_id(
                        self.file_events.capture_id or self.source.name
                    ),
                    frame=u.end_frame,
                    sample_rate=self.source.samplerate,
                    observed_at=timestamp_to_json(end_timestamp),
                ),
                track_state_frames=dict.fromkeys(msgs, u.end_frame),
                track_state_timestamps=dict.fromkeys(msgs, end_timestamp),
                calibration=calibration,
                capture_events=self.input_loss_events(),
                track_layout=track_layout,
                config_revisions_applied=config_revisions or None,
                waveform_layout=waveform_layout,
                waveform_batches=waveform_batches or None,
            )
        )

        if (total := self.times.total_run_time) and self.sample_count >= total:
            self.running = False
