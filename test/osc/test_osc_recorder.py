import base64
import json
import socket
import threading
import time
from pathlib import Path

import pytest

from recs.cfg.cfg import Cfg
from recs.osc import codec, recorder
from recs.osc.recorder import OscRecorder
from recs.recording.session_record import Record


class FakeSocket:
    def __init__(self) -> None:
        self.sent: list[tuple[bytes, tuple[str, int]]] = []
        self.received: list[tuple[bytes, tuple[str, int]]] = []
        self.bound: tuple[str, int] | None = None

    def bind(self, address: tuple[str, int]) -> None:
        self.bound = address

    def close(self) -> None:
        pass

    def getsockname(self) -> tuple[str, int]:
        return ('0.0.0.0', self.bound[1] if self.bound else 0)

    def recvfrom(self, size: int) -> tuple[bytes, tuple[str, int]]:
        if not self.received:
            raise BlockingIOError
        return self.received.pop(0)

    def sendto(self, data: bytes, target: tuple[str, int]) -> None:
        self.sent.append((data, target))

    def setblocking(self, value: bool) -> None:
        pass


def test_invalid_packets_retain_bytes_and_do_not_interrupt_capture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    good = codec.encode_message('/ok', [1])
    deep = good
    for _ in range(600):
        deep = b'#bundle\0' + bytes(8) + len(deep).to_bytes(4) + deep
    packets = [deep, b'#bundle\0', b'/b\0\0,b\0\0' + (1).to_bytes(4) + b'x', good]
    sock = FakeSocket()
    sock.received = [(p, ('127.0.0.1', 1234)) for p in packets]
    monkeypatch.setattr(recorder.socket, 'socket', lambda *args: sock)
    node = recorder.OscNodeRecorder(
        recorder.config.Node(name='telemetry'),
        tmp_path,
        pytest.fail,
        lambda entry: None,
        None,
    )
    node.start()
    node.poll()
    node.stop()
    events = [
        json.loads(s) for s in (tmp_path / 'telemetry.jsonl').read_text().splitlines()
    ]
    assert [base64.b64decode(e['data_b64']) for e in events] == packets
    assert node.decode_error_count == 3
    assert events[-1]['decoded'][0]['path'] == '/ok'


def test_failed_bind_closes_socket_and_disables_polling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class OccupiedSocket(FakeSocket):
        closed = False

        def bind(self, address: tuple[str, int]) -> None:
            raise OSError('address already in use')

        def close(self) -> None:
            self.closed = True

        def recvfrom(self, size: int) -> tuple[bytes, tuple[str, int]]:
            pytest.fail('Polling must skip a socket after a failed bind')

    sock = OccupiedSocket()
    monkeypatch.setattr(recorder.socket, 'socket', lambda *args: sock)
    warnings: list[str] = []
    node = recorder.OscNodeRecorder(
        recorder.config.Node(name='telemetry'),
        tmp_path,
        warnings.append,
        lambda entry: None,
        None,
    )
    try:
        node.start()
        node.poll()
        assert sock.closed
        assert warnings == ['OSC node telemetry start failed: address already in use']
    finally:
        node.stop()


def test_osc_recorder_does_not_open_outputs_in_preview_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / 'osc.toml'
    config.write_text(
        """[[nodes]]
name = "telemetry"
bind_port = 7000
"""
    )
    sockets: list[FakeSocket] = []
    monkeypatch.setattr(
        recorder.socket, 'socket', lambda *args: sockets.append(FakeSocket())
    )
    output_directory = tmp_path / 'session/osc'
    osc_recorder = OscRecorder(
        Cfg(output_directory=str(tmp_path), osc_nodes=config, silence_preview=True),
        output_directory,
        lambda warning: None,
        lambda record: None,
    )

    osc_recorder.start()
    osc_recorder.poll()

    assert sockets == []
    assert not output_directory.exists()


def test_subscription_records_inbound_packets_not_successful_renewals(
    tmp_path: Path, monkeypatch
) -> None:
    config = tmp_path / 'osc.toml'
    config.write_text(
        """[[nodes]]
name = "x18"
host = "10.43.0.18"
port = 10024

[[nodes.subscriptions]]
path = "/xremote"
resubscribe_period = 10
"""
    )
    fake_socket = FakeSocket()
    records: list[Record] = []
    warnings: list[str] = []
    monkeypatch.setattr(recorder.socket, 'socket', lambda *args: fake_socket)
    osc_recorder = OscRecorder(
        Cfg(output_directory=str(tmp_path), osc_nodes=config),
        tmp_path / 'session/osc',
        warnings.append,
        records.append,
    )

    osc_recorder.start()
    osc_recorder.poll()
    path = tmp_path / 'session/osc/x18.jsonl'

    assert fake_socket.sent == [
        (codec.encode_message('/xremote', []), ('10.43.0.18', 10024))
    ]
    assert path.read_text() == ''

    fake_socket.received.append(
        (codec.encode_message('/ch/01/mix/on', [True]), ('10.43.0.18', 10024))
    )
    fake_socket.received.append(
        (codec.encode_message('/ch/01/mix/on', [True]), ('10.43.0.18', 10024))
    )
    osc_recorder.poll()
    osc_recorder.stop()

    first, second = (json.loads(line) for line in path.read_text().splitlines())
    assert first['direction'] == 'in'
    assert first['decoded'] == [{'path': '/ch/01/mix/on', 'types': 'T', 'args': [True]}]
    assert second['kind'] == 'osc'
    assert second['endpoint'] == first['endpoint']
    assert second['ordinal'] == first['ordinal'] + 1
    assert warnings == []
    assert [record.type for record in records] == [
        'file_started',
        'osc_node_started',
        'file_finished',
    ]
    finished = records[-1]
    assert finished.quantity_count == 2
    assert first['direction'] == second['direction'] == 'in'
    assert finished.start_tick <= first['tick'] <= second['tick'] < finished.end_tick


