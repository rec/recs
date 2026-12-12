import multiprocessing as mp
import os
import struct
import threading
import time
from pathlib import Path
from typing import Any

import numpy as np
import pytest
import sounddevice
import soundfile

from recs.base.errors import RecsError
from recs.cfg.cfg import Cfg
from recs.cfg.device import InputDevice
from recs.cfg.file_source import FileSource
from recs.cfg.track import Track
from recs.runtime import source_process, source_transport
from recs.runtime.source_messages import SourceControl, SourceFailure, SourceUpdate
from recs.runtime.source_process import SourceProcess


def send_incomplete_final_update(
    update_connection: mp.connection.Connection, **kwargs: object
) -> None:
    update_connection.send(
        SourceUpdate(channels={}, files=[], frames=1, source_name='Mic')
    )
    os.write(update_connection.fileno(), struct.pack('!i', 1_000_000) + b'x')
    time.sleep(10)


@pytest.mark.skipif(os.name == 'nt', reason='Uses a POSIX pipe descriptor')
def test_join_can_terminate_a_child_during_a_partial_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(source_process, 'mp', mp.get_context('spawn'))
    monkeypatch.setattr(
        source_process, '_run_source_recorder', send_incomplete_final_update
    )
    source = InputDevice(
        {'default_samplerate': 48_000, 'max_input_channels': 1, 'name': 'Mic'}
    )
    owner = SourceProcess(Cfg(), [Track(source, '1')], Path('session'))
    owner.start()
    try:
        deadline = time.monotonic() + 10
        updates = owner.take_updates()
        while not updates and time.monotonic() < deadline:
            time.sleep(0.01)
            updates = owner.take_updates()
        assert [u.frames for u in updates if isinstance(u, SourceUpdate)] == [1]
        assert owner.take_updates() == []
        assert owner.is_alive
        owner.join(timeout=0.1)
        assert not owner.is_alive
        failures = [u for u in owner.take_updates() if isinstance(u, SourceFailure)]
        assert len(failures) == 1
        assert failures[0].stop_kind == 'forced_termination'
    finally:
        if owner.is_alive:
            owner.process.terminate()
            owner.join()


def send_large_final_update(
    update_connection: mp.connection.Connection, **kwargs: object
) -> None:
    update_connection.send(
        SourceUpdate(channels={}, files=[], frames=1, source_name='Mic')
    )
    update_connection.send(
        SourceUpdate(
            channels={},
            files=[],
            frames=48_000,
            source_name='Mic',
            buffer_warnings=['final update ' * 100_000],
        )
    )


def test_join_drains_large_final_update_before_waiting_for_child_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(source_process, 'mp', mp.get_context('spawn'))
    monkeypatch.setattr(source_process, 'MAX_RECEIVED_UPDATES', 1)
    monkeypatch.setattr(source_process, '_run_source_recorder', send_large_final_update)
    source = InputDevice(
        {'default_samplerate': 48_000, 'max_input_channels': 1, 'name': 'Mic'}
    )
    owner = SourceProcess(Cfg(), [Track(source, '1')], Path('session'))
    owner.start()
    try:
        updates: list[SourceUpdate | SourceFailure] = []
        # Exclude interpreter startup from the drain deadline. Leave the
        # first update queued so the second send still needs join to drain.
        deadline = time.monotonic() + 15
        while owner.received.empty() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not owner.received.empty()
        owner.join(timeout=2, consume=updates.append)
        assert owner.process.exitcode == 0
        assert [u.frames for u in updates if isinstance(u, SourceUpdate)] == [1, 48_000]
        assert isinstance(updates[-1], SourceUpdate)
        assert updates[-1].buffer_warnings == ['final update ' * 100_000]
        assert not owner.is_alive
    finally:
        if owner.is_alive:
            owner.process.terminate()
            owner.join()


class FakeConnection:
    closed: bool = False

    def __init__(self) -> None:
        self.sent: list[object] = []

    def close(self) -> None:
        self.closed = True

    def poll(self) -> bool:
        return False

    def send(self, message: object) -> None:
        self.sent.append(message)


class BrokenPollConnection(FakeConnection):
    def poll(self) -> bool:
        raise BrokenPipeError


