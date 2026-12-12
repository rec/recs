import multiprocessing
import os
import sys
from multiprocessing.connection import Connection
from pathlib import Path
from types import SimpleNamespace

import pytest
from reccy.errors import ReccyError
from reccy.services import models

from recs.daemon import instances


def test_windows_pid_probe_only_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    closed: list[int] = []
    api = SimpleNamespace(
        SYNCHRONIZE=1,
        WAIT_TIMEOUT=258,
        OpenProcess=lambda access, inherit, pid: pid,
        WaitForSingleObject=lambda handle, timeout: 258 if handle == 42 else 0,
        CloseHandle=closed.append,
    )
    monkeypatch.setitem(sys.modules, '_winapi', api)
    monkeypatch.setattr(sys, 'platform', 'win32')
    monkeypatch.setattr(os, 'kill', lambda *_: pytest.fail('sent signal'))
    assert instances.process_exists(42)
    assert not instances.process_exists(43)
    assert closed == [42, 43]


def test_local_endpoints_and_descriptor_include_process_identity(
    tmp_path: Path,
) -> None:
    identity = instances.InstanceIdentity(
        pid=43120,
        start_token='abc123',
        started_at=1_789_314_000_000_000_000,
        role='local',
        project_name='second-interface',
    )

    assert instances.local_control_endpoint(identity, tmp_path) == (
        tmp_path / '.local/state/recs/instances/43120-abc123/control.sock'
    )
    assert instances.local_event_endpoint(identity, tmp_path) == (
        tmp_path / '.local/state/recs/instances/43120-abc123/events.sock'
    )
    assert instances.descriptor_path(identity, tmp_path) == (
        tmp_path / '.local/state/recs/instances/43120-abc123.json'
    )


def test_windows_instance_endpoints_are_unique_named_pipes(tmp_path: Path) -> None:
    identity = instances.InstanceIdentity(
        pid=43120,
        start_token='abc123',
        started_at=1,
        role='local',
    )

    assert (
        instances.local_control_endpoint(identity, tmp_path, models.Platform.windows)
        == r'\\.\pipe\recs-43120-abc123-control'
    )
    assert (
        instances.local_event_endpoint(identity, tmp_path, models.Platform.windows)
        == r'\\.\pipe\recs-43120-abc123-events'
    )


def test_publish_and_remove_instance_descriptor(tmp_path: Path) -> None:
    descriptor = instances.InstanceDescriptor(
        identity=instances.InstanceIdentity(
            pid=43120,
            start_token='abc123',
            started_at=1,
            role='local',
        ),
        control_endpoint=str(Path.home() / 'recs-control.sock'),
        event_endpoint=str(Path.home() / 'recs-events.sock'),
        protocol_version=11,
        sources=['Mic'],
    )

    path = instances.publish(descriptor, tmp_path)

    assert (
        instances.InstanceDescriptor.model_validate_json(path.read_text()) == descriptor
    )

    instances.remove(descriptor.identity, tmp_path)

    assert not path.exists()


def test_discover_accepts_only_the_instance_described_by_its_endpoint(
    tmp_path: Path,
) -> None:
    live = instances.InstanceDescriptor(
        identity=instances.InstanceIdentity(
            pid=43120,
            start_token='live',
            started_at=2,
            role='local',
        ),
        control_endpoint=str(Path.home() / 'live.sock'),
        event_endpoint=str(Path.home() / 'live-events.sock'),
        protocol_version=11,
    )
    stale = live.model_copy(
        update={
            'identity': live.identity.model_copy(
                update={'start_token': 'stale', 'started_at': 1}
            ),
            'control_endpoint': str(Path.home() / 'stale.sock'),
        }
    )
    instances.publish(live, tmp_path)
    instances.publish(stale, tmp_path)

    class Client:
        def __init__(self, endpoint: str, *, role: str, timeout: float) -> None:
            self.endpoint = endpoint

        def call(self, command: str) -> dict[str, object]:
            assert command == 'capabilities'
            return {'instance': live.identity.model_dump()}

    assert instances.discover(tmp_path, client=Client) == [live]


