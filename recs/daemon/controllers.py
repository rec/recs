import subprocess
from collections.abc import Callable
from pathlib import Path

from reccy.services import controller, models

from .models import DaemonStatus
from .spec import RECS_SERVICE


class ServiceController(controller.ServiceController):
    def __init__(
        self,
        platform: models.Platform,
        home: Path | None = None,
        runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
        service_definition: models.ServiceSpec = RECS_SERVICE,
    ) -> None:
        super().__init__(
            service_definition,
            platform,
            home,
            runner,
            status_model=DaemonStatus,
            status_error_attribute='gui_ipc_error',
            status_error_label='GUI IPC error',
        )
