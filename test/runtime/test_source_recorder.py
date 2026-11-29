import threading
import time
from collections import deque
from collections.abc import Callable
from multiprocessing import Pipe
from pathlib import Path

import numpy as np
import pytest
import soundfile
from threa import Runnable

from recs.audio.block import Block
from recs.base import memory
from recs.base.state import ChannelState
from recs.base.types import Active
from recs.base.waveform import WaveformBatchData, WaveformTrackData
from recs.cfg.cfg import Cfg
from recs.cfg.device import InputDevice
from recs.cfg.source import Update
from recs.cfg.time_settings import amplitude_to_db
from recs.cfg.track import Track
from recs.recording import capture_events
from recs.runtime import (
    input_buffer,
    source_messages,
    source_recorder,
    source_transport,
)
from recs.runtime.capture_windows import CaptureWindows
from recs.runtime.input_buffer import InputBuffer
from recs.runtime.source_calibration import SourceCalibration
from recs.runtime.source_messages import SourceUpdate
from recs.runtime.source_recorder import SourceRecorder
from recs.runtime.source_transport import SourceUpdateTransport


def test_input_buffer_drops_updates_when_memory_reserve_is_reached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(memory, 'available_bytes', lambda: 0)
    buffer = InputBuffer(Cfg(memory_reserve_megabytes=200), samplerate=48_000)
    update = Update(np.zeros((512, 1)), 10.0)

    buffer.put(update)

    assert buffer.stats.dropped_blocks == 1
    assert buffer.stats.dropped_frames == 512
    assert buffer.stats.last_drop_timestamp == 10.0


def test_input_buffer_queue_uses_audio_seconds_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(memory, 'available_bytes', lambda: 400_000_000)
    buffer = InputBuffer(
        Cfg(audio_buffer_seconds=1, memory_reserve_megabytes=200), samplerate=1_000
    )
    buffer.put(Update(np.zeros((100, 1)), 10.0))

    assert buffer.stats.queued_seconds == 0.1
    assert buffer.get(block=False).end_frame == 100
    assert buffer.stats.queued_seconds == 0


