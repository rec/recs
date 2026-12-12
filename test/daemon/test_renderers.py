import plistlib
import sys
from pathlib import Path

from reccy.services import renderers
from reccy.services.models import Platform, ServiceSpec
from reccy.services.paths import service_paths

from recs.daemon import paths
from recs.daemon.renderers import daemon_args, metadata
from recs.daemon.spec import RECS_SERVICE


def test_daemon_args_adds_silent() -> None:
    assert daemon_args(['--include', 'Mic']) == [
        '--silent',
        '--include',
        'Mic',
    ]


def test_daemon_args_preserves_existing_silent() -> None:
    assert daemon_args(['--silent', '--include', 'Mic']) == [
        '--silent',
        '--include',
        'Mic',
    ]


def test_macos_launch_agent() -> None:
    locations = service_paths(RECS_SERVICE, Platform.macos, Path('/Users/tom'))
    value = metadata(Platform.macos, ['--include', 'Mic'], locations)

    definition = renderers.macos_launch_agent(value, locations, RECS_SERVICE)
    plist = plistlib.loads(definition.content.encode())

    assert definition.path == Path(
        '/Users/tom/Library/LaunchAgents/com.swirly.recs.plist'
    )
    assert plist['Label'] == 'com.swirly.recs'
    assert plist['ProgramArguments'] == [
        sys.executable,
        '-m',
        'reccy.services.runner',
        '/Users/tom/Library/Logs/recs/recs.log',
        'recs',
        'recs',
        '--silent',
        '--include',
        'Mic',
    ]
    assert plist['EnvironmentVariables'] == {'RECS_DAEMON': '1'}
    assert plist['RunAtLoad'] is True
    assert plist['KeepAlive'] is True


def test_paths_support_custom_service_identity() -> None:
    service = ServiceSpec(
        name='lyte',
        display_name='lyte',
        description='lyte lighting daemon',
        launchd_label='com.swirly.lyte',
        daemon_env_var='LYTE_DAEMON',
        windows_pipe=r'\\.\pipe\lyte',
    )

    linux = service_paths(service, Platform.linux, Path('/home/tom'))
    macos = service_paths(service, Platform.macos, Path('/Users/tom'))
    windows = service_paths(service, Platform.windows, Path('C:/Users/tom'))

    assert linux.metadata == Path('/home/tom/.config/lyte/daemon.json')
    assert linux.service == Path('/home/tom/.config/systemd/user/lyte.service')
    assert linux.control_endpoint == Path('/home/tom/.local/state/lyte/gui.sock')
    assert macos.service == Path(
        '/Users/tom/Library/LaunchAgents/com.swirly.lyte.plist'
    )
    assert windows.control_endpoint == r'\\.\pipe\lyte'


def test_external_ipc_paths_use_platform_endpoints() -> None:
    home = Path('/home/tom')

    assert paths.external_control_endpoint(home, Platform.linux) == (
        home / '.local/state/recs/control.sock'
    )
    assert paths.external_event_endpoint(home, Platform.linux) == (
        home / '.local/state/recs/events.sock'
    )
    assert paths.external_control_endpoint(home, Platform.windows) == (
        r'\\.\pipe\recs-control'
    )
    assert paths.external_event_endpoint(home, Platform.windows) == (
        r'\\.\pipe\recs-events'
    )


def test_linux_systemd_unit() -> None:
    locations = service_paths(RECS_SERVICE, Platform.linux, Path('/home/tom'))
    value = metadata(Platform.linux, ['--include', 'Mic'], locations)

    definition = renderers.linux_systemd_unit(value, locations, RECS_SERVICE)

    assert definition.path == Path('/home/tom/.config/systemd/user/recs.service')
    assert (
        f'ExecStart={sys.executable} -m reccy.services.runner '
        '/home/tom/.local/state/recs/recs.log recs recs --silent --include Mic'
        in definition.content
    )
    assert 'Environment=RECS_DAEMON=1' in definition.content
    assert 'RECCY_LOG_PATH' not in definition.content
    assert 'Restart=always' in definition.content
    assert 'WantedBy=default.target' in definition.content


def test_linux_systemd_unit_supports_custom_service_identity() -> None:
    service = ServiceSpec(
        name='lyte',
        display_name='lyte',
        description='lyte lighting daemon',
        launchd_label='com.swirly.lyte',
        daemon_env_var='LYTE_DAEMON',
        windows_pipe=r'\\.\pipe\lyte',
    )
    locations = service_paths(service, Platform.linux, Path('/home/tom'))
    value = renderers.service_metadata(
        Platform.linux,
        'recs',
        ['run-daemon'],
        locations,
    )

    definition = renderers.linux_systemd_unit(value, locations, service)

    assert definition.path == Path('/home/tom/.config/systemd/user/lyte.service')
    assert 'Description=lyte lighting daemon' in definition.content
    assert (
        f'ExecStart={sys.executable} -m reccy.services.runner '
        '/home/tom/.local/state/lyte/lyte.log lyte recs run-daemon'
        in definition.content
    )
    assert 'Environment=LYTE_DAEMON=1' in definition.content
    assert 'RECCY_LOG_PATH' not in definition.content


def test_linux_xdg_autostart() -> None:
    value = metadata(Platform.linux, ['--include', 'Mic'])

    definition = renderers.linux_xdg_autostart(value, Path('/home/tom'), RECS_SERVICE)

    assert definition.path == Path('/home/tom/.config/autostart/recs.desktop')
    assert 'Type=Application' in definition.content
    assert (
        f'Exec={sys.executable} -m reccy.services.runner '
        '/home/tom/.local/state/recs/recs.log recs recs --silent --include Mic'
        in definition.content
    )
    assert 'Terminal=false' in definition.content


def test_windows_task_definition() -> None:
    locations = service_paths(RECS_SERVICE, Platform.windows, Path('C:/Users/tom'))
    value = metadata(Platform.windows, ['--include', 'Mic Array'], locations)

    task = renderers.windows_task(value, locations, RECS_SERVICE)

    assert task.task_name == 'recs'
    assert task.arguments == [
        '-m',
        'reccy.services.runner',
        'C:/Users/tom/AppData/Local/recs/logs/recs.log',
        'recs',
        'recs',
        '--silent',
        '--include',
        'Mic Array',
    ]
    assert task.log.name == 'recs.log'