class FakeSendConnection(FakeConnection):
    def __init__(self) -> None:
        super().__init__()
        self.sent_event = threading.Event()

    def send(self, message: object) -> None:
        super().send(message)
        self.sent_event.set()


class FakeEvent:
    _is_set: bool = False

    def is_set(self) -> bool:
        return self._is_set

    def set(self) -> None:
        self._is_set = True


class BlockingSendConnection(FakeConnection):
    def __init__(self) -> None:
        super().__init__()
        self.started = threading.Event()
        self.release = threading.Event()

    def send(self, message: object) -> None:
        self.started.set()
        self.release.wait()
        super().send(message)


class FakeProcess:
    instances: list['FakeProcess'] = []

    def __init__(
        self,
        target: Any,
        kwargs: dict[str, Any],
        name: str | None = None,
    ) -> None:
        self.alive = False
        self.pid: int | None = None
        self.kwargs = kwargs
        self.name = name
        self.terminated = False
        self.exitcode = 0
        self.instances.append(self)

    def is_alive(self) -> bool:
        return self.alive

    def join(self, timeout: float | None = None) -> None:
        if self.kwargs['stop_event'].is_set():
            self.alive = False

    def start(self) -> None:
        self.alive = True
        self.pid = 1

    def terminate(self) -> None:
        self.alive = False
        self.terminated = True
        self.exitcode = -15


class StubbornProcess(FakeProcess):
    killed = False

    def join(self, timeout: float | None = None) -> None:
        pass

    def terminate(self) -> None:
        self.terminated = True

    def kill(self) -> None:
        self.killed = True
        self.alive = False
        self.exitcode = -9


@pytest.mark.parametrize('failure', [OSError, MemoryError])
def test_forwarding_resource_failure_does_not_prevent_capture_start(
    monkeypatch: pytest.MonkeyPatch,
    failure: type[Exception],
) -> None:
    def pipe(*, duplex: bool = True) -> tuple[FakeConnection, FakeConnection]:
        return FakeConnection(), FakeConnection()

    def unavailable(*args: object) -> None:
        raise failure('resource exhausted')

    monkeypatch.setattr(source_process.mp, 'Event', FakeEvent)
    monkeypatch.setattr(source_process.mp, 'Pipe', pipe)
    monkeypatch.setattr(source_process.mp, 'Process', FakeProcess)
    monkeypatch.setattr(source_process, 'AudioSource', unavailable)
    source = InputDevice(
        {'name': 'Mic', 'max_input_channels': 1, 'default_samplerate': 48_000}
    )
    owner = SourceProcess(
        Cfg(forward_audio=True), [Track(source, '1')], Path('session')
    )
    owner.start()
    try:
        assert owner.running and owner.is_alive
        assert owner.audio is None
        assert 'Audio forwarding unavailable' in owner.audio_error
    finally:
        owner.stop()
        owner.join()


def test_source_process_can_be_replaced(monkeypatch: pytest.MonkeyPatch) -> None:
    connections: list[FakeConnection] = []

    def pipe(*, duplex: bool = True) -> tuple[FakeConnection, FakeConnection]:
        parent = FakeConnection()
        connections.append(parent)
        return parent, FakeConnection()

    monkeypatch.setattr(source_process.mp, 'Event', FakeEvent)
    monkeypatch.setattr(source_process.mp, 'Pipe', pipe)
    monkeypatch.setattr(source_process.mp, 'Process', FakeProcess)

    source = InputDevice(
        {
            'default_samplerate': 48_000,
            'max_input_channels': 1,
            'name': 'Mic',
        }
    )
    owner = SourceProcess(Cfg(), [Track(source, '1')], Path('session'))

    owner.start()
    first = owner.process
    owner.stop()
    owner.join()
    owner.start()

    assert owner.process is not first
    assert first.kwargs['stop_event'].is_set()
    assert connections[0].closed
    assert owner.is_alive


