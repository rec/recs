import contextlib
import io
import tempfile
from pathlib import Path
from typing import cast

import tyro
from pydantic import BaseModel
from reccy.checks import Outcome, Report, Result
from reccy.protocol import ipc, rpc
from reccy.services import paths

from recs.base.errors import RecsError
from recs.cfg import cli, run_cli, settings

from . import gui_ipc
from .controllers import ServiceController
from .paths import external_control_endpoint


class PreflightCommand(BaseModel, frozen=True):
    pass


def main(argv: list[str]) -> int:
    tyro.cli(PreflightCommand, args=argv, prog='recs preflight')
    report = preflight()
    for check in report.results:
        state = 'PASS' if check.outcome == Outcome.passed else 'FAIL'
        print(f'{state} {check.key}: {check.detail}')
    passed = report.ok
    print('Preflight passed' if passed else 'Preflight failed')
    return 0 if passed else 1


def preflight() -> Report:
    platform = paths.current_platform()
    status = ServiceController(platform).status()
    service_ok = status.installed and status.running is True
    checks = [
        Result(
            key='service',
            outcome=Outcome.passed
            if service_ok
            else Outcome.unknown
            if status.installed and status.running is None
            else Outcome.failed,
            detail=(
                'installed and running'
                if service_ok
                else _service_failure(status.installed, status.running, status.details)
            ),
        )
    ]

    metadata = gui_ipc.load_metadata()
    checks.append(_settings_check(metadata.argv if metadata is not None else None))

    snapshot: dict[str, object] | None = None
    if not service_ok:
        ownership = Result(
            key='ownership', outcome=Outcome.unknown, detail='daemon is not running'
        )
    else:
        try:
            response = rpc.Client(
                external_control_endpoint(platform=platform),
                role='preflight',
            ).call('status_snapshot')
        except (
            rpc.RemoteError,
            BrokenPipeError,
            ConnectionError,
            OSError,
            TimeoutError,
        ) as error:
            ownership = Result(
                key='ownership',
                outcome=Outcome.unknown,
                detail=str(error) or type(error).__name__,
            )
        else:
            if isinstance(response, ipc.Error):
                ownership = Result(
                    key='ownership', outcome=Outcome.unknown, detail=response.message
                )
            elif isinstance(response, dict):
                snapshot = response
                ownership = Result(
                    key='ownership',
                    outcome=Outcome.passed,
                    detail='service and recorder control endpoint agree',
                )
            else:
                ownership = Result(
                    key='ownership',
                    outcome=Outcome.unknown,
                    detail='recorder returned an invalid status response',
                )
    checks.append(ownership)
    checks.append(_output_check(snapshot))
    checks.append(_device_check(snapshot))
    return Report(
        results=checks,
        required=['service', 'settings', 'ownership', 'output', 'devices'],
    )


def _settings_check(arguments: list[str] | None) -> Result:
    if arguments is None:
        return Result(
            key='settings',
            outcome=Outcome.failed,
            detail='daemon metadata is missing or invalid',
        )
    errors = io.StringIO()
    try:
        with contextlib.redirect_stderr(errors):
            cfg = tyro.cli(cli.CliCfg, args=arguments, prog='recs')
        general = cfg.general.model_copy(update={'save_settings': True})
        cfg = cfg.model_copy(update={'general': general})
        settings.load(cfg, run_cli.cli_overrides(arguments), daemon=True)
    except (RecsError, SystemExit) as error:
        detail = errors.getvalue().strip() or str(error) or 'invalid daemon arguments'
        return Result(key='settings', outcome=Outcome.failed, detail=detail)
    return Result(key='settings', outcome=Outcome.passed, detail='valid')


def _output_check(snapshot: dict[str, object] | None) -> Result:
    if snapshot is None:
        return Result(
            key='output',
            outcome=Outcome.unknown,
            detail='recorder status is unavailable',
        )
    path_value = snapshot.get('session_directory')
    if not isinstance(path_value, str) or not path_value:
        return Result(
            key='output',
            outcome=Outcome.unknown,
            detail='session directory is unavailable',
        )
    path = Path(path_value)
    parent = next((p for p in (path, *path.parents) if p.exists()), None)
    if parent is None:
        return Result(
            key='output',
            outcome=Outcome.failed,
            detail=f'{path}: no existing parent directory',
        )
    try:
        with tempfile.NamedTemporaryFile(prefix='.recs-preflight-', dir=parent):
            pass
    except OSError as error:
        return Result(key='output', outcome=Outcome.failed, detail=f'{parent}: {error}')
    return Result(key='output', outcome=Outcome.passed, detail=f'{parent} is writable')


def _device_check(snapshot: dict[str, object] | None) -> Result:
    if snapshot is None:
        return Result(
            key='devices',
            outcome=Outcome.unknown,
            detail='recorder status is unavailable',
        )
    values = snapshot.get('devices')
    if not isinstance(values, list) or any(
        not isinstance(d, dict) or not isinstance(d.get('online'), bool) for d in values
    ):
        return Result(
            key='devices', outcome=Outcome.unknown, detail='invalid device status'
        )
    if not values:
        return Result(
            key='devices', outcome=Outcome.failed, detail='no configured audio devices'
        )
    devices = cast(list[dict[str, object]], values)
    offline = sorted(
        str(d.get('name', 'unknown')) for d in devices if not d.get('online')
    )
    if offline:
        return Result(
            key='devices',
            outcome=Outcome.failed,
            detail=f'offline: {", ".join(offline)}',
        )
    return Result(
        key='devices', outcome=Outcome.passed, detail=f'{len(devices)} online'
    )


def _service_failure(installed: bool, running: bool | None, details: str) -> str:
    if not installed:
        return 'not installed'
    if running is not True:
        return details or 'not running'
    return details or 'unavailable'
