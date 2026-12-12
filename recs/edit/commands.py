import os
from pathlib import Path

import soundfile
import tomlkit
from ufor.arrangement import (
    ArrangementScore,
)
from ufor.encoding import Format
from ufor.recording import AudioStream, RecordingScore
from ufor.references import RecordSelector

from recs.base.errors import RecsError
from recs.edit.inputs import SourceSpec
from recs.edit.options import EditOptions
from recs.edit.schema import CommandKind, parse_edit, parse_partial_edit
from recs.recording.read import find_recordings, read_recording_chain, recording_path

from . import generation


class SessionRecordRequired(RecsError):
    pass


def resolve_command(command: str, cwd: Path) -> tuple[dict[str, object], Path]:
    explicit = Path(command)
    if explicit.suffix == '.toml' or explicit.parent != Path('.'):
        path = (cwd / explicit).resolve()
        if not path.is_file():
            raise RecsError(f'Edit command file does not exist: {path}')
        return _resolve_file(path, discover_commands(cwd), []), path

    commands = discover_commands(cwd)
    paths = commands.get(command, [])
    if not paths:
        raise RecsError(f'Unknown edit command {command!r}')
    if len(paths) > 1:
        raise RecsError(
            f'Edit command {command!r} is defined more than once: '
            + ', '.join(str(p) for p in paths)
        )
    return _resolve_file(paths[0], commands, []), paths[0]


def command_operation(recipe: dict[str, object]) -> CommandKind | None:
    if recipe.get('format') == 'recs':
        parse_edit(tomlkit.dumps(recipe))
        return None
    partial = parse_partial_edit(tomlkit.dumps(recipe))
    return partial.command.operation if partial.command is not None else None


def discover_commands(cwd: Path) -> dict[str, list[Path]]:
    directories = [
        cwd / '.recs/edit',
        _user_config_directory() / 'recs/edit',
        Path(__file__).parent / 'commands',
    ]
    result: dict[str, list[Path]] = {}
    for directory in directories:
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob('*.toml')):
            result.setdefault(path.stem, []).append(path.resolve())
    return result


def complete_or_generate(
    recipe: dict[str, object],
    input_paths: list[Path],
    options: EditOptions,
    definitions: dict[Path, RecordingScore] | None = None,
) -> ArrangementScore:
    text = tomlkit.dumps(recipe)
    try:
        return parse_edit(text)
    except ValueError:
        pass
    return complete_or_generate_tracks(
        recipe, input_tracks(input_paths), options, definitions
    )


def complete_or_generate_tracks(
    recipe: dict[str, object],
    tracks: list[generation.InputTrack],
    options: EditOptions,
    definitions: dict[Path, RecordingScore] | None = None,
) -> ArrangementScore:
    text = tomlkit.dumps(recipe)
    try:
        return parse_edit(text)
    except ValueError:
        pass
    partial = parse_partial_edit(text)
    if partial.command is None or partial.command.operation is None:
        raise RecsError('Partial edit command has no _command.operation')
    if not tracks:
        raise SessionRecordRequired('This edit command requires an input')
    document = generation.generate(
        partial.command.operation,
        tracks,
        options.channel,
        options.start,
        options.end,
        options.interval,
        options.format,
        options.subtype,
        options.route_gain,
        options.crossfade,
        definitions,
    )
    generated = _dictionary(document['body'], 'Invalid arrangement body')
    overlay = {k: v for k, v in recipe.items() if k not in {'extends', '_command'}}
    defaults: dict[str, object] = {}
    if outputs := overlay.pop('outputs', None):
        if not isinstance(outputs, list) or len(outputs) != 1:
            raise RecsError('Generated commands accept one [[outputs]] defaults table')
        defaults = _dictionary(outputs[0], 'Invalid [[outputs]] defaults table')
    destination_defaults = {
        k: defaults.pop(k) for k in ('path', 'format', 'subtype') if k in defaults
    }
    for field in ('normalize', 'gain'):
        if (value := getattr(options, field)) is not None:
            defaults[field] = value
    generated_outputs = document['outputs']
    assert isinstance(generated_outputs, list)
    document['outputs'] = [
        _dictionary(o, 'Invalid output')
        | {
            'binding': _merge(
                _dictionary(
                    _dictionary(o, 'Invalid output')['binding'], 'Invalid binding'
                ),
                defaults,
            )
        }
        for o in generated_outputs
    ]
    destinations = document['destinations']
    assert isinstance(destinations, list)
    resolved_destinations: list[dict[str, object]] = []
    for value in destinations:
        destination = _dictionary(value, 'Invalid destination')
        destination.update(destination_defaults)
        if options.format is not None:
            destination['format'] = options.format
            if options.subtype is None:
                destination.pop('subtype', None)
        if options.subtype is not None:
            destination['subtype'] = options.subtype
        destination['path'] = str(
            Path(str(destination['path'])).with_suffix(f'.{destination["format"]}')
        )
        resolved_destinations.append(destination)
    document['destinations'] = resolved_destinations
    document['body'] = _merge(generated, overlay)
    return ArrangementScore.model_validate(document)


def input_tracks(paths: list[Path]) -> list[generation.InputTrack]:
    return _input_tracks(_expand_input_paths(paths))


def latest_record(cwd: Path) -> Path:
    records = find_recordings(cwd)
    if not records:
        raise RecsError(f'No recording found below {cwd}')
    return max(records, key=lambda p: p.stat().st_mtime)


