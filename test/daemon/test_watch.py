import json
from collections.abc import Callable

import pytest
from reccy.protocol import rpc

from recs.daemon import watch


def test_summary_refresh_preserves_live_rows() -> None:
    watcher = watch.StatusWatcher(json_output=True)
    watcher.set_snapshot({'session_directory': 'old'})
    watcher.receive(rpc.Event(name='rows', data={'rows': [{'device': 'Mic'}]}))
    watcher.refresh_summary({'session_directory': 'new', 'rows': []})
    assert watcher.status['session_directory'] == 'new'
    assert watcher.status['rows'] == [{'device': 'Mic'}]


def test_events_during_snapshot_follow_buffered_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    watcher = watch.StatusWatcher(json_output=True)
    watcher.receive(rpc.Event(name='first'))
    output: list[str] = []

    def emit(line: str, *, flush: bool) -> None:
        if not output:
            output.append('start')
            watcher.receive(rpc.Event(name='second'))
        output.append(json.loads(line).get('name', 'snapshot'))

    monkeypatch.setattr(watch, 'print', emit, raising=False)
    watcher.set_snapshot({})
    assert output == ['start', 'snapshot', 'first', 'second']


class FakeEventClient:
    def __init__(
        self,
        endpoint: object,
        receive: Callable[[rpc.Event], None],
        *,
        role: str,
        events: list[str] | None = None,
    ) -> None:
        self.endpoint = endpoint
        self.receive = receive
        self.role = role
        self.events = events
        self.closed = False
        self.terminal_reason: rpc.EventCloseReason | None = None

    def start(self) -> None:
        for event in (
            rpc.Event(
                name='rows',
                data={
                    'rows': [{'device': 'Mic', 'buffer': 0.25, 'dropped': 12}],
                    'errors': [{'message': 'awaiting card', 'value': True}],
                },
            ),
            rpc.Event(name='stopped'),
        ):
            if self.events is None or event.name in self.events:
                self.receive(event)

    def close(self) -> None:
        self.closed = True

    def wait_closed(self, timeout: float | None = None) -> bool:
        return self.closed


class FakeControlClient:
    def __init__(self, endpoint: object, *, role: str) -> None:
        self.endpoint = endpoint
        self.role = role

    def call(self, command: str) -> dict[str, object]:
        assert command == 'status_snapshot'
        return {
            'type': 'status_snapshot_result',
            'recording': {'paused': False},
            'session_directory': '/recordings/session',
            'disk': {
                'free_bytes': 1_000,
                'estimated_seconds_remaining': 30.0,
            },
            'rows': [],
            'errors': [],
        }


@pytest.mark.parametrize('events', [None, ['stopped']])
def test_json_watch_prints_snapshot_then_subscribed_events(
    capsys: pytest.CaptureFixture[str], events: list[str] | None
) -> None:
    result = watch.watch(
        watch.Watch(json_output=True, events=events),
        FakeEventClient,
        FakeControlClient,
    )

    assert result == 0
    lines = capsys.readouterr().out.splitlines()
    assert json.loads(lines[0])['type'] == 'status_snapshot_result'
    assert [json.loads(line)['name'] for line in lines[1:]] == (
        ['rows', 'stopped'] if events is None else events
    )


def test_watch_reports_event_stream_closure_without_stop(
    capsys: pytest.CaptureFixture[str],
) -> None:
    class DisconnectedEventClient(FakeEventClient):
        def start(self) -> None:
            self.terminal_reason = rpc.EventCloseReason.peer_eof

        def wait_closed(self, timeout: float | None = None) -> bool:
            return True

    result = watch.watch(
        watch.Watch(json_output=True),
        DisconnectedEventClient,
        FakeControlClient,
    )

    output = capsys.readouterr()
    assert result == 1
    assert json.loads(output.out.splitlines()[0])['type'] == 'status_snapshot_result'
    assert 'event stream closed' in output.err
    assert 'peer_eof' in output.err


def test_watch_reports_event_overflow_before_snapshot() -> None:
    watcher = watch.StatusWatcher(json_output=True)
    for _ in range(watch.MAX_PENDING_EVENTS + 1):
        watcher.receive(rpc.Event(name='rows'))

    assert watcher.pending is not None
    assert len(watcher.pending) == watch.MAX_PENDING_EVENTS
    with pytest.raises(ConnectionError, match='Too many events'):
        watcher.set_snapshot({})


@pytest.mark.parametrize('arguments', [['--help'], ['--instance', '123', '--help']])
def test_watch_help_does_not_discover_or_connect_to_instances(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    arguments: list[str],
) -> None:
    monkeypatch.setattr(
        watch.instances, 'resolve', lambda selector: pytest.fail('Instance discovery')
    )
    monkeypatch.setattr(
        watch, 'watch', lambda *args, **kwargs: pytest.fail('Connection')
    )

    with pytest.raises(SystemExit) as result:
        watch.main(arguments)

    assert result.value.code == 0
    assert 'usage: recs watch' in capsys.readouterr().out