def test_input_buffer_drops_updates_when_queue_is_full(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(memory, 'available_bytes', lambda: 400_000_000)
    buffer = InputBuffer(
        Cfg(audio_buffer_seconds=0.1, memory_reserve_megabytes=200), samplerate=1_000
    )
    buffer.put(Update(np.zeros((100, 1)), 10.0))
    buffer.put(Update(np.zeros((100, 1)), 11.0))

    assert buffer.stats.dropped_blocks == 1
    assert buffer.stats.dropped_frames == 100
    assert buffer.stats.last_drop_timestamp == 11.0


def test_input_buffer_waits_for_its_first_callback() -> None:
    buffer = InputBuffer(Cfg(), samplerate=48_000)
    received: list[object] = []
    thread = threading.Thread(
        target=lambda: received.append(buffer.get(timeout=0.1).update)
    )
    thread.start()

    update = Update(np.zeros((512, 1)), 10.0)
    buffer.put(update)
    thread.join()

    assert received == [update]


def test_input_buffer_timeline_includes_dropped_updates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    values = iter([400_000_000, 0, 400_000_000])
    timestamps = iter([1.0, 2.0, 3.0, 3.0])
    monkeypatch.setattr(memory, 'available_bytes', lambda: next(values))
    monkeypatch.setattr(input_buffer, 'monotonic', lambda: next(timestamps))
    buffer = InputBuffer(
        Cfg(memory_check_period=1, memory_reserve_megabytes=200), samplerate=48_000
    )
    first = Update(np.zeros((512, 1)), 10.0)
    dropped = Update(np.zeros((256, 1)), 11.0)
    third = Update(np.zeros((128, 1)), 12.0)

    buffer.put(first)
    buffer.check_memory()
    buffer.put(dropped)
    assert buffer.get(block=False).end_frame == 512
    buffer.put(third)

    result = buffer.get(block=False)
    assert result.start_frame == 768
    assert result.end_frame == 896


def test_input_buffer_reports_dropped_frames_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(memory, 'available_bytes', lambda: 0)
    cfg = Cfg(memory_reserve_megabytes=200)
    buffer = InputBuffer(cfg, samplerate=48_000)
    update = Update(np.zeros((512, 1)), 10.0)

    buffer.put(update)
    warnings = buffer.warnings('Mic', 10.0)

    assert warnings == ['Device Mic: Dropped 512 frames in processing']
    assert buffer.warnings('Mic', 10.5) == []


def test_source_updates_do_not_block_when_parent_read_blocks() -> None:
    connection = BlockingConnection()
    transport = SourceUpdateTransport(connection)
    first = SourceUpdate(
        channels={'1': ChannelState()},
        files=[],
        frames=512,
        source_name='Mic',
    )
    second = first._replace(frames=256)
    transport.start()
    transport.publish(first)
    assert connection.started.wait(0.1)

    start = time.monotonic()
    transport.publish(second)

    assert time.monotonic() - start < 0.1
    connection.release.set()
    assert connection.finished.wait(0.1)
    transport.stop()


def test_source_update_finish_waits_for_final_send() -> None:
    connection = BlockingConnection()
    transport = SourceUpdateTransport(connection)
    transport.start()
    transport.publish(
        SourceUpdate(
            channels={'1': ChannelState()},
            files=[],
            frames=512,
            source_name='Mic',
        )
    )
    assert connection.started.wait(0.1)
    finished = threading.Event()
    thread = threading.Thread(target=lambda: (transport.finish(), finished.set()))
    thread.start()

    assert not finished.wait(0.01)
    connection.release.set()
    thread.join(0.1)

    assert finished.is_set()


def test_source_update_finish_has_a_deadline() -> None:
    connection = BlockingConnection()
    transport = SourceUpdateTransport(connection)
    transport.start()
    transport.publish(SourceUpdate(channels={}, files=[], frames=0, source_name='Mic'))
    assert connection.started.wait(0.1)

    try:
        assert not transport.finish(timeout=0.01)
    finally:
        connection.release.set()
        transport.thread.join(1)


def test_source_update_finish_returns_after_the_reader_disconnects() -> None:
    reader, writer = Pipe(duplex=False)
    reader.close()
    transport = SourceUpdateTransport(writer)
    transport.start()
    update = SourceUpdate(channels={}, files=[], frames=0, source_name='Mic')
    transport.publish(update)
    transport.thread.join(1)
    # Updates arriving after the failed send must not create another finish wait.
    transport.publish(update)
    finisher = threading.Thread(target=transport.finish, daemon=True)
    finisher.start()
    try:
        finisher.join(1)
        assert not finisher.is_alive()
        assert not transport.thread.is_alive()
    finally:
        transport.idle.set()
        finisher.join(1)
        writer.close()


def test_source_update_transport_reports_blocked_send_time() -> None:
    connection = BlockingConnection()
    transport = SourceUpdateTransport(connection)
    update = SourceUpdate(
        channels={'1': ChannelState()},
        files=[],
        frames=512,
        source_name='Mic',
        buffer_stats=source_messages.BufferStats(),
    )
    transport.start()

    transport.publish(update)
    assert connection.started.wait(0.1)
    time.sleep(0.01)
    transport.publish(update)
    connection.release.set()
    assert connection.finished.wait(0.1)
    assert _eventually(lambda: len(connection.messages) == 2)

    second = connection.messages[1]
    assert isinstance(second, SourceUpdate)
    assert second.buffer_stats is not None
    assert second.buffer_stats.source_update_age_seconds > 0
    assert second.buffer_stats.max_source_update_send_seconds > 0
    transport.stop()


@pytest.mark.parametrize('capture_block_frames', [None, 257])
@pytest.mark.parametrize('record_everything', [True, False])
def test_source_recorder_records_input_that_finishes_during_startup(
    tmp_path: Path,
    capture_block_frames: int | None,
    record_everything: bool,
) -> None:
    source = InputDevice(
        {'default_samplerate': 48_000, 'max_input_channels': 1, 'name': 'Mic'}
    )
    audio = np.full((48_000, 1), 0.5, dtype=np.float32)

    def input_stream(
        sdtype: object,
        update_callback: Callable[[Update], None],
        blocksize: int | None = None,
        *,
        latency: float | None = None,
    ) -> Runnable:
        assert blocksize == capture_block_frames
        assert latency == 0.1

        class ImmediateInputStream(Runnable):
            def start(self) -> None:
                super().start()
                update_callback(
                    Update(audio, 1.0, '' if record_everything else 'input overflow')
                )
                self.stop()

        return ImmediateInputStream()

    source.input_stream = input_stream
    recorder = SourceRecorder(
        Cfg(
            record_everything=record_everything,
            formats=['wav'],
            output_directory=str(tmp_path),
            capture_block_frames=capture_block_frames,
            capture_latency='100ms',
        ),
        OneMessageControlConnection(source_messages.SourceControl(), threading.Event()),
        tmp_path,
        threading.Event(),
        [Track(source, '1')],
        SourceUpdateTransport(BlockingConnection()),
    )

    recorder.run()

    files = recorder.channel_writers[0].files_written
    assert len(files) == 1
    assert files[0].is_relative_to(tmp_path)
    recorded, sample_rate = soundfile.read(files[0], always_2d=True)
    assert sample_rate == 48_000
    np.testing.assert_array_equal(recorded, audio)
    stats = recorder.capture_stats()
    assert stats.received_frames == stats.processed_frames == 48_000
    assert stats.written_track_frames == 48_000
    assert stats.suppressed_track_frames == stats.queued_memory_bytes == 0
    assert stats.callback_count == 1


def test_source_recorder_runs_control_updates_without_audio(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = InputDevice(
        {
            'default_samplerate': 48_000,
            'max_input_channels': 1,
            'name': 'Mic',
        }
    )
    stop_event = threading.Event()
    cfg = Cfg(record_everything=True)
    connection = OneMessageControlConnection(
        source_messages.SourceControl(
            cfg=cfg,
            cfg_revision=1,
            waveforms_enabled=True,
        ),
        stop_event,
    )
    source.input_stream = lambda sdtype, update_callback: IdleInputStream()
    monkeypatch.setattr(source_recorder, 'InputBuffer', IdleInputBuffer)

    recorder = SourceRecorder(
        Cfg(),
        connection,
        Path('session'),
        stop_event,
        [Track(source, '1')],
        SourceUpdateTransport(BlockingConnection()),
    )

    assert recorder.cfg.recording.record_everything is False
    set_cfg = recorder.control.handler.set_cfg

    def apply_cfg(cfg: Cfg, revision: int | None) -> None:
        set_cfg(cfg, revision)
        stop_event.set()

    recorder.control.handler.set_cfg = apply_cfg
    recorder.run()

    assert recorder.cfg.recording.record_everything is True
    assert recorder.buffer.cfg.recording.record_everything is True
    assert recorder.pending_config_revisions == [1]
    assert recorder.waveform is not None
    assert recorder.pending_waveform_layout is not None


@pytest.mark.parametrize('write_error', [False, True])
def test_source_recorder_replays_only_after_error_and_directory_switch(
    tmp_path: Path, write_error: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = InputDevice(
        {'name': 'Mic', 'max_input_channels': 1, 'default_samplerate': 48_000}
    )
    source.input_stream = lambda sdtype, update_callback: IdleInputStream()
    cfg = Cfg(
        output_directory=str(tmp_path),
        formats=['wav'],
        record_everything=True,
        flush_time=0,
        flush_overlap_time=0.5,
    )
    transport = SourceUpdateTransport(BlockingConnection())
    recorder = SourceRecorder(
        cfg,
        EmptyControlConnection(),
        tmp_path / 'old',
        threading.Event(),
        [Track(source, '1')],
        transport,
    )
    block = Block(block=np.ones((48_000, 1), dtype=np.int16))
    recorder.channel_writers[0].receive_update(block, 1.0, timeline_frame=48_000)
    recorder.buffer.timeline_frames = 48_000
    if write_error:
        close = soundfile.SoundFile.close

        def failed_close(file: soundfile.SoundFile) -> None:
            if file.closed:
                return
            close(file)
            raise soundfile.LibsndfileError(2, 'Native close failure: ')

        with monkeypatch.context() as patches:
            patches.setattr(soundfile.SoundFile, 'close', failed_close)
            recorder.control.set_writing_enabled(False)
        failure = transport.events[-1]
        assert isinstance(failure, SourceUpdate)
        assert failure.write_error and 'Native close failure' in failure.write_error
        assert not recorder.writing_enabled
    else:
        recorder.control.set_writing_enabled(False)

    recorder.control.set_session_directory(tmp_path / 'new')
    recorder.control.set_writing_enabled(True, recovery_failover=write_error)

    replacement = recorder.channel_writers[0]
    assert bool(replacement.files_written) == write_error
    if write_error:
        replay = transport.events[-1]
        assert isinstance(replay, SourceUpdate)
        assert replay.file_records is not None
        assert replay.file_records[0].start_frame == 24_000
        assert replay.file_spans is not None
        assert next(iter(replay.file_spans.values()))[0].start == 24_000
    replacement.receive_update(block, 2.0, timeline_frame=96_000)
    replacement.stop()
    assert soundfile.info(replacement.files_written[0]).frames == (
        48_000 + (24_000 if write_error else 0)
    )


def test_source_update_merge_summarizes_warning_backlog() -> None:
    first = SourceUpdate(
        channels={'1': ChannelState()},
        files=[],
        frames=1,
        source_name='Mic',
        buffer_warnings=[f'warning {i}' for i in range(40)],
    )
    second = first._replace(
        frames=2, buffer_warnings=[f'warning {i}' for i in range(40, 80)]
    )

    result = source_transport._merge_updates(first, second)

    assert result.buffer_warnings is not None
    assert len(result.buffer_warnings) == source_transport.MAX_MERGED_WARNINGS
    assert result.buffer_warnings[0] == (
        'Dropped 17 older source warnings while parent was busy'
    )
    assert result.buffer_warnings[1] == 'warning 17'
    assert result.buffer_warnings[-1] == 'warning 79'


def test_source_update_merge_preserves_earliest_track_state_timing() -> None:
    active = ChannelState(is_active=True)
    first = SourceUpdate(
        channels={'1': active},
        files=[],
        frames=4096,
        source_name='Mic',
        timestamp=1.0,
        frame_count=4096,
        track_state_frames={'1': 4096},
        track_state_timestamps={'1': 1.0},
    )
    second = first._replace(
        frames=4096,
        timestamp=2.0,
        frame_count=8192,
        track_state_frames={'1': 8192},
        track_state_timestamps={'1': 2.0},
    )

    result = source_transport._merge_updates(first, second)

    assert result.frame_count == 8192
    assert result.timestamp == 2.0
    assert result.track_state_frames == {'1': 4096}
    assert result.track_state_timestamps == {'1': 1.0}


def test_source_update_merge_uses_new_track_state_timing_after_transition() -> None:
    first = SourceUpdate(
        channels={'1': ChannelState(is_active=True)},
        files=[],
        frames=4096,
        source_name='Mic',
        timestamp=1.0,
        frame_count=4096,
        track_state_frames={'1': 4096},
        track_state_timestamps={'1': 1.0},
    )
    second = first._replace(
        channels={'1': ChannelState(is_active=False)},
        timestamp=2.0,
        frame_count=8192,
        track_state_frames={'1': 8192},
        track_state_timestamps={'1': 2.0},
    )

    result = source_transport._merge_updates(first, second)

    assert result.track_state_frames == {'1': 8192}
    assert result.track_state_timestamps == {'1': 2.0}


def test_source_update_merge_preserves_file_metadata_backlog() -> None:
    files = [Path(f'{i}.wav') for i in range(514)]
    first_files = files[:400]
    second_files = files[400:]
    first = SourceUpdate(
        channels={'1': ChannelState()},
        files=first_files,
        frames=1,
        source_name='Mic',
        file_records=[
            capture_events.SourceFile(
                path=p,
                source_name='Mic',
                track_name='1',
                source_channels=[1],
                channels=1,
                sample_rate=48_000,
                bit_depth=32,
            )
            for p in first_files
        ],
        file_end_frames=dict.fromkeys(first_files, 1),
    )
    second = first._replace(
        files=second_files,
        frames=2,
        file_records=[
            capture_events.SourceFile(
                path=p,
                source_name='Mic',
                track_name='1',
                source_channels=[1],
                channels=1,
                sample_rate=48_000,
                bit_depth=32,
            )
            for p in second_files
        ],
        file_end_frames=dict.fromkeys(second_files, 2),
    )

    result = source_transport._merge_updates(first, second)

    assert len(result.files) == len(files)
    assert result.files[0] == files[0]
    assert result.files[-1] == files[-1]
    assert result.file_records is not None
    assert len(result.file_records) == len(files)
    assert result.file_end_frames is not None
    assert len(result.file_end_frames) == len(files)


def test_source_events_survive_blocked_send_and_precede_failure() -> None:
    connection = BlockingConnection()
    transport = SourceUpdateTransport(connection)
    telemetry = SourceUpdate(channels={}, files=[], frames=1, source_name='Mic')
    transport.start()
    transport.publish(telemetry)
    assert connection.started.wait(0.1)

    files = [Path(f'{i}.wav') for i in range(514)]
    for path in files:
        transport.publish(telemetry._replace(files=[path], frames=0))
    transport.publish(source_messages.SourceFailure('failed', 'Mic'))
    connection.release.set()

    assert transport.finish(timeout=2)
    delivered = connection.messages[1:]
    assert [
        p for u in delivered[:-1] if isinstance(u, SourceUpdate) for p in u.files
    ] == files
    assert delivered[-1] == source_messages.SourceFailure('failed', 'Mic')


def test_source_event_backlog_fails_explicitly_when_full(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(source_transport, 'MAX_PENDING_EVENTS', 2)
    connection = BlockingConnection()
    transport = SourceUpdateTransport(connection)
    transport.start()
    transport.publish(SourceUpdate(channels={}, files=[], frames=1, source_name='Mic'))
    assert connection.started.wait(0.1)
    for index in range(2):
        transport.publish(
            SourceUpdate(
                channels={}, files=[Path(f'{index}.wav')], frames=0, source_name='Mic'
            )
        )

    with pytest.raises(RuntimeError, match='Source event transport is full'):
        transport.publish(
            SourceUpdate(
                channels={}, files=[Path('2.wav')], frames=0, source_name='Mic'
            )
        )
    connection.release.set()
    assert transport.finish(timeout=1)


def test_source_update_merge_bounds_live_waveform_backlog() -> None:
    first = SourceUpdate(
        channels={'1': ChannelState()},
        files=[],
        frames=1,
        source_name='Mic',
        waveform_batches=[_waveform_batch(i) for i in range(4)],
    )
    second = first._replace(
        frames=2,
        waveform_batches=[_waveform_batch(i) for i in range(4, 8)],
    )

    result = source_transport._merge_updates(first, second)

    assert result.waveform_batches is not None
    assert [b.sequence for b in result.waveform_batches] == [3, 4, 5, 6, 7]
    assert result.waveform_batches[0].dropped_batches == 3


def test_source_calibration_measures_exactly_half_a_second() -> None:
    source = InputDevice(
        {
            'default_samplerate': 1_000,
            'max_input_channels': 1,
            'name': 'Mic',
        }
    )
    track = Track(source, '1')
    calibration = SourceCalibration(source.samplerate)
    calibration.start(['1'])
    writer = CalibrationWriter(track)
    quiet = np.tile(np.array([-0.1, 0.1]), (400, 1))
    measured = np.tile(np.array([-0.2, 0.2]), (100, 1))
    ignored = np.tile(np.array([-0.9, 0.9]), (300, 1))

    assert calibration.update({writer: Block(block=quiet)}) is None
    result = calibration.update(
        {writer: Block(block=np.concatenate((measured, ignored)))}
    )

    assert result == {'1': amplitude_to_db(0.2)}


def test_source_track_change_closes_writers_before_next_buffer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = InputDevice(
        {
            'default_samplerate': 48_000,
            'max_input_channels': 2,
            'name': 'Mic',
        }
    )
    recorder = object.__new__(SourceRecorder)
    recorder.cfg = Cfg()
    recorder.windows = CaptureWindows(source.samplerate, 0.05, 0.1)
    recorder.ready_audio = deque()
    recorder.writing_enabled = True
    recorder.previous_written_frames = 0
    recorder.previous_suppressed_frames = 0
    recorder.previous_max_flush_seconds = 0.0
    recorder.session_directory = Path('session')
    recorder.times = recorder.cfg.times.scale(source.samplerate)
    recorder.input_stream = object()
    original = ReconfiguredWriter(recorder.cfg, recorder.times, Track(source, '1-2'))
    recorder.channel_writers = (original,)
    recorder.file_counts = [0]
    recorder.file_events = capture_events.SourceFileEvents(recorder.channel_writers)
    recorder.pending_active_channels = set()
    recorder.pending_track_layout = None
    recorder.waveforms_enabled = False
    recorder.calibration = SourceCalibration(source.samplerate)
    monkeypatch.setattr(source_recorder, 'ChannelWriter', ReconfiguredWriter)
    control = source_recorder.SourceControlApplier(recorder, EmptyControlConnection())

    control.set_tracks([Track(source, '1'), Track(source, '2')], {'Mic': {'VL': 1}})

    assert original.stopped
    assert [writer.track.name for writer in recorder.channel_writers] == ['1', '2']
    assert recorder.pending_active_channels == {1, 2}
    assert recorder.pending_track_layout == ['1', '2']


def test_source_file_events_handles_discarded_candidate_files() -> None:
    source = InputDevice(
        {
            'default_samplerate': 48_000,
            'max_input_channels': 2,
            'name': 'Mic',
        }
    )
    writer = EventWriter(Track(source, '1'))
    events = capture_events.SourceFileEvents([writer])
    first = Path('discarded.wav')
    second = Path('kept.wav')

    writer.add_file(first)
    assert events.new_files([writer], bit_depth=32)[0] == [first]

    writer.files_written.clear()
    assert events.new_files([writer], bit_depth=32)[0] == []

    writer.add_file(second)
    assert events.new_files([writer], bit_depth=32)[0] == [second]


def test_source_file_events_records_track_name_and_source_channels() -> None:
    source = InputDevice(
        {
            'default_samplerate': 48_000,
            'max_input_channels': 3,
            'name': 'Mic',
        }
    )
    writer = EventWriter(Track(source, '2-3'))
    writer.track_names = {source.key: {'Room': 2}}
    events = capture_events.SourceFileEvents([writer])
    path = Path('room.wav')
    writer.add_file(path)

    files, records = events.new_files([writer], bit_depth=32)

    assert files == [path]
    assert records == [
        capture_events.SourceFile(
            path=path,
            source_name='Mic',
            track_name='Room',
            source_channels=[2, 3],
            channels=2,
            sample_rate=48_000,
            bit_depth=32,
            start_frame=1,
            start_timestamp=1.0,
        )
    ]


class EventWriter:
    def __init__(self, track: Track) -> None:
        self.track = track
        self.track_names: dict[str, dict[str, int]] = {}
        self.files_written: list[Path] = []
        self.created_files: list[Path] = []
        self.file_start_frames: dict[Path, int] = {}
        self.file_start_timestamps: dict[Path, float] = {}
        self.file_trigger_frames: dict[Path, int] = {}
        self.file_end_frames: dict[Path, int] = {}
        self.file_end_timestamps: dict[Path, float] = {}

    def add_file(self, path: Path) -> None:
        self.files_written.append(path)
        self.created_files.append(path)
        self.file_start_frames[path] = len(self.files_written)
        self.file_start_timestamps[path] = float(len(self.files_written))


class ReconfiguredWriter:
    frames_written = 0
    suppressed_frames = 0
    max_flush_seconds = 0.0

    def __init__(
        self,
        cfg: Cfg,
        times: object,
        track: Track,
        session_directory: Path | None = None,
    ) -> None:
        self.track = track
        self.session_directory = session_directory
        self.file_end_frames: dict[object, int] = {}
        self.file_end_timestamps: dict[object, float] = {}
        self.file_spans: dict[Path, list[object]] = {}
        self.finished_files: set[Path] = set()
        self.discarded_files: set[Path] = set()
        self.observed_ranges: list[object] = []
        self.stopped = False
        self.active = Active.active

    def set_track_names(self, track_names: dict[str, dict[str, int]]) -> None:
        pass

    def stop(self) -> None:
        self.stopped = True


class CalibrationWriter:
    def __init__(self, track: Track) -> None:
        self.track = track


class BlockingConnection:
    def __init__(self) -> None:
        self.started = threading.Event()
        self.release = threading.Event()
        self.finished = threading.Event()
        self.messages: list[object] = []

    def send(self, message: object) -> None:
        self.started.set()
        self.release.wait()
        self.messages.append(message)
        self.finished.set()


class EmptyControlConnection:
    def poll(self) -> bool:
        return False


class OneMessageControlConnection:
    def __init__(self, message: object, stop_event: threading.Event) -> None:
        self.message: object | None = message
        self.stop_event = stop_event

    def poll(self) -> bool:
        return self.message is not None

    def recv(self) -> object:
        message = self.message
        self.message = None
        return message


class IdleInputBuffer:
    timeline_frames = 0
    stats = source_messages.BufferStats()

    def __init__(self, cfg: Cfg, samplerate: float) -> None:
        self.cfg = cfg
        self.samplerate = samplerate

    def get_batch(self, *args: object, **kwargs: object) -> object:
        raise source_recorder.Empty

    def put(self, update: object) -> None:
        pass

    def take_unknown_losses(self) -> list[tuple[int, float]]:
        return []


class IdleInputStream(Runnable):
    pass


def _eventually(check: Callable[[], bool]) -> bool:
    deadline = time.monotonic() + 1
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(0.01)
    return False


def _waveform_batch(sequence: int) -> WaveformBatchData:
    return WaveformBatchData(
        source='Mic',
        generation=1,
        sequence=sequence,
        sample_rate=48_000,
        bucket_frames=960,
        start_frame=sequence * 4_800,
        start_timestamp=100 + sequence / 10,
        present=[True] * 5,
        tracks=[
            WaveformTrackData(
                channels=[1],
                minimum=[[-0.1] * 5],
                maximum=[[0.1] * 5],
            )
        ],
    )
