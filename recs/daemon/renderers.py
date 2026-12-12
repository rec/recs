from reccy.services import models, renderers
from reccy.services.paths import service_paths

from .spec import RECS_SERVICE


def metadata(
    platform: models.Platform,
    recording_args: list[str],
    paths: models.ServicePaths | None = None,
) -> models.DaemonMetadata:
    return renderers.service_metadata(
        platform,
        RECS_SERVICE.name,
        daemon_args(recording_args),
        paths or service_paths(RECS_SERVICE, platform),
    )


def daemon_args(recording_args: list[str]) -> list[str]:
    if '--silent' in recording_args or '-s' in recording_args:
        return recording_args
    return ['--silent', *recording_args]
