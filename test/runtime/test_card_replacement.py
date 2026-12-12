from pathlib import Path

import pytest

from recs.cfg.cfg import Cfg
from recs.recording import recording_paths
from recs.runtime import card_replacement


def test_poll_gates_probes_and_timeout_uses_one_snapshot(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    disk = recording_paths.MountedDisk(tmp_path, 'uuid')
    monkeypatch.setattr(recording_paths, 'mounted_disk', lambda path: disk)
    probes: list[int] = []

    def mounts() -> list[recording_paths.MountedDisk]:
        probes.append(1)
        return [disk]

    monkeypatch.setattr(recording_paths, 'mounted_disks_with_uuid', mounts)
    cfg = Cfg(
        output_directory=str(tmp_path),
        card_replace_poll_seconds=1,
        card_replace_timeout_seconds=10,
    )
    replacement = card_replacement.CardReplacement()
    replacement.start(cfg, tmp_path, 100)
    for now in [100, 100.1, 100.2, 110]:
        replacement.destination(cfg, now)
    assert len(probes) == 2


def test_stalled_volume_probe_is_bounded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(recording_paths.sys, 'platform', 'linux')

    def timeout(args: list[str], *, timeout: float, **kwargs: object) -> None:
        assert timeout <= 1
        raise recording_paths.subprocess.TimeoutExpired(args, timeout)

    monkeypatch.setattr(recording_paths.subprocess, 'run', timeout)
    assert recording_paths.mounted_disk_uuid(tmp_path) is None


def test_card_replacement_uses_same_relative_output_path_on_new_card(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    old = tmp_path / 'old-card'
    new = tmp_path / 'new-card'
    output = old / 'recs' / 'audio'
    session = output / '2026-08-28 12-00-00'
    session.mkdir(parents=True)
    new.mkdir()
    replacement = card_replacement.CardReplacement()
    old_disk = recording_paths.MountedDisk(old, 'old-uuid')
    new_disk = recording_paths.MountedDisk(new, 'new-uuid')
    monkeypatch.setattr(recording_paths, 'mounted_disk', lambda path: old_disk)
    mounts = [old_disk]
    monkeypatch.setattr(recording_paths, 'mounted_disks_with_uuid', lambda: mounts)
    cfg = Cfg(
        output_directory=str(output),
        card_replace_poll_seconds=1,
        card_replace_timeout_seconds=300,
    )

    started = replacement.start(cfg, session, 100)
    assert started.old_uuid == 'old-uuid'
    assert replacement.destination(cfg, 100) is None

    mounts[:] = [new_disk]
    destination = replacement.destination(cfg, 101)

    assert destination == card_replacement.CardReplacementDestination(
        new / 'recs' / 'audio', 'replacement_card_available', new_disk
    )


def test_card_replacement_falls_back_to_old_card_after_timeout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    old = tmp_path / 'old-card'
    output = old / 'recs'
    session = output / '2026-08-28 12-00-00'
    session.mkdir(parents=True)
    replacement = card_replacement.CardReplacement()
    old_disk = recording_paths.MountedDisk(old, 'old-uuid')
    monkeypatch.setattr(recording_paths, 'mounted_disk', lambda path: old_disk)
    monkeypatch.setattr(recording_paths, 'mounted_disks_with_uuid', lambda: [old_disk])
    cfg = Cfg(output_directory=str(output), card_replace_timeout_seconds=300)

    replacement.start(cfg, session, 100)

    assert replacement.destination(
        cfg, 400
    ) == card_replacement.CardReplacementDestination(
        output, 'replacement_timeout', old_disk
    )


def test_unmounted_card_replacement_uses_remounted_original_immediately(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    old = tmp_path / 'old-card'
    output = old / 'recs'
    old_disk = recording_paths.MountedDisk(old, 'old-uuid')
    mounts: list[recording_paths.MountedDisk] = []
    monkeypatch.setattr(recording_paths, 'mounted_disks_with_uuid', lambda: mounts)
    replacement = card_replacement.CardReplacement()
    cfg = Cfg(output_directory=str(output), card_replace_poll_seconds=1)

    replacement.start_after_unmount(cfg, output, old_disk, 100)
    assert replacement.destination(cfg, 100) is None

    mounts.append(old_disk)
    assert replacement.destination(
        cfg, 101
    ) == card_replacement.CardReplacementDestination(
        output, 'original_card_remounted', old_disk
    )