def test_selector_arguments_reject_zero_and_conflicting_targets() -> None:
    assert instances.selector_arguments(['--instance', '-2', 'pause']) == (
        instances.Selector(instance=-2),
        ['pause'],
    )

    for arguments, message in [
        (['--instance', '0', 'pause'], 'cannot be zero'),
        (['--daemon', '--instance', '1', 'pause'], 'cannot be used together'),
    ]:
        try:
            instances.selector_arguments(arguments)
        except ValueError as error:
            assert message in str(error)
        else:
            raise AssertionError('selector was accepted')


def test_resolve_prefers_newest_local_and_uses_daemon_as_fallback(
    monkeypatch,
) -> None:
    daemon = _descriptor('daemon', 300, 1)
    older = _descriptor('local', 100, 2)
    newest = _descriptor('local', 200, 3)
    monkeypatch.setattr(instances, 'discover', lambda: [newest, older, daemon])
    monkeypatch.setattr(
        instances, 'external_control_endpoint', lambda: str(Path.home() / 'daemon')
    )
    monkeypatch.setattr(
        instances, 'external_event_endpoint', lambda: str(Path.home() / 'events')
    )

    assert instances.resolve(instances.Selector()).identity == newest.identity
    assert instances.resolve(instances.Selector(instance=-2)).identity == older.identity
    assert (
        instances.resolve(instances.Selector(instance=300)).identity == daemon.identity
    )
    assert instances.resolve(instances.Selector(daemon=True)).control_endpoint == str(
        Path.home() / 'daemon'
    )


def test_resolve_reports_available_instances_when_selector_is_unavailable(
    monkeypatch,
) -> None:
    descriptor = _descriptor('local', 100, 2)
    monkeypatch.setattr(instances, 'discover', lambda: [descriptor])

    try:
        instances.resolve(instances.Selector(instance=-2))
    except ValueError as error:
        assert str(error) == (
            'Recs instance -2 is unavailable. Live instances: local PID 100'
        )
    else:
        raise AssertionError('selector was accepted')


def test_settings_writer_finds_only_a_live_matching_destination(monkeypatch) -> None:
    match = _descriptor('local', 100, 2).model_copy(
        update={'settings_path': str(Path.home() / 'second-interface.json')}
    )
    other = _descriptor('local', 200, 3).model_copy(
        update={'settings_path': str(Path.home() / 'other.json')}
    )
    monkeypatch.setattr(instances, 'discover', lambda: [other, match])

    assert (
        instances.settings_writer(str(Path.home() / 'second-interface.json')) == match
    )
    assert instances.settings_writer(str(Path.home() / 'missing.json')) is None


def test_source_users_excludes_the_current_instance(monkeypatch) -> None:
    current = _descriptor('local', 100, 2)
    other = _descriptor('daemon', 200, 3).model_copy(update={'sources': ['Mic']})
    monkeypatch.setattr(instances, 'discover', lambda: [current, other])

    assert instances.source_users('Mic', current.identity) == [other]


def test_list_instances_reports_project_name(monkeypatch) -> None:
    descriptor = _descriptor('local', 100, 2)
    descriptor = descriptor.model_copy(
        update={
            'identity': descriptor.identity.model_copy(
                update={'project_name': 'second-interface'}
            )
        }
    )
    monkeypatch.setattr(instances, 'discover', lambda: [descriptor])

    assert instances.list_instances()[0]['project_name'] == 'second-interface'