def test_osc_poll_limits_work_under_continuous_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / 'osc.toml'
    config.write_text('[[nodes]]\nname = "telemetry"\nbind_port = 7000\n')
    fake_socket = FakeSocket()
    packet = (codec.encode_message('/level', [1]), ('10.43.0.18', 10024))
    fake_socket.received = [packet] * (recorder.MAX_PACKETS_PER_POLL + 1)
    monkeypatch.setattr(recorder.socket, 'socket', lambda *args: fake_socket)
    osc_recorder = OscRecorder(
        Cfg(output_directory=str(tmp_path), osc_nodes=config),
        tmp_path / 'session/osc',
        lambda warning: None,
        lambda record: None,
    )
    osc_recorder.start()

    osc_recorder.poll()

    node = osc_recorder.nodes['telemetry']
    assert node.inbound_count == recorder.MAX_PACKETS_PER_POLL
    assert len(fake_socket.received) == 1
    osc_recorder.poll()
    osc_recorder.stop()
    assert node.inbound_count == recorder.MAX_PACKETS_PER_POLL + 1


def test_hostname_resolution_does_not_block_recording(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / 'osc.toml'
    config.write_text(
        """[[nodes]]
name = "mixer"
host = "mixer.local"
port = 10024

[[nodes.commands]]
path = "/xremote"
on_start = true
"""
    )
    resolution_started = threading.Event()
    allow_resolution = threading.Event()

    def getaddrinfo(*args: object, **kwargs: object) -> list[tuple[object, ...]]:
        resolution_started.set()
        allow_resolution.wait()
        return [(socket.AF_INET, socket.SOCK_DGRAM, 0, '', ('10.43.0.18', 10024))]

    fake_socket = FakeSocket()
    monkeypatch.setattr(recorder.socket, 'socket', lambda *args: fake_socket)
    monkeypatch.setattr(recorder.socket, 'getaddrinfo', getaddrinfo)
    osc_recorder = OscRecorder(
        Cfg(output_directory=str(tmp_path), osc_nodes=config),
        tmp_path / 'session/osc',
        lambda warning: None,
        lambda record: None,
    )

    osc_recorder.start()

    assert resolution_started.wait(1)
    assert fake_socket.sent == []
    allow_resolution.set()
    for _ in range(100):
        osc_recorder.poll()
        if fake_socket.sent:
            break
        time.sleep(0.001)
    osc_recorder.stop()

    assert fake_socket.sent == [
        (codec.encode_message('/xremote', []), ('10.43.0.18', 10024))
    ]


def test_hostname_resolution_failure_becomes_osc_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / 'osc.toml'
    config.write_text(
        """[[nodes]]
name = "mixer"
host = "mixer.invalid"
port = 10024

[[nodes.polls]]
path = "/status"
period = 1
"""
    )

    def getaddrinfo(*args: object, **kwargs: object) -> list[tuple[object, ...]]:
        raise socket.gaierror('DNS unavailable')

    warnings: list[str] = []
    monkeypatch.setattr(recorder.socket, 'socket', lambda *args: FakeSocket())
    monkeypatch.setattr(recorder.socket, 'getaddrinfo', getaddrinfo)
    osc_recorder = OscRecorder(
        Cfg(output_directory=str(tmp_path), osc_nodes=config),
        tmp_path / 'session/osc',
        warnings.append,
        lambda record: None,
    )

    osc_recorder.start()
    for _ in range(100):
        osc_recorder.poll()
        if warnings:
            break
        time.sleep(0.001)
    osc_recorder.stop()

    assert warnings == ['OSC node mixer resolve failed: DNS unavailable']


def test_hostname_resolution_recovers_after_temporary_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / 'osc.toml'
    config.write_text(
        '[[nodes]]\nname = "mixer"\nhost = "mixer.invalid"\nport = 10024\n'
        '[[nodes.polls]]\npath = "/status"\nperiod = 1\n'
    )
    calls = 0

    def getaddrinfo(*args: object, **kwargs: object) -> list[tuple[object, ...]]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise socket.gaierror('DNS unavailable')
        return [(socket.AF_INET, socket.SOCK_DGRAM, 0, '', ('10.43.0.18', 10024))]

    fake_socket = FakeSocket()
    monkeypatch.setattr(recorder.socket, 'socket', lambda *args: fake_socket)
    monkeypatch.setattr(recorder.socket, 'getaddrinfo', getaddrinfo)
    osc_recorder = OscRecorder(
        Cfg(output_directory=str(tmp_path), osc_nodes=config),
        tmp_path / 'session/osc',
        lambda warning: None,
        lambda record: None,
    )
    osc_recorder.start()
    node = osc_recorder.nodes['mixer']
    for _ in range(100):
        osc_recorder.poll()
        if node.last_error is not None:
            break
        time.sleep(0.001)
    assert node.last_error == 'DNS unavailable'
    node.next_resolve = 0
    for _ in range(100):
        osc_recorder.poll()
        if fake_socket.sent:
            break
        time.sleep(0.001)
    osc_recorder.stop()

    assert calls == 2
    assert node.last_error is None
    assert fake_socket.sent


def test_native_packets_are_independently_readable(tmp_path: Path, monkeypatch) -> None:
    config = tmp_path / 'osc.toml'
    config.write_text(
        """[[nodes]]
name = "telemetry"
bind_port = 7000
"""
    )
    fake_socket = FakeSocket()
    monkeypatch.setattr(recorder.socket, 'socket', lambda *args: fake_socket)
    osc_recorder = OscRecorder(
        Cfg(output_directory=str(tmp_path), osc_nodes=config),
        tmp_path / 'session/osc',
        lambda warning: None,
        lambda record: None,
    )

    osc_recorder.start()
    fake_socket.received.extend(
        [
            (codec.encode_message('/level', [0.5]), ('10.43.0.31', 7000)),
            (codec.encode_message('/level', [0.5]), ('10.43.0.31', 7000)),
        ]
    )
    osc_recorder.poll()
    osc_recorder.stop()

    lines = [
        json.loads(line)
        for line in (tmp_path / 'session/osc/telemetry.jsonl').read_text().splitlines()
    ]
    assert all('endpoint' in line for line in lines)
    assert [e['ordinal'] for e in lines] == [0, 1]


def test_osc_recorder_writes_packets_received_during_card_replacement(
    tmp_path: Path, monkeypatch
) -> None:
    config = tmp_path / 'osc.toml'
    config.write_text(
        """[[nodes]]
name = "telemetry"
bind_port = 7000
"""
    )
    fake_socket = FakeSocket()
    monkeypatch.setattr(recorder.socket, 'socket', lambda *args: fake_socket)
    osc_recorder = OscRecorder(
        Cfg(output_directory=str(tmp_path), osc_nodes=config),
        tmp_path / 'old/osc',
        lambda warning: None,
        lambda record: None,
    )

    osc_recorder.start()
    osc_recorder.suspend_for_card_replace()
    fake_socket.received.append(
        (codec.encode_message('/level', [0.5]), ('10.43.0.31', 7000))
    )
    osc_recorder.poll()
    osc_recorder.open_session(tmp_path / 'new/osc')
    osc_recorder.stop()

    lines = [
        json.loads(line)
        for line in (tmp_path / 'new/osc/telemetry.jsonl').read_text().splitlines()
    ]
    assert lines[0]['decoded'] == [{'path': '/level', 'types': 'f', 'args': [0.5]}]


@pytest.mark.parametrize(
    ('limit', 'capacity'),
    [('MAX_CARD_REPLACE_EVENTS', 2), ('MAX_CARD_REPLACE_BYTES', 620)],
)
def test_card_replacement_reports_dropped_osc_events(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit: str, capacity: int
) -> None:
    monkeypatch.setattr(recorder, limit, capacity)
    config = tmp_path / 'osc.toml'
    config.write_text('[[nodes]]\nname = "telemetry"\nbind_port = 7000\n')
    fake_socket = FakeSocket()
    fake_socket.received = [
        (codec.encode_message('/level', [i]), ('10.43.0.31', 7000)) for i in range(3)
    ]
    warnings: list[str] = []
    monkeypatch.setattr(recorder.socket, 'socket', lambda *args: fake_socket)
    osc_recorder = OscRecorder(
        Cfg(output_directory=str(tmp_path), osc_nodes=config),
        tmp_path / 'old/osc',
        warnings.append,
        lambda record: None,
    )
    osc_recorder.start()
    osc_recorder.suspend_for_card_replace()
    osc_recorder.poll()
    osc_recorder.open_session(tmp_path / 'new/osc')
    osc_recorder.stop()

    assert warnings == [
        'OSC node telemetry: card-replacement buffer full; dropping events',
        'OSC node telemetry: dropped 1 events during card replacement',
    ]
    output = tmp_path / 'new/osc/telemetry.jsonl'
    assert [json.loads(s)['ordinal'] for s in output.read_text().splitlines()] == [1, 2]
