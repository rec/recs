"""Correct capture wall clocks and timestamp-based recording paths."""

import hashlib
import json
import os
import re
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from tempfile import mkdtemp
from typing import Annotated, Literal

import tyro
from pydantic import BaseModel, Field
from reccy.configuration import settings
from reccy.errors import ReccyError
from reccy.runtime.files import atomic_output
from ufor.codec import parse_score, score_toml
from ufor.recording import RecordingScore

from ..base.errors import RecsError
from . import legacy, session_record
from .files import asset_content
from .read import read_recording


class OffsetCli(BaseModel, frozen=True):
    """Shift stopped sessions recursively, including journals and recording documents.

    Seconds are added to recorded wall times. Positive values move recordings
    later; negative values move them earlier. Media bytes and native timing stay
    unchanged. Stop recording before using this command.
    """

    directory: Annotated[Path, tyro.conf.Positional]
    seconds: Annotated[float | None, tyro.conf.Positional] = Field(
        default=None, allow_inf_nan=False
    )
    """Signed offset in seconds, for example 3600 or -3600."""

    resume: bool = False
    """Resume the manifest given as directory; omit seconds."""


class SessionChange(BaseModel, frozen=True):
    source: Path
    destination: Path
    paths: dict[Path, Path]
    contents: dict[Path, str]


class OffsetOperation(BaseModel, frozen=True):
    kind: Literal['write', 'move', 'replace', 'mkdir', 'rmdir']
    destination: Path
    source: Path | None = None
    content: str | None = None


class OffsetManifest(BaseModel, frozen=True):
    changes: dict[Path, Path]
    operations: list[OffsetOperation]
    completed: int = 0


class OffsetProgress(BaseModel, frozen=True):
    completed: int = Field(ge=0)


def main(argv: list[str]) -> int:
    cfg = tyro.cli(OffsetCli, args=argv, prog='recs offset')
    if cfg.resume:
        if cfg.seconds is not None:
            raise RecsError('Do not supply seconds when resuming an offset')
        changes = resume_offset(cfg.directory)
    else:
        if cfg.seconds is None:
            raise RecsError('An offset in seconds is required')
        changes = offset_sessions(cfg.directory, cfg.seconds)
    for source, destination in changes:
        print(f'{source} -> {destination}')
    return 0


def offset_sessions(directory: Path, seconds: float) -> list[tuple[Path, Path]]:
    """Plan every change before moving or rewriting any session."""
    cfg = OffsetCli(directory=directory, seconds=seconds)
    root = cfg.directory.resolve()
    if not root.is_dir():
        raise RecsError(f'Not a directory: {root}')
    delta = timedelta(seconds=seconds)
    sessions = sorted(
        {
            p.parent
            for n in ('session-record.jsonl', 'recording.toml')
            for p in root.rglob(n)
        }
    )
    if not sessions:
        raise RecsError(f'No sessions found in {root}')
    if not delta:
        return [(p, p) for p in sessions]
    destinations = {p: _session_destination(p, delta) for p in sessions}
    for source, destination in destinations.items():
        if any(source.is_relative_to(p) for p in sessions if p != source):
            raise RecsError(f'Nested session directory: {source}')
        if (
            destination != source
            and destination.exists()
            and destination not in sessions
        ):
            raise RecsError(f'Destination already exists: {destination}')
    if len(set(destinations.values())) != len(sessions):
        raise RecsError('Multiple sessions have the same destination')
    changes = [_prepare(p, destinations, delta) for p in sessions]
    staging_parent = root.parent if root in sessions else root
    device = staging_parent.stat().st_dev
    for change in changes:
        for path in [change.source, *(change.source / p for p in change.paths)]:
            if path.stat().st_dev != device:
                raise RecsError(f'Offset cannot cross filesystems: {path}')
        parent = change.destination.parent
        while not parent.exists():
            parent = parent.parent
        if parent.stat().st_dev != device:
            raise RecsError(f'Offset destination is on another filesystem: {parent}')
    staging = Path(mkdtemp(prefix='recs-offset-', dir=staging_parent))
    operations: list[OffsetOperation] = []
    for i, change in enumerate(changes):
        for j, content in enumerate(change.contents.values()):
            operations.append(
                OffsetOperation(
                    kind='write',
                    destination=staging / f'{i}-{j}.replacement',
                    content=content,
                )
            )
    for i, change in enumerate(changes):
        operations.append(
            OffsetOperation(
                kind='move', source=change.source, destination=staging / str(i)
            )
        )
    for i, change in enumerate(changes):
        staged, renamed = staging / str(i), staging / f'{i}-renamed'
        operations.append(OffsetOperation(kind='mkdir', destination=renamed))
        for old, new in change.paths.items():
            if (change.source / old).is_dir():
                operations.append(
                    OffsetOperation(kind='mkdir', destination=renamed / new)
                )
            else:
                operations.append(
                    OffsetOperation(kind='mkdir', destination=(renamed / new).parent)
                )
                operations.append(
                    OffsetOperation(
                        kind='move', source=staged / old, destination=renamed / new
                    )
                )
        for old in sorted(change.paths, key=lambda p: len(p.parts), reverse=True):
            if (change.source / old).is_dir():
                operations.append(
                    OffsetOperation(kind='rmdir', destination=staged / old)
                )
        operations.append(OffsetOperation(kind='rmdir', destination=staged))
        for j, relative in enumerate(change.contents):
            operations.append(
                OffsetOperation(
                    kind='replace',
                    source=staging / f'{i}-{j}.replacement',
                    destination=renamed / relative,
                )
            )
    for i, change in enumerate(changes):
        operations.append(
            OffsetOperation(kind='mkdir', destination=change.destination.parent)
        )
        operations.append(
            OffsetOperation(
                kind='move',
                source=staging / f'{i}-renamed',
                destination=change.destination,
            )
        )
    manifest = staging / 'offset.json'
    settings.save(
        manifest,
        OffsetManifest(
            changes={c.source: c.destination for c in changes}, operations=operations
        ),
    )
    return resume_offset(manifest)


