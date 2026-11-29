"""Convert historical v3 journals while preserving media and original evidence."""

import hashlib
from collections.abc import Callable
from pathlib import Path
from typing import Annotated

import tyro
from pydantic import BaseModel
from reccy.runtime.files import atomic_output
from ufor.assets import RelativeFileLocation
from ufor.codec import parse_score, score_toml

from ..base.errors import RecsError
from .files import Verification, asset_content, verify_recording
from .legacy_finalize import prepare_legacy_recording


class MigrateSession(BaseModel, frozen=True):
    session: Annotated[Path, tyro.conf.Positional]
    paths_relative_to: Path | None = None


def main(argv: list[str] | None = None) -> int:
    config = tyro.cli(MigrateSession, args=argv, prog='recs session migrate')
    path, verification = migrate_session(config.session, config.paths_relative_to)
    print(path)
    print(
        f'Verified {verification.asset_count} assets, '
        f'{verification.audio_frames} audio frames, {verification.event_count} events.'
    )
    for note in verification.notes:
        print(note)
    return 0


def migrate_session(
    session: Path, paths_relative_to: Path | None = None
) -> tuple[Path, Verification]:
    root = session.resolve()
    journal = root / 'session-record.jsonl'
    output = root / 'recording.toml'
    snapshot = root / 'migration/session-record-v3.jsonl'
    report_path = root / 'migration/report.json'
    if not snapshot.parent.resolve().is_relative_to(root):
        raise RecsError('Migration directory escapes the session directory')
    document, notes = prepare_legacy_recording(journal, paths_relative_to)
    # No writes occur until every referenced finished payload has been verified.
    verification = verify_recording(document, root)
    original = journal.read_bytes()
    journal_asset = next(a for a in document.assets if a.name == document.body.journal)
    if hashlib.sha256(original).hexdigest() != asset_content(journal_asset).sha256:
        raise RecsError(
            'Session record changed during migration; retry after capture stops'
        )
    document = document.model_copy(
        update={
            'assets': [
                a.model_copy(
                    update={
                        'location': RelativeFileLocation(
                            path=snapshot.relative_to(root).as_posix()
                        )
                    }
                )
                if a.name == document.body.journal
                else a
                for a in document.assets
            ]
        }
    )
    verification = verification.model_copy(update={'notes': notes})
    report = (verification.model_dump_json(indent=2) + '\n').encode()
    encoded = score_toml(document).encode()
    for path, data in ((snapshot, original), (report_path, report), (output, encoded)):
        _matching_output(path, data)

    def verify_document(staged: Path) -> None:
        if (
            parse_score(staged.read_text()) != document
            or journal.read_bytes() != original
            or snapshot.read_bytes() != original
        ):
            raise RecsError('Written migration differs from the verified source')

    _publish(snapshot, original)
    _publish(report_path, report)
    _publish(output, encoded, verify_document)
    return output, verification


def _matching_output(path: Path, data: bytes) -> bool:
    if path.is_symlink() or (
        path.exists() and (not path.is_file() or path.read_bytes() != data)
    ):
        raise RecsError(
            f'Migration output already exists with different contents: {path}'
        )
    return path.exists()


def _publish(
    path: Path, data: bytes, verify: Callable[[Path], None] | None = None
) -> None:
    if _matching_output(path, data):
        if verify is not None:
            verify(path)
        return
    with atomic_output(path, sync=True) as temporary:
        temporary.write_bytes(data)
        if verify is not None:
            verify(temporary)
        _matching_output(path, data)