def test_join_kills_source_that_ignores_termination(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(source_process.mp, 'Event', FakeEvent)
    monkeypatch.setattr(
        source_process.mp,
        'Pipe',
        lambda duplex=False: (FakeConnection(), FakeConnection()),
    )
    monkeypatch.setattr(source_process.mp, 'Process', StubbornProcess)
    source = InputDevice(
        {'default_samplerate': 48_000, 'max_input_channels': 1, 'name': 'Mic'}
    )
    owner = SourceProcess(Cfg(), [Track(source, '1')], Path('session'))
    owner.start()

    owner.join(timeout=0.01)

    assert owner.process.terminated
    assert owner.process.killed
    assert owner.stopped
    assert any(isinstance(u, SourceFailure) for u in owner.take_updates())


def test_source_process_starts_recorder_with_gui_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def pipe(*, duplex: bool = True) -> tuple[FakeConnection, FakeConnection]:
        return FakeConnection(), FakeConnection()

    monkeypatch.setattr(source_process.mp, 'Event', FakeEvent)
    monkeypatch.setattr(source_process.mp, 'Pipe', pipe)
    monkeypatch.setattr(source_process.mp, 'Process', FakeProcess)

    source = InputDevice(
        {
            'default_samplerate': 48_000,
            'max_input_channels': 1,
            'name': 'Mic',
        }
    )
    owner = SourceProcess(Cfg(gui=True), [Track(source, '1')], Path('session'))

    owner.start()

    recorder_cfg = owner.process.kwargs['cfg']
    assert recorder_cfg.console.gui is False
    assert owner.cfg.console.gui is True


def test_source_process_names_recorder_child(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def pipe(*, duplex: bool = True) -> tuple[FakeConnection, FakeConnection]:
        return FakeConnection(), FakeConnection()

    monkeypatch.setattr(source_process.mp, 'Event', FakeEvent)
    monkeypatch.setattr(source_process.mp, 'Pipe', pipe)
    monkeypatch.setattr(source_process.mp, 'Process', FakeProcess)

    source = InputDevice(
        {
            'default_samplerate': 48_000,
            'max_input_channels': 1,
            'name': 'Mic 1',
        }
    )
    owner = SourceProcess(Cfg(), [Track(source, '1')], Path('session'))

    owner.start()

    assert owner.process.name == 'recs-src-Mic-1'
    assert owner.process.kwargs['process_name'] == 'recs-src-Mic-1'


def test_source_process_applies_device_profile(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    def pipe(*, duplex: bool = True) -> tuple[FakeConnection, FakeConnection]:
        return FakeConnection(), FakeConnection()

    profiles = tmp_path / 'profiles.json'
    profiles.write_text('{"Mic": {"noise_floor": 42}}')
    monkeypatch.setattr(source_process.mp, 'Event', FakeEvent)
    monkeypatch.setattr(source_process.mp, 'Pipe', pipe)
    monkeypatch.setattr(source_process.mp, 'Process', FakeProcess)

    source = InputDevice(
        {
            'default_samplerate': 48_000,
            'max_input_channels': 1,
            'name': 'Mic',
        }
    )
    owner = SourceProcess(Cfg(profiles=profiles), [Track(source, '1')], Path('session'))

    owner.start()

    recorder_cfg = owner.process.kwargs['cfg']
    assert recorder_cfg.recording.noise_floor == 42


def test_source_process_updates_track_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parent = FakeSendConnection()

    def pipe(*, duplex: bool = True) -> tuple[FakeConnection, FakeSendConnection]:
        return FakeConnection(), parent

    monkeypatch.setattr(source_process.mp, 'Event', FakeEvent)
    monkeypatch.setattr(source_process.mp, 'Pipe', pipe)
    monkeypatch.setattr(source_process.mp, 'Process', FakeProcess)

    source = InputDevice(
        {
            'default_samplerate': 48_000,
            'max_input_channels': 1,
            'name': 'Mic',
        }
    )
    track_names = {'Mic': {'Lead Vocal': 1}}
    owner = SourceProcess(
        Cfg(), [Track(source, '1')], Path('session'), track_names=track_names
    )

    owner.start()
    owner.set_track_names({'Mic': {'Guitar': 1}})

    assert owner.process.kwargs['track_names'] == track_names
    assert parent.sent_event.wait(0.1)
    assert parent.sent == [SourceControl(track_names={'Mic': {'Guitar': 1}})]


def test_source_process_updates_session_directory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parent = FakeSendConnection()

    def pipe(*, duplex: bool = True) -> tuple[FakeConnection, FakeSendConnection]:
        return FakeConnection(), parent

    monkeypatch.setattr(source_process.mp, 'Event', FakeEvent)
    monkeypatch.setattr(source_process.mp, 'Pipe', pipe)
    monkeypatch.setattr(source_process.mp, 'Process', FakeProcess)

    source = InputDevice(
        {
            'default_samplerate': 48_000,
            'max_input_channels': 1,
            'name': 'Mic',
        }
    )
    owner = SourceProcess(Cfg(), [Track(source, '1')], Path('session'))

    owner.start()
    owner.set_session_directory(Path('session-2'))

    assert parent.sent_event.wait(0.1)
    assert parent.sent == [SourceControl(session_directory=Path('session-2'))]


def test_source_process_requests_calibration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parent = FakeSendConnection()
    calls = 0

    def pipe(*, duplex: bool = True) -> tuple[FakeConnection, FakeSendConnection]:
        nonlocal calls
        calls += 1
        return (FakeConnection(), parent) if calls == 2 else (FakeConnection(), parent)

    monkeypatch.setattr(source_process.mp, 'Event', FakeEvent)
    monkeypatch.setattr(source_process.mp, 'Pipe', pipe)
    monkeypatch.setattr(source_process.mp, 'Process', FakeProcess)
    source = InputDevice(
        {
            'default_samplerate': 48_000,
            'max_input_channels': 1,
            'name': 'Mic',
        }
    )
    owner = SourceProcess(Cfg(), [Track(source, '1')], Path('session'))

    owner.start()
    owner.calibrate(['1'])

    assert parent.sent_event.wait(0.1)
    assert parent.sent == [SourceControl(calibration_tracks=['1'])]


def test_source_process_enables_live_waveforms(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parent = FakeSendConnection()

    def pipe(*, duplex: bool = True) -> tuple[FakeConnection, FakeSendConnection]:
        return FakeConnection(), parent

    monkeypatch.setattr(source_process.mp, 'Event', FakeEvent)
    monkeypatch.setattr(source_process.mp, 'Pipe', pipe)
    monkeypatch.setattr(source_process.mp, 'Process', FakeProcess)
    source = InputDevice(
        {
            'default_samplerate': 48_000,
            'max_input_channels': 1,
            'name': 'Mic',
        }
    )
    owner = SourceProcess(Cfg(), [Track(source, '1')], Path('session'))

    owner.start()
    owner.set_waveforms_enabled(True)

    assert parent.sent_event.wait(0.1)
    assert parent.sent == [SourceControl(waveforms_enabled=True)]


def test_source_process_suspends_writing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parent = FakeSendConnection()

    def pipe(*, duplex: bool = True) -> tuple[FakeConnection, FakeSendConnection]:
        return FakeConnection(), parent

    monkeypatch.setattr(source_process.mp, 'Event', FakeEvent)
    monkeypatch.setattr(source_process.mp, 'Pipe', pipe)
    monkeypatch.setattr(source_process.mp, 'Process', FakeProcess)
    source = InputDevice(
        {
            'default_samplerate': 48_000,
            'max_input_channels': 1,
            'name': 'Mic',
        }
    )
    owner = SourceProcess(Cfg(), [Track(source, '1')], Path('session'))

    owner.start()
    owner.set_writing_enabled(False)

    assert parent.sent_event.wait(0.1)
    assert parent.sent == [SourceControl(writing_enabled=False)]


def test_source_process_changes_waveform_generation_after_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def pipe(*, duplex: bool = True) -> tuple[FakeConnection, FakeConnection]:
        return FakeConnection(), FakeConnection()

    monkeypatch.setattr(source_process.mp, 'Event', FakeEvent)
    monkeypatch.setattr(source_process.mp, 'Pipe', pipe)
    monkeypatch.setattr(source_process.mp, 'Process', FakeProcess)
    source = InputDevice(
        {
            'default_samplerate': 48_000,
            'max_input_channels': 1,
            'name': 'Mic',
        }
    )
    owner = SourceProcess(Cfg(), [Track(source, '1')], Path('session'))
    owner.set_waveforms_enabled(True)

    owner.start()
    first_generation = owner.process.kwargs['waveform_generation']
    owner.stop()
    owner.join()
    owner.start()

    assert first_generation == 1
    assert owner.process.kwargs['waveform_generation'] == 2


def test_source_process_updates_tracks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parent = FakeSendConnection()

    def pipe(*, duplex: bool = True) -> tuple[FakeConnection, FakeSendConnection]:
        return FakeConnection(), parent

    monkeypatch.setattr(source_process.mp, 'Event', FakeEvent)
    monkeypatch.setattr(source_process.mp, 'Pipe', pipe)
    monkeypatch.setattr(source_process.mp, 'Process', FakeProcess)
    source = InputDevice(
        {
            'default_samplerate': 48_000,
            'max_input_channels': 2,
            'name': 'Mic',
        }
    )
    owner = SourceProcess(Cfg(), [Track(source, '1-2')], Path('session'))
    tracks = [Track(source, '1'), Track(source, '2')]

    owner.start()
    owner.set_tracks(tracks, {'Mic': {'VL': 1}})

    assert parent.sent_event.wait(0.1)
    assert parent.sent == [SourceControl(track_names={'Mic': {'VL': 1}}, tracks=tracks)]


def test_source_controls_do_not_block_recorder_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parent = BlockingSendConnection()
    calls = 0

    def pipe(*, duplex: bool = True) -> tuple[FakeConnection, FakeConnection]:
        nonlocal calls
        calls += 1
        if calls == 2:
            return FakeConnection(), parent
        return FakeConnection(), FakeConnection()

    monkeypatch.setattr(source_process.mp, 'Event', FakeEvent)
    monkeypatch.setattr(source_process.mp, 'Pipe', pipe)
    monkeypatch.setattr(source_process.mp, 'Process', FakeProcess)
    source = InputDevice(
        {
            'default_samplerate': 48_000,
            'max_input_channels': 1,
            'name': 'Mic',
        }
    )
    owner = SourceProcess(Cfg(), [Track(source, '1')], Path('session'))
    owner.start()

    start = time.monotonic()
    owner.set_track_names({'Mic': {'Guitar': 1}})

    assert time.monotonic() - start < 0.1
    assert parent.started.wait(0.1)
    parent.release.set()
    owner.stop()
    owner.join()


def test_failed_control_sender_rejects_later_commands() -> None:
    reader, writer = mp.Pipe(duplex=False)
    reader.close()
    sender = source_transport.SourceControlSender(writer)
    try:
        sender.start()
        sender.publish(SourceControl(calibration_tracks=['1']))
        assert sender.stopped.wait(1)
        with pytest.raises(RecsError, match='connection failed'):
            sender.publish(SourceControl(writing_enabled=False))
    finally:
        writer.close()


def test_source_control_commands_preserve_order_while_send_blocks() -> None:
    connection = BlockingSendConnection()
    transport = source_transport.SourceControlSender(connection)
    transport.start()
    transport.publish(SourceControl(waveforms_enabled=True))
    assert connection.started.wait(0.1)
    transport.publish(SourceControl(calibration_tracks=['1']))
    transport.publish(SourceControl(calibration_tracks=['2']))
    transport.publish(SourceControl(cfg=Cfg(), cfg_revision=1))
    transport.publish(SourceControl(cfg=Cfg(record_everything=True), cfg_revision=2))
    connection.release.set()

    deadline = time.monotonic() + 1
    while len(connection.sent) < 5 and time.monotonic() < deadline:
        time.sleep(0.01)
    transport.stop()
    transport.thread.join(1)

    assert connection.sent == [
        SourceControl(waveforms_enabled=True),
        SourceControl(calibration_tracks=['1']),
        SourceControl(calibration_tracks=['2']),
        SourceControl(cfg=Cfg(), cfg_revision=1),
        SourceControl(cfg=Cfg(record_everything=True), cfg_revision=2),
    ]


def test_recovery_failover_survives_coalesced_source_controls() -> None:
    transport = source_transport.SourceControlSender(FakeSendConnection())
    transport.publish(SourceControl(writing_enabled=True, recovery_failover=True))
    transport.publish(SourceControl(session_directory=Path('replacement')))

    assert transport.control == SourceControl(
        writing_enabled=True,
        recovery_failover=True,
        session_directory=Path('replacement'),
    )


def test_source_control_commands_fail_explicitly_when_backlogged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(source_transport, 'MAX_PENDING_CONTROLS', 2)
    connection = BlockingSendConnection()
    transport = source_transport.SourceControlSender(connection)
    transport.start()
    transport.publish(SourceControl(waveforms_enabled=True))
    assert connection.started.wait(0.1)
    transport.publish(SourceControl(calibration_tracks=['1']))
    transport.publish(SourceControl(calibration_tracks=['2']))

    with pytest.raises(RecsError, match='Source control transport is full'):
        transport.publish(SourceControl(calibration_tracks=['3']))
    connection.release.set()
    transport.stop()
    transport.thread.join(1)


def test_source_process_uses_per_device_noise_floor(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    def pipe(*, duplex: bool = True) -> tuple[FakeConnection, FakeConnection]:
        return FakeConnection(), FakeConnection()

    profiles = tmp_path / 'profiles.json'
    profiles.write_text(
        '{"Mic": {"noise_floor": 42}, "Ext": {"recording": {"noise_floor": 68}}}'
    )
    monkeypatch.setattr(source_process.mp, 'Event', FakeEvent)
    monkeypatch.setattr(source_process.mp, 'Pipe', pipe)
    monkeypatch.setattr(source_process.mp, 'Process', FakeProcess)

    mic = InputDevice(
        {
            'default_samplerate': 48_000,
            'max_input_channels': 1,
            'name': 'Mic',
        }
    )
    ext = InputDevice(
        {
            'default_samplerate': 48_000,
            'max_input_channels': 1,
            'name': 'Ext',
        }
    )

    SourceProcess(
        Cfg(noise_floor=80, profiles=profiles), [Track(mic, '1')], Path('session')
    ).start()
    SourceProcess(
        Cfg(noise_floor=80, profiles=profiles), [Track(ext, '1')], Path('session')
    ).start()

    first, second = FakeProcess.instances[-2:]
    assert first.kwargs['cfg'].recording.noise_floor == 42
    assert second.kwargs['cfg'].recording.noise_floor == 68


def test_source_process_ignores_broken_connection_poll(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def pipe(*, duplex: bool = True) -> tuple[FakeConnection, FakeConnection]:
        return BrokenPollConnection(), FakeConnection()

    monkeypatch.setattr(source_process.mp, 'Event', FakeEvent)
    monkeypatch.setattr(source_process.mp, 'Pipe', pipe)
    monkeypatch.setattr(source_process.mp, 'Process', FakeProcess)

    source = InputDevice(
        {
            'default_samplerate': 48_000,
            'max_input_channels': 1,
            'name': 'Mic',
        }
    )
    owner = SourceProcess(Cfg(), [Track(source, '1')], Path('session'))

    owner.start()
    owner.stop()
    owner.join()

    assert owner.stopped


def test_source_process_join_drains_real_child_final_updates(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(source_process, 'mp', mp.get_context('spawn'))
    input_path = tmp_path / 'input.wav'
    output_path = tmp_path / 'output'
    audio = np.resize(np.array([-0.5, 0.5], dtype=np.float32), (48_000, 1))
    soundfile.write(input_path, audio, 48_000)
    source = FileSource(input_path)
    owner = SourceProcess(
        Cfg(
            output_directory=str(output_path),
            noise_floor=20,
            quiet_after_end=0,
            quiet_before_start=0,
            shortest_file_time=0,
            silent=True,
            stop_after_quiet=0,
        ),
        [Track(source, '1')],
        output_path,
    )

    owner.start()
    deadline = time.monotonic() + 15
    while owner.is_alive and time.monotonic() < deadline:
        time.sleep(0.01)
    owner.join()
    messages = owner.take_updates()
    assert not [m for m in messages if isinstance(m, SourceFailure)], messages
    updates = [u for u in messages if isinstance(u, SourceUpdate)]

    assert updates
    assert any(update.file_records for update in updates), updates
    assert any(update.file_end_frames for update in updates)
    assert any(path.exists() for update in updates for path in update.files)
    positions = [u.marker_position for u in updates if u.marker_position is not None]
    timelines = [t for u in updates for t in u.timelines or []]
    assert positions
    assert positions[-1].frame == 48_000
    assert positions[-1].clock_id == timelines[-1].clock_id


def test_source_process_reports_recorder_start_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(**kwargs: object) -> None:
        raise ValueError('no input device')

    monkeypatch.setattr(source_process.source_recorder, 'SourceRecorder', fail)
    source = InputDevice(
        {
            'default_samplerate': 48_000,
            'max_input_channels': 1,
            'name': 'Mic',
        }
    )
    connection = FakeSendConnection()

    source_process._run_source_recorder(
        cfg=Cfg(),
        control_connection=FakeConnection(),
        session_directory=Path('session'),
        stop_event=FakeEvent(),
        tracks=[Track(source, '1')],
        update_connection=connection,
    )

    assert connection.sent == [
        SourceFailure(
            message='ValueError: no input device',
            source_name='Mic',
            exception_type='ValueError',
            stop_kind='crash',
        )
    ]


def test_source_process_explains_unavailable_audio_device(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(**kwargs: object) -> None:
        raise sounddevice.PortAudioError(
            'Error opening InputStream: Unanticipated host error',
            -9999,
            (0, -16, 'Device or resource busy'),
        )

    monkeypatch.setattr(source_process.source_recorder, 'SourceRecorder', fail)
    monkeypatch.setattr(sounddevice, 'query_hostapis', lambda index: {'name': 'ALSA'})
    source = InputDevice(
        {
            'default_samplerate': 48_000,
            'max_input_channels': 1,
            'name': 'Mic',
        }
    )
    connection = FakeSendConnection()

    source_process._run_source_recorder(
        cfg=Cfg(),
        control_connection=FakeConnection(),
        session_directory=Path('session'),
        stop_event=FakeEvent(),
        tracks=[Track(source, '1')],
        update_connection=connection,
    )

    assert connection.sent == [
        SourceFailure(
            message=(
                'PortAudioError: Error opening InputStream: Unanticipated host '
                "error [PaErrorCode -9999]: 'Device or resource busy' "
                '[ALSA error -16]. The audio device may already be in use by '
                'another Recs instance or application'
            ),
            source_name='Mic',
            exception_type='PortAudioError',
            stop_kind='crash',
            portaudio_code=-9999,
            host_api='ALSA',
            host_error_code=-16,
            host_error_message='Device or resource busy',
            device_unavailable=True,
        )
    ]


def test_source_process_reports_forced_termination(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def pipe(*, duplex: bool = True) -> tuple[FakeConnection, FakeConnection]:
        return FakeConnection(), FakeConnection()

    monkeypatch.setattr(source_process.mp, 'Event', FakeEvent)
    monkeypatch.setattr(source_process.mp, 'Pipe', pipe)
    monkeypatch.setattr(source_process.mp, 'Process', FakeProcess)
    source = InputDevice(
        {
            'default_samplerate': 48_000,
            'max_input_channels': 1,
            'name': 'Mic',
        }
    )
    owner = SourceProcess(Cfg(), [Track(source, '1')], Path('session'))

    owner.start()
    owner.join()
    failures = [
        update for update in owner.take_updates() if isinstance(update, SourceFailure)
    ]

    assert failures == [
        SourceFailure(
            message='Mic source process forced_termination',
            source_name='Mic',
            exitcode=-15,
            stop_kind='forced_termination',
        )
    ]


@pytest.mark.parametrize('progress', [False, True])
def test_shutdown_waits_for_progress_but_bounds_a_stalled_child(
    monkeypatch: pytest.MonkeyPatch, progress: bool
) -> None:
    clock = [0.0]
    monkeypatch.setattr(source_process, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(source_process.mp, 'Event', FakeEvent)
    monkeypatch.setattr(
        source_process.mp,
        'Pipe',
        lambda duplex=False: (FakeConnection(), FakeConnection()),
    )
    monkeypatch.setattr(source_process.mp, 'Process', FakeProcess)
    source = InputDevice(
        {'name': 'Mic', 'max_input_channels': 1, 'default_samplerate': 48_000}
    )
    owner = SourceProcess(
        Cfg(shutdown_stall_seconds=1), [Track(source, '1')], Path('session')
    )
    owner.start()
    owner.stop()
    calls = [0]

    def drain(timeout: float | None = None) -> None:
        clock[0] += timeout or 0
        calls[0] += 1
        if progress:
            owner.drain_progress_at = clock[0]
            if calls[0] >= 60:
                owner.process.alive = False

    monkeypatch.setattr(owner.process, 'join', drain)
    owner.join()
    assert owner.process.terminated == (not progress)
    assert clock[0] >= (2.9 if progress else 1)
    assert calls[0] < 100