def test_settings_claim_excludes_another_live_instance(
    tmp_path: Path,
) -> None:
    first = instances.InstanceIdentity(
        pid=100,
        start_token='first',
        started_at=1,
        role='local',
    )
    second = first.model_copy(update={'pid': 200, 'start_token': 'second'})
    first_claim = instances.claim_settings(
        str(Path.home() / 'second-interface.json'), first, tmp_path
    )

    with pytest.raises(ValueError, match='Recs PID 100 is already saving'):
        instances.claim_settings(
            str(Path.home() / 'second-interface.json'), second, tmp_path
        )

    instances.release_settings(first_claim)
    assert first_claim.path.read_text() == instances.SETTINGS_CLAIM_MARKER
    second_claim = instances.claim_settings(
        str(Path.home() / 'second-interface.json'), second, tmp_path
    )
    assert second_claim.path == first_claim.path
    instances.release_settings(second_claim)


def test_failed_owner_save_releases_settings_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    identity = instances.InstanceIdentity(
        pid=100, start_token='first', started_at=1, role='local'
    )
    settings_path = str(tmp_path / 'settings.json')

    def fail_save(path: Path, value: object) -> None:
        raise ReccyError('Could not save settings')

    with monkeypatch.context() as patch:
        patch.setattr(instances.settings, 'save', fail_save)
        with pytest.raises(ReccyError, match='Could not save settings'):
            instances.claim_settings(settings_path, identity, tmp_path)
    claim = instances.claim_settings(settings_path, identity, tmp_path)
    instances.release_settings(claim)


def test_settings_claim_blocks_legacy_claims_until_coordinated_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    identity = instances.InstanceIdentity(
        pid=100, start_token='old', started_at=1, role='local'
    )
    settings_path = str(Path.home() / 'second-interface.json')
    claim = instances.claim_settings(settings_path, identity, tmp_path)
    instances.release_settings(claim)
    claim.path.write_text(
        instances.SettingsClaim(
            identity=identity, settings_path=settings_path
        ).model_dump_json()
    )

    monkeypatch.setattr(instances, 'process_exists', lambda pid: True)
    with pytest.raises(ValueError, match='Recs PID 100 is already saving'):
        instances.claim_settings(settings_path, identity, tmp_path)

    monkeypatch.setattr(instances, 'process_exists', lambda pid: False)
    with pytest.raises(ValueError, match='Legacy settings claim must be cleared'):
        instances.claim_settings(settings_path, identity, tmp_path)


def test_settings_claim_recovers_after_another_process_exits(tmp_path: Path) -> None:
    context = multiprocessing.get_context('spawn')
    parent, child = context.Pipe()
    process = context.Process(target=_hold_settings_claim, args=(tmp_path, child))
    process.start()
    assert parent.poll(5)
    pid = parent.recv()
    identity = instances.InstanceIdentity(
        pid=os.getpid(), start_token='parent', started_at=1, role='local'
    )

    with pytest.raises(ValueError, match=f'Recs PID {pid} is already saving'):
        instances.claim_settings(
            str(Path.home() / 'second-interface.json'), identity, tmp_path
        )

    parent.send('exit')
    process.join(5)
    assert process.exitcode == 0
    claim = instances.claim_settings(
        str(Path.home() / 'second-interface.json'), identity, tmp_path
    )
    instances.release_settings(claim)


def _hold_settings_claim(home: Path, connection: Connection) -> None:
    identity = instances.InstanceIdentity(
        pid=os.getpid(), start_token='child', started_at=1, role='local'
    )
    claim = instances.claim_settings(
        str(Path.home() / 'second-interface.json'), identity, home
    )
    connection.send(identity.pid)
    connection.recv()
    assert claim.path.exists()


def _descriptor(
    role: instances.InstanceRole,
    pid: int,
    started_at: int,
) -> instances.InstanceDescriptor:
    return instances.InstanceDescriptor(
        identity=instances.InstanceIdentity(
            pid=pid,
            start_token=f'token-{pid}',
            started_at=started_at,
            role=role,
        ),
        control_endpoint=str(Path.home() / f'{pid}.sock'),
        event_endpoint=str(Path.home() / f'{pid}-events.sock'),
        protocol_version=11,
    )
