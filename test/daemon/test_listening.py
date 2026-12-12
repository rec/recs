import json
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from reccy.protocol import rpc

from recs.daemon import instances, listening
from recs.runtime.recording_control import RecordingControl
from recs.runtime.recording_control_protocol import (
    RecordingControlProtocol,
    RecordingControlTarget,
)


def test_bridge_stops_on_redirected_eof(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(instances, 'instances_directory', lambda: tmp_path)
    stdin = tmp_path / 'stdin'
    stdin.write_bytes(b'')
    with stdin.open() as stream:
        monkeypatch.setattr(listening.sys, 'stdin', stream)
        assert listening.watch_listening() == 0
    assert json.loads(capsys.readouterr().out) == {'listening': False}


def test_listening_means_live_hardware_even_without_files() -> None:
    control = object.__new__(RecordingControl)
    control.runtime_state = SimpleNamespace(recording_paused=False)
    source = SimpleNamespace(is_alive=True, running=True)
    control.devices = SimpleNamespace(hardware={'mic': source})
    assert control.listening
    source.running = False
    assert not control.listening
    source.running = True
    control.runtime_state.recording_paused = True
    assert not control.listening


def test_listening_event_only_reports_changes() -> None:
    control = SimpleNamespace(listening=False)
    protocol = RecordingControlProtocol(cast(RecordingControlTarget, control))
    events: list[bool] = []
    external = SimpleNamespace(
        publish_event=lambda name, **data: events.append(data['listening'])
    )
    protocol.publish_listening(external)
    protocol.publish_listening(external)
    control.listening = True
    protocol.publish_listening(external)
    control.listening = False
    protocol.publish_listening(external)
    assert events == [False, True, False]


def test_combined_state_tracks_instances_and_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(instances, 'instances_directory', lambda: tmp_path)
    monkeypatch.setattr(instances, 'process_exists', lambda pid: True)
    clients: list[object] = []
    active = False
    during_snapshot = False

    class Events:
        def __init__(self, endpoint: str, receive: object, **kwargs: object) -> None:
            self.receive = receive
            self.closed = False
            clients.append(self)

        def start(self) -> None:
            pass

        def wait_closed(self, timeout: float) -> bool:
            return self.closed

        def close(self) -> None:
            self.closed = True

    class Client:
        def __init__(self, endpoint: str, **kwargs: object) -> None:
            self.endpoint = endpoint

        def call(self, command: str) -> dict[str, object]:
            if during_snapshot:
                watcher.receive(
                    rpc.Event(name='listening_state', data={'listening': True})
                )
            return {
                'instance': descriptor.identity.model_dump(),
                'recording': {'listening': active},
            }

    monkeypatch.setattr(listening.rpc, 'EventClient', Events)
    monkeypatch.setattr(listening.rpc, 'Client', Client)
    descriptor = instances.InstanceDescriptor(
        identity=instances.InstanceIdentity(
            pid=123, started_at=1, start_token='one', role='local'
        ),
        control_endpoint='control',
        event_endpoint='events',
        protocol_version=1,
    )
    watcher = listening.InstanceWatcher()
    watcher.refresh()
    assert json.loads(capsys.readouterr().out)['listening'] is False
    path = tmp_path / 'one.json'
    path.write_text(descriptor.model_dump_json())
    watcher.refresh()
    assert json.loads(capsys.readouterr().out)['listening'] is False
    active = True
    watcher.receive(rpc.Event(name='listening_state'))
    watcher.refresh()
    assert json.loads(capsys.readouterr().out.splitlines()[-1])['listening'] is True
    active = False
    during_snapshot = True
    watcher.receive(rpc.Event(name='listening_state'))
    watcher.refresh()
    assert all(
        json.loads(v)['listening'] is None for v in capsys.readouterr().out.splitlines()
    )
    during_snapshot = False
    clients[0].closed = True
    watcher.refresh()
    assert json.loads(capsys.readouterr().out)['listening'] is None
    path.unlink()
    watcher.refresh()
    assert json.loads(capsys.readouterr().out)['listening'] is False
    watcher.close()


def test_recording_track_stream_sums_instances_and_reports_absence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(instances, 'instances_directory', lambda: tmp_path)
    monkeypatch.setattr(instances, 'process_exists', lambda pid: True)
    callbacks: dict[str, Callable[[rpc.Event], None]] = {}
    snapshots: dict[str, dict[str, object]] = {}
    closed: set[str] = set()

    def connect(
        endpoint: str, receive: Callable[[rpc.Event], None], **options: object
    ) -> SimpleNamespace:
        assert options['events'] == ['recording_tracks_count', 'shutdown', 'stopped']
        callbacks[endpoint] = receive
        return SimpleNamespace(
            start=lambda: None,
            wait_closed=lambda timeout: endpoint in closed,
            close=lambda: None,
        )

    monkeypatch.setattr(listening.rpc, 'EventClient', connect)
    monkeypatch.setattr(
        listening.rpc,
        'Client',
        lambda endpoint, **options: SimpleNamespace(
            call=lambda command: snapshots[endpoint]
        ),
    )
    watcher = listening.InstanceWatcher(recording_tracks=True)

    def reported_counts() -> list[int | None]:
        return [
            json.loads(line)['recording_tracks_count']
            for line in capsys.readouterr().out.splitlines()
        ]

    watcher.refresh()
    assert reported_counts() == [0]
    for pid, count in [(123, 2), (124, 2)]:
        descriptor = instances.InstanceDescriptor(
            identity=instances.InstanceIdentity(
                pid=pid, started_at=1, start_token=str(pid), role='local'
            ),
            control_endpoint=str(pid),
            event_endpoint=str(pid),
            protocol_version=1,
        )
        (tmp_path / f'{pid}.json').write_text(descriptor.model_dump_json())
        snapshots[str(pid)] = {
            'instance': descriptor.identity.model_dump(),
            'recording_tracks_count': count,
        }
    watcher.refresh()
    assert reported_counts() == [None, 4]
    callbacks['123'](rpc.Event(name='recording_tracks_count', data={'count': 3}))
    callbacks['123'](rpc.Event(name='recording_tracks_count', data={'count': 2}))
    assert reported_counts() == [5]
    watcher.refresh()
    assert reported_counts() == [4]
    closed.add('123')
    watcher.refresh()
    assert reported_counts() == [None]
    for path in tmp_path.glob('*.json'):
        path.unlink()
    watcher.refresh()
    assert reported_counts() == [0]
    watcher.close()