def _resolve_file(
    path: Path, commands: dict[str, list[Path]], stack: list[Path]
) -> dict[str, object]:
    if path in stack:
        chain = ' -> '.join(str(p) for p in stack + [path])
        raise RecsError(f'Edit command inheritance cycle: {chain}')
    text = path.read_text()
    data = dict(tomlkit.parse(text))
    if data.get('format') == 'recs':
        parse_edit(text)
        return data
    partial = parse_partial_edit(text)
    if not partial.extends:
        return data
    paths = commands.get(partial.extends, [])
    if len(paths) != 1:
        detail = 'not found' if not paths else ', '.join(str(p) for p in paths)
        raise RecsError(f'Extended command {partial.extends!r}: {detail}')
    return _merge(_resolve_file(paths[0], commands, stack + [path]), data)


def _merge(base: dict[str, object], overlay: dict[str, object]) -> dict[str, object]:
    result = dict(base)
    for key, value in overlay.items():
        previous = result.get(key)
        if isinstance(previous, dict) and isinstance(value, dict):
            result[key] = _merge(
                _dictionary(previous, f'Invalid table {key}'),
                _dictionary(value, f'Invalid table {key}'),
            )
        else:
            result[key] = value
    return result


def _dictionary(value: object, message: str) -> dict[str, object]:
    if not isinstance(value, dict) or any(not isinstance(k, str) for k in value):
        raise RecsError(message)
    return {str(k): v for k, v in value.items()}


def _expand_input_paths(values: list[Path]) -> list[Path]:
    result: list[Path] = []
    for value in values:
        path = recording_path(value).resolve()
        if path.is_file():
            if (
                path.name not in {'recording.toml', 'session-record.jsonl'}
                and path.suffix.lower() not in AUDIO_SUFFIXES
            ):
                raise RecsError(f'Unsupported edit input file: {path}')
            result.append(path)
            continue
        if not path.is_dir():
            raise RecsError(f'Edit input does not exist: {path}')
        if (record := recording_path(path)).is_file():
            result.append(record)
            continue
        media = sorted(
            p
            for p in path.iterdir()
            if p.is_file() and p.suffix.lower() in AUDIO_SUFFIXES
        )
        records = find_recordings(path)
        if media and records:
            raise RecsError(f'Edit input directory mixes media and sessions: {path}')
        if media:
            result.extend(media)
        elif len(records) == 1:
            result.extend(records)
        elif records:
            raise RecsError(
                f'Edit input directory contains multiple session records: {path}'
            )
        else:
            raise RecsError(f'Edit input directory contains no supported audio: {path}')
    return result


def _input_tracks(paths: list[Path]) -> list[generation.InputTrack]:
    result: list[generation.InputTrack] = []
    identifiers: list[str] = []
    qualify = len(paths) > 1
    for path in paths:
        is_recording = path.name in {'recording.toml', 'session-record.jsonl'}
        name = path.parent.name if is_recording else path.stem
        input_id = generation.unique_identifier(name, identifiers)
        identifiers.append(input_id)
        if is_recording:
            result.extend(_record_tracks(path, input_id, qualify))
        else:
            result.append(_file_track(path, input_id))
    if paths and not result:
        raise RecsError('Edit inputs contain no audio tracks')
    return result


def _record_tracks(
    path: Path, input_id: str, qualify: bool
) -> list[generation.InputTrack]:
    records = read_recording_chain(path)
    streams = [
        (d, s) for _, d in records for s in d.body.streams if isinstance(s, AudioStream)
    ]
    names = list(
        dict.fromkeys(
            ((s.source_name or s.source_id), (s.track_name or s.name))
            for _, s in streams
        )
    )
    result: list[generation.InputTrack] = []
    for source_name, track_name in names:
        selected = [
            (d, s)
            for d, s in streams
            if (s.source_name or s.source_id, s.track_name or s.name)
            == (source_name, track_name)
        ]
        widths = {len(s.stream.channels) for _, s in selected}
        rates = {
            t.rate.numerator
            for d, s in selected
            for t in d.timebases
            if t.name == s.stream.timebase and t.rate.denominator == 1
        }
        if len(widths) != 1 or len(rates) != 1:
            raise RecsError(
                f'Inconsistent audio metadata for {source_name}:{track_name} in {path}'
            )
        selector = f'{source_name}:{track_name}'
        label = f'{input_id}:{selector}' if qualify else selector
        result.append(
            generation.InputTrack(
                label=label,
                selectors=[label],
                source=SourceSpec(
                    name='source',
                    record=path,
                    selector=RecordSelector(source=source_name, track=track_name),
                ),
                channels=next(iter(widths)),
                sample_rate=next(iter(rates)),
                frame_count=max(s.end for _, s in selected),
            )
        )
    if not result:
        raise RecsError(f'No finished audio in {path}')
    return result


def _file_track(path: Path, input_id: str) -> generation.InputTrack:
    try:
        info = soundfile.info(path)
    except soundfile.LibsndfileError as e:
        raise RecsError(f'Cannot read edit input {path}: {e}') from e
    return generation.InputTrack(
        label=input_id,
        selectors=[input_id],
        source=SourceSpec(
            name='source', file=path, channels=list(range(info.channels))
        ),
        channels=info.channels,
        sample_rate=info.samplerate,
        frame_count=info.frames,
    )


def _user_config_directory() -> Path:
    if os.name == 'nt':
        return Path(os.environ.get('APPDATA', Path.home() / 'AppData/Roaming'))
    return Path(os.environ.get('XDG_CONFIG_HOME', Path.home() / '.config'))


AUDIO_SUFFIXES = {f'.{f}' for f in Format if f != Format.raw}
