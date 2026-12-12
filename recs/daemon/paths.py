from pathlib import Path

from reccy.services import models, paths


def external_control_endpoint(
    home: Path | None = None,
    platform: models.Platform | None = None,
) -> Path | str:
    if (platform or paths.current_platform()) == models.Platform.windows:
        return r'\\.\pipe\recs-control'
    return (home or Path.home()) / '.local/state/recs/control.sock'


def external_event_endpoint(
    home: Path | None = None,
    platform: models.Platform | None = None,
) -> Path | str:
    if (platform or paths.current_platform()) == models.Platform.windows:
        return r'\\.\pipe\recs-events'
    return (home or Path.home()) / '.local/state/recs/events.sock'
