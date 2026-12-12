import os
import plistlib
import shutil
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from reccy.paths import legal_filename, legal_path

from recs.base import times
from recs.cfg import path_pattern
from recs.cfg.cfg import Cfg
from recs.daemon import gui_ipc

DEFAULT_PROJECT_DIRECTORY = '-default-'


def reserve_directory(path: Path) -> Path:
    candidate = path
    index = 0
    while True:
        try:
            candidate.mkdir(parents=True, exist_ok=False)
        except FileExistsError:
            index += 1
            candidate = path.with_name(f'{path.name}_{index}')
        else:
            return candidate


@dataclass(frozen=True)
class MountedDisk:
    path: Path
    uuid: str


def with_default_output_directory(cfg: Cfg, timestamp: float) -> Cfg:
    if cfg.directory.output_directory:
        return cfg

    if (record_directory := daemon_record_directory(cfg)) is not None:
        output_directory = record_directory
    else:
        output_directory = ''

    directory = cfg.directory.model_copy(
        update={'output_directory': str(output_directory)}
    )
    result = cfg.model_copy(update={'directory': directory})
    result.__dict__.pop('output_path_pattern', None)
    return result


def daemon_record_directory(cfg: Cfg) -> Path | None:
    if not gui_ipc.daemon_mode_enabled():
        return None
    path = legal_path(Path(cfg.general.default_record_directory))
    if path.is_absolute():
        return path
    return record_disk() / path


def session_directory(
    output_directory: str, timestamp: float, project_name: str | None = None
) -> Path:
    directory = (
        Path(project_name or DEFAULT_PROJECT_DIRECTORY)
        / session_day_directory(timestamp)
        / session_directory_name(timestamp)
    )
    if not output_directory:
        return available_directory(directory)
    return available_directory(
        formatted_output_directory(output_directory, timestamp) / directory
    )


def media_session_directory(session_directory: Path, medium: str) -> Path:
    return session_directory / medium


def record_disk() -> Path:
    disks = mounted_record_disks()
    if not disks:
        return Path.home()
    return max(disks, key=lambda p: shutil.disk_usage(p).free)


def timestamp_or_now(timestamp: float | None) -> float:
    return times.timestamp() if timestamp is None else timestamp


def mounted_record_disks() -> list[Path]:
    if os.name == 'nt':
        return windows_record_disks()

    disks: list[Path] = []
    for parent in record_disk_parents():
        try:
            children = list(parent.iterdir())
        except OSError:
            continue
        disks.extend(p for p in children if p.is_dir() and p.is_mount())
    return disks


def mounted_disk(path: Path) -> MountedDisk | None:
    resolved = path.resolve()
    mounts = sorted(mounted_record_disks(), key=lambda p: len(p.parts), reverse=True)
    for mount in mounts:
        if not resolved.is_relative_to(mount.resolve()):
            continue
        if uuid := mounted_disk_uuid(mount):
            return MountedDisk(mount, uuid)
    return None


def mounted_disks_with_uuid() -> list[MountedDisk]:
    return [
        MountedDisk(path, uuid)
        for path in mounted_record_disks()
        if (uuid := mounted_disk_uuid(path))
    ]


def mounted_disk_uuid(path: Path) -> str | None:
    try:
        return _volume_id(path)
    except (OSError, subprocess.TimeoutExpired, plistlib.InvalidFileException):
        return None


def _volume_id(path: Path) -> str | None:
    if sys.platform == 'win32':
        for volume in os.listvolumes():
            if any(Path(m) == path for m in os.listmounts(volume)):
                return volume
        return None
    if sys.platform == 'darwin':
        result = subprocess.run(
            ['diskutil', 'info', '-plist', str(path)],
            capture_output=True,
            check=False,
            timeout=1,
        )
        if result.returncode:
            return None
        data = plistlib.loads(result.stdout)
        value = data.get('VolumeUUID')
        return value if isinstance(value, str) else None
    if sys.platform.startswith('linux'):
        result = subprocess.run(
            ['findmnt', '--noheadings', '--output', 'UUID', '--target', str(path)],
            timeout=1,
            capture_output=True,
            check=False,
            text=True,
        )
        value = result.stdout.strip()
        if result.returncode:
            return None
        return value or None
    return None


def record_disk_parents() -> list[Path]:
    parents = [Path('/Volumes'), Path('/media'), Path('/mnt')]
    user = os.environ.get('USER')
    if user:
        parents.append(Path('/run/media') / user)
    return parents


def windows_record_disks() -> list[Path]:
    system = Path.home().anchor.lower()
    disks = []
    for letter in 'ABCDEFGHIJKLMNOPQRSTUVWXYZ':
        path = Path(f'{letter}:/')
        if path.exists() and path.anchor.lower() != system:
            disks.append(path)
    return disks


def available_directory(path: Path) -> Path:
    if not path.exists() and not path.is_symlink():
        return path

    index = 1
    while True:
        candidate = path.with_name(f'{path.name}_{index}')
        if not candidate.exists() and not candidate.is_symlink():
            return candidate
        index += 1


def session_directory_name(timestamp: float) -> str:
    return legal_filename(datetime.fromtimestamp(timestamp).strftime('%H:%M:%S'))


def session_day_directory(timestamp: float) -> Path:
    return Path(datetime.fromtimestamp(timestamp).strftime('%Y/%m/%d'))


def formatted_output_directory(output_directory: str, timestamp: float) -> Path:
    ts = datetime.fromtimestamp(timestamp)
    try:
        return legal_path(
            Path(ts.strftime(output_directory).format(**path_pattern.path_times(ts)))
        )
    except KeyError:
        prefix = output_directory.split('{', 1)[0].rstrip('/\\')
        return legal_path(Path(prefix or '.'))


def existing_parent(path: Path) -> Path:
    for candidate in (path, *path.parents):
        if candidate.exists():
            return candidate
    return Path()


def open_folder(path: Path) -> None:
    commands = {
        'darwin': ['open', str(path)],
        'win32': ['explorer', str(path)],
    }
    command = commands.get(sys.platform, ['xdg-open', str(path)])
    subprocess.run(command, check=False)