def resume_offset(path: Path) -> list[tuple[Path, Path]]:
    """Continue an offset using its persisted operation order, without rollback.

    A completed rename may precede its progress checkpoint after a crash. Its
    absent source and present destination identify that already completed step.
    Do not move or edit the transaction's files manually before resuming.
    """
    manifest = settings.load(path, OffsetManifest)
    progress = path.with_name(f'{path.stem}.progress.json')
    try:
        completed = (
            settings.load(progress, OffsetProgress).completed
            if progress.exists()
            else manifest.completed
        )
        if not 0 <= completed <= len(manifest.operations):
            raise RecsError('Offset checkpoint exceeds the operation plan')
        for i in range(completed, len(manifest.operations)):
            operation = manifest.operations[i]
            destination, source = operation.destination, operation.source
            if operation.kind == 'write':
                assert operation.content is not None
                with atomic_output(destination, sync=True) as temporary:
                    temporary.write_bytes(operation.content.encode())
            elif operation.kind == 'mkdir':
                destination.mkdir(parents=True, exist_ok=True)
            elif operation.kind == 'rmdir':
                if destination.exists():
                    destination.rmdir()
            else:
                assert source is not None
                if source.exists():
                    if operation.kind == 'replace':
                        source.replace(destination)
                    else:
                        if destination.exists():
                            raise RecsError(
                                f'Offset destination unexpectedly exists: {destination}'
                            )
                        source.rename(destination)
                elif not destination.exists():
                    raise RecsError(
                        'Offset source and destination are both missing: '
                        f'{source}, {destination}'
                    )
            settings.save(progress, OffsetProgress(completed=i + 1))
    except (OSError, ReccyError, RecsError) as error:
        raise RecsError(
            f'Offset interrupted; resume with recs offset {path} --resume: {error}'
        ) from error
    return list(manifest.changes.items())


def _prepare(
    source: Path, destinations: dict[Path, Path], delta: timedelta
) -> SessionChange:
    paths = {
        p.relative_to(source): Path(
            _shift_name(p.relative_to(source).as_posix(), delta)
        )
        for p in source.rglob('*')
    }
    if any(p.is_symlink() for p in source.rglob('*')):
        raise RecsError(f'Session contains symbolic links: {source}')
    if len(set(paths.values())) != len(paths):
        raise RecsError(f'Filename collision in {source}')
    contents: dict[Path, str] = {}
    journal_name = Path('session-record.jsonl')
    journal = source / journal_name
    document_path = source / 'recording.toml'
    document = (
        parse_score(document_path.read_text()) if document_path.exists() else None
    )
    if document is not None and not isinstance(document, RecordingScore):
        raise RecsError(f'Expected a recording document: {document_path}')
    active_journal = (
        next((a for a in document.assets if a.name == document.body.journal), None)
        if document is not None
        else None
    )
    legacy_journal = (
        active_journal is not None and active_journal.encoding == 'recs-session-v3'
    )
    if journal.exists():
        entries, errors = (
            legacy.read_entries(journal)
            if legacy_journal
            else session_record.read_entries(journal)
        )
        header = (
            legacy.SessionHeader if legacy_journal else session_record.SessionHeader
        )
        if errors and not (
            legacy_journal and legacy.has_truncated_json_tail(journal, errors)
        ):
            raise RecsError('; '.join(errors))
        if not entries or not isinstance(entries[0], header):
            raise RecsError(f'Missing session header: {journal}')
        records = [e.model_dump(mode='json', exclude_none=True) for e in entries]
        for record in records:
            _shift_record(record, source, destinations, delta)
        contents[journal_name] = ''.join(json.dumps(r) + '\n' for r in records)
    if document is not None:
        if not legacy_journal:
            document = read_recording(document_path)
        data = document.model_dump(mode='json', exclude_none=True)
        _shift_record(data, source, destinations, delta)
        evidence = None
        for asset in data['assets']:
            if asset['location']['kind'] != 'relative_file':
                raise RecsError(f'Expected session-local asset: {document_path}')
            if asset['name'] == document.body.journal:
                if (
                    legacy_journal
                    and asset['location']['path'] == 'migration/session-record-v3.jsonl'
                ):
                    assert active_journal is not None
                    snapshot = source / 'migration/session-record-v3.jsonl'
                    original = snapshot.read_bytes()
                    if (
                        hashlib.sha256(original).hexdigest()
                        != asset_content(active_journal).sha256
                    ):
                        raise RecsError(
                            f'Migration evidence hash does not match: {snapshot}'
                        )
                    evidence = active_journal.model_dump(mode='json', exclude_none=True)
                    evidence['name'] = 'migration-evidence'
                    asset['location']['path'] = journal_name.as_posix()
                content = contents.get(Path(asset['location']['path']))
                if content is None:
                    raise RecsError(f'Missing capture journal: {document_path}')
                payload = content.encode()
                facts = asset['content']
                if 'byte_length' in facts:
                    facts['byte_length'] = len(payload)
                if 'sha256' in facts:
                    facts['sha256'] = hashlib.sha256(payload).hexdigest()
        if evidence is not None:
            data['assets'].append(evidence)
        document = RecordingScore.model_validate(data)
        contents[Path('recording.toml')] = score_toml(document)
    return SessionChange(
        source=source, destination=destinations[source], paths=paths, contents=contents
    )


def _shift_record(
    data: object,
    source: Path,
    destinations: dict[Path, Path],
    delta: timedelta,
) -> None:
    if isinstance(data, list):
        for item in data:
            _shift_record(item, source, destinations, delta)
    elif isinstance(data, dict):
        for key, value in data.items():
            if key in {'metadata', 'application', 'value'}:
                continue
            if key in TIME_FIELDS and isinstance(value, str):
                shifted = datetime.fromisoformat(value) + delta
                data[key] = shifted.isoformat().replace('+00:00', 'Z')
            elif key in PATH_FIELDS and isinstance(value, str):
                data[key] = _shift_reference(value, source, destinations, delta)
            elif key == 'continued_at' and isinstance(value, list):
                data[key] = [
                    _shift_reference(v, source, destinations, delta) for v in value
                ]
            else:
                _shift_record(value, source, destinations, delta)
        if data.get('timebase') == 'wall' and isinstance(data.get('tick'), int):
            data['tick'] += (
                delta.days * 86400 + delta.seconds
            ) * 1_000_000_000 + delta.microseconds * 1000


def _shift_reference(
    value: str, source: Path, destinations: dict[Path, Path], delta: timedelta
) -> str:
    path = Path(value)
    absolute = (source / path).resolve()
    for old, new in destinations.items():
        if absolute.is_relative_to(old):
            relative = absolute.relative_to(old)
            target = new / _shift_name(relative.as_posix(), delta)
            return (
                str(target)
                if path.is_absolute()
                else Path(os.path.relpath(target, destinations[source])).as_posix()
            )
    # External continuation links still need rebasing when this session moves.
    return (
        value
        if path.is_absolute()
        else Path(os.path.relpath(absolute, destinations[source])).as_posix()
    )


def _session_destination(path: Path, delta: timedelta) -> Path:
    if not SESSION_SUFFIX.search(path.as_posix()):
        return path.with_name(_shift_name(path.name, delta))
    return Path(
        SESSION_SUFFIX.sub(
            lambda m: _shift_match(m, delta, '%Y/%m/%d/%H-%M-%S'), path.as_posix()
        )
    )


def _shift_name(value: str, delta: timedelta) -> str:
    for pattern, format in NAME_FORMATS:
        value = pattern.sub(partial(_shift_match, delta=delta, format=format), value)
    return value


def _shift_match(match: re.Match[str], delta: timedelta, format: str) -> str:
    return (datetime.strptime(match[0], format) + delta).strftime(format)


TIME_FIELDS = {'started_at', 'ended_at', 'timestamp', 'observed_at', 'first_timestamp'}
PATH_FIELDS = {
    'path',
    'from_path',
    'to_path',
    'current_path',
    'continued_from',
    'continued_at',
}
SESSION_SUFFIX = re.compile(r'\d{4}/\d{2}/\d{2}/\d{2}-\d{2}-\d{2}(?=(?:_\d+)?$)')
NAME_FORMATS = [
    (re.compile(r'(?<!\d)\d{8}-\d{6}(?!\d)'), '%Y%m%d-%H%M%S'),
    (re.compile(r'(?<!\d)\d{6}_\d{8}(?!\d)'), '%H%M%S_%Y%m%d'),
    (
        re.compile(r'(?<!\d)\d{4}/\d{2}/\d{2}/\d{2}-\d{2}-\d{2}(?!\d)'),
        '%Y/%m/%d/%H-%M-%S',
    ),
]
