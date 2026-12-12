from typing import TYPE_CHECKING

from reccy.entities import Musician

from recs.base import times
from recs.base.errors import RecsError
from recs.cfg import settings
from recs.cfg.track import Track
from recs.cfg.track_names import SourceTrackNames, validate_track_names
from recs.daemon import gui_protocol
from recs.musicians import (
    SourceMusician,
    remove_assignment,
    rename_assignments,
    replace_assignment,
)

from ..recording.session_record import EventRecord, WarningRecord, timestamp_to_json
from .source_process import SourceProcess

if TYPE_CHECKING:
    from .recording_control import RecordingControl


def set_key_label(
    control: 'RecordingControl', request: gui_protocol.SetKeyLabel
) -> gui_protocol.KeyLabelSet:
    labels = control.cfg.keys.labels | {request.key: request.label}
    set_cfg_value(
        control,
        'keys.key_label',
        [f'{key}={label}' for key, label in labels.items()],
    )
    return gui_protocol.KeyLabelSet(
        type='key_label_set', key=request.key, label=request.label
    )


def set_noise_floor(
    control: 'RecordingControl', request: gui_protocol.SetNoiseFloor
) -> gui_protocol.NoiseFloorSet:
    track = track_for_channel(control, request.source, request.channel)
    floors = {
        source: dict(channels)
        for source, channels in control.cfg.recording.channel_noise_floors.items()
    }
    floors.setdefault(request.source, {})[track.name] = request.noise_floor
    set_cfg_value(control, 'recording.channel_noise_floors', floors)
    return gui_protocol.NoiseFloorSet(
        type='noise_floor_set',
        source=request.source,
        channel=request.channel,
        noise_floor=request.noise_floor,
    )


def set_track_names(
    control: 'RecordingControl', request: gui_protocol.SetTrackNames
) -> gui_protocol.TrackNames | gui_protocol.TrackNamesConflict:
    if (
        'expected_track_names' in request.model_fields_set
        and request.expected_track_names != control.track_names
    ):
        return gui_protocol.TrackNamesConflict(
            type='track_names_conflict',
            message='Track names changed since they were read',
        )
    try:
        track_names = validate_track_names(request.track_names)
    except ValueError as e:
        raise RecsError(str(e)) from None
    control.track_names = {
        source_key: dict(names) for source_key, names in track_names.items()
    }
    control.devices.set_track_names(control.track_names)
    control.state.set_track_names(control.track_names)
    control.write_entry(
        EventRecord(
            timestamp=timestamp_to_json(times.timestamp()),
            type='track_names_set',
            value=control.track_names,
        )
    )
    save_settings(control)
    return gui_protocol.TrackNames(type='track_names', track_names=control.track_names)


def set_tracks(
    control: 'RecordingControl', request: gui_protocol.SetTracks
) -> gui_protocol.TracksSet:
    source = control.devices.hardware.get(request.source)
    if source is None:
        raise RecsError(f'Unknown input device: {request.source}')
    tracks = updated_tracks(source, request.tracks)
    names = updated_track_names(control, request.source, request.tracks)
    floors = updated_track_noise_floors(control, source, request.tracks)
    if floors != control.cfg.recording.channel_noise_floors:
        set_cfg_value(control, 'recording.channel_noise_floors', floors, save=False)
    control.track_names = names
    source.set_tracks(tracks, names)
    control.saved_tracks[source.name] = [
        settings.TrackSettings(channels=list(track.channels)) for track in tracks
    ]
    control.write_entry(
        EventRecord(
            timestamp=timestamp_to_json(times.timestamp()),
            type='tracks_set',
            source=request.source,
            value=[track.model_dump() for track in request.tracks],
        )
    )
    save_settings(control)
    return gui_protocol.TracksSet(
        type='tracks_set', source=request.source, tracks=request.tracks
    )


def add_musician(
    control: 'RecordingControl', request: gui_protocol.AddMusician
) -> gui_protocol.MusicianResult:
    musician = request.musician
    if musician.name in control.musicians:
        raise RecsError(f'Musician already exists: {musician.name}')
    control.musicians[musician.name] = musician
    control.write_entry(
        EventRecord(
            timestamp=timestamp_to_json(times.timestamp()),
            type='musician_added',
            value=musician.model_dump(),
        )
    )
    save_settings(control, required=True)
    return gui_protocol.MusicianResult(type='musician', musician=musician)


def list_musicians(control: 'RecordingControl') -> gui_protocol.Musicians:
    return gui_protocol.Musicians(
        type='musicians', musicians=dict(sorted(control.musicians.items()))
    )


def edit_musician(
    control: 'RecordingControl', request: gui_protocol.EditMusician
) -> gui_protocol.MusicianResult:
    musician = control.musicians.get(request.name)
    if musician is None:
        raise RecsError(f'Unknown musician: {request.name}')
    _validate_musician_edit(request)
    values = musician.model_dump()
    for field, clear in (
        ('other_names', request.clear_other_names),
        ('public_keys', request.clear_public_keys),
        ('links', request.clear_links),
    ):
        value = getattr(request, field)
        if clear:
            values[field] = []
        elif value is not None:
            values[field] = value
    for field in ('who', 'instruments'):
        if (value := getattr(request, field)) is not None:
            values[field] = value
    if request.new_name is not None:
        values['name'] = request.new_name
    updated = Musician.model_validate(values)
    if updated.name != musician.name:
        if any(
            n != musician.name and n.casefold() == updated.name.casefold()
            for n in control.musicians
        ):
            raise RecsError(f'Musician already exists: {updated.name}')
        rename_musician_tracks(control, musician, updated)
        control.channel_musicians.update(
            rename_assignments(control.channel_musicians, {musician.name: updated.name})
        )
        del control.musicians[musician.name]
    control.musicians[updated.name] = updated
    control.write_entry(
        EventRecord(
            timestamp=timestamp_to_json(times.timestamp()),
            type='musician_edited',
            value=updated.model_dump(),
        )
    )
    save_settings(
        control,
        required=any(
            getattr(request, f) is not None for f in ('new_name', 'who', 'instruments')
        ),
    )
    return gui_protocol.MusicianResult(type='musician', musician=updated)


def delete_musician(
    control: 'RecordingControl', request: gui_protocol.DeleteMusician
) -> gui_protocol.MusicianRemoved:
    if request.name not in control.musicians:
        raise RecsError(f'Unknown musician: {request.name}')
    removed = [
        source
        for source, assignments in control.channel_musicians.items()
        if any(a.musician == request.name for a in assignments)
    ]
    for source in removed:
        _unassign(control, source, request.name, [])
    del control.musicians[request.name]
    control.write_entry(
        EventRecord(
            timestamp=timestamp_to_json(times.timestamp()),
            type='musician_deleted',
            value={'name': request.name, 'sources': removed},
        )
    )
    save_settings(control)
    return gui_protocol.MusicianRemoved(type='musician_removed', name=request.name)


def assign_musician(
    control: 'RecordingControl', request: gui_protocol.AssignMusician
) -> gui_protocol.MusicianAssignment:
    if request.name not in control.musicians:
        raise RecsError(f'Unknown musician: {request.name}')
    source = control.devices.hardware.get(request.source)
    if source is None:
        raise RecsError(f'Unknown input device: {request.source}')
    if not request.channels or request.channels != sorted(set(request.channels)):
        raise RecsError('Musician channels must be unique and ascending')
    if request.channels[0] <= 0 or request.channels[-1] > source.source.channels:
        raise RecsError(f'Invalid channel for device {request.source}')
    musician = control.musicians[request.name]
    instrument = request.instrument
    assignment = SourceMusician(
        musician=request.name,
        channels=request.channels,
        track_name=request.track_name,
        instrument=instrument,
    )
    if instrument is None:
        _set_musician_track_names(control, source, assignment)
    else:
        label = musician_track_label(musician, request.channels, instrument)
        control.track_names = updated_track_names(
            control,
            request.source,
            [gui_protocol.ChannelTrack(channels=request.channels, name=label)],
        )
        control.devices.set_track_names(control.track_names)
        control.state.set_track_names(control.track_names)
        if instrument and instrument not in musician.instruments:
            musician = musician.model_copy(
                update={'instruments': [*musician.instruments, instrument]}
            )
            control.musicians[musician.name] = musician
    replace_assignment(control.channel_musicians, request.source, assignment)
    control.write_entry(
        EventRecord(
            timestamp=timestamp_to_json(times.timestamp()),
            type='musician_assigned',
            source=request.source,
            value=assignment.model_dump(),
        )
    )
    save_settings(control, required=instrument is not None)
    return gui_protocol.MusicianAssignment(
        type='musician_assignment', source=request.source, assignment=assignment
    )


def musician_track_label(
    musician: Musician, channels: list[int], instrument: str
) -> str:
    parts = [track_name(channels), musician.display_name or musician.name]
    if instrument:
        parts.append(instrument)
    return ' · '.join(parts)


def rename_musician_tracks(
    control: 'RecordingControl', previous: Musician, updated: Musician
) -> None:
    names = {s: dict(n) for s, n in control.track_names.items()}
    old_display = previous.display_name or previous.name
    new_display = updated.display_name or updated.name
    for source, assignments in control.channel_musicians.items():
        existing = names.get(source, {})
        for assignment in assignments:
            if assignment.musician != previous.name or assignment.track_name is False:
                continue
            suffix = ''
            if assignment.instrument:
                suffix = f' · {assignment.instrument}'
            elif isinstance(assignment.track_name, str):
                name, separator, instrument = assignment.track_name.partition(' · ')
                if name != previous.name:
                    continue
                suffix = separator + instrument
            separator = ' · ' if assignment.instrument is not None else ' + '
            old_end = separator + old_display + suffix
            new_end = separator + new_display + suffix
            for label, channel in list(existing.items()):
                if channel not in assignment.channels or not label.endswith(old_end):
                    continue
                new_label = label.removesuffix(old_end) + new_end
                if new_label != label and new_label in existing:
                    raise RecsError(f'Duplicate track name: {new_label}')
                existing[new_label] = existing.pop(label)
    if names == control.track_names:
        return
    control.track_names = names
    control.devices.set_track_names(names)
    control.state.set_track_names(names)
    control.write_entry(
        EventRecord(
            timestamp=timestamp_to_json(times.timestamp()),
            type='track_names_set',
            value=names,
        )
    )


def remove_musician(
    control: 'RecordingControl', request: gui_protocol.RemoveMusician
) -> gui_protocol.MusicianAssignmentRemoved:
    if request.source is None:
        if request.channels:
            raise RecsError('Musician channels require a source')
        sources = [
            source
            for source, assignments in control.channel_musicians.items()
            if any(a.musician == request.name for a in assignments)
        ]
        if not sources:
            raise RecsError(f'Musician {request.name} has no channel assignments')
        for source in sources:
            _unassign(control, source, request.name, [])
            _record_musician_removal(control, request.name, source, [])
        save_settings(control)
        return gui_protocol.MusicianAssignmentRemoved(
            type='musician_assignment_removed'
        )
    assigned = {
        c
        for a in control.channel_musicians.get(request.source, [])
        if a.musician == request.name
        for c in a.channels
    }
    channels = request.channels or sorted(assigned)
    if not channels or not set(channels) <= assigned:
        raise RecsError(
            f'Musician {request.name} is not assigned to all requested channels'
        )
    _unassign(control, request.source, request.name, channels)
    _record_musician_removal(control, request.name, request.source, channels)
    save_settings(control)
    return gui_protocol.MusicianAssignmentRemoved(
        type='musician_assignment_removed', source=request.source, channels=channels
    )


def updated_tracks(
    source: SourceProcess,
    requested: list[gui_protocol.ChannelTrack],
) -> list[Track]:
    if not requested:
        raise RecsError('At least one track is required')
    channels: list[int] = []
    new_tracks: list[Track] = []
    for definition in requested:
        values = definition.channels
        if not values:
            raise RecsError('Tracks must be mono or stereo')
        track = Track(source.source, tuple(values))
        channels.extend(values)
        new_tracks.append(track)

    if len(channels) != len(set(channels)):
        raise RecsError('Tracks cannot share channels')
    selected = set(channels)
    for track in source.tracks:
        overlap = selected & set(track.channels)
        if overlap and overlap != set(track.channels):
            raise RecsError(f'All channels in {track} must be replaced together')
    remaining = [
        track for track in source.tracks if not (selected & set(track.channels))
    ]
    return sorted([*remaining, *new_tracks], key=lambda track: track.channels)


def updated_track_names(
    control: 'RecordingControl',
    source_key: str,
    requested: list[gui_protocol.ChannelTrack],
) -> SourceTrackNames:
    names = {
        source_key: dict(values) for source_key, values in control.track_names.items()
    }
    changed = {channel for track in requested for channel in track.channels}
    source_names = names.setdefault(source_key, {})
    for name, channel in list(source_names.items()):
        if channel in changed:
            del source_names[name]
    for track in requested:
        if not track.name:
            continue
        if track.name in source_names:
            raise RecsError(f'Duplicate track name: {track.name}')
        source_names[track.name] = track.channels[0]
    if not source_names:
        del names[source_key]
    try:
        return validate_track_names(names)
    except ValueError as e:
        raise RecsError(str(e)) from None


def _set_musician_track_names(
    control: 'RecordingControl', source: SourceProcess, assignment: SourceMusician
) -> None:
    if assignment.track_name is False:
        return
    suffix = (
        assignment.musician if assignment.track_name is True else assignment.track_name
    )
    requested = [
        gui_protocol.ChannelTrack(
            channels=list(track.channels), name=f'{track.name} + {suffix}'
        )
        for track in source.tracks
        if set(track.channels) <= set(assignment.channels)
    ]
    if not requested:
        return
    control.track_names = updated_track_names(control, source.name, requested)
    control.devices.set_track_names(control.track_names)
    control.state.set_track_names(control.track_names)


def updated_track_noise_floors(
    control: 'RecordingControl',
    source: SourceProcess,
    requested: list[gui_protocol.ChannelTrack],
) -> dict[str, dict[str, float | None]]:
    floors = {
        source_key: dict(values)
        for source_key, values in control.cfg.recording.channel_noise_floors.items()
    }
    source_floors = floors.setdefault(source.name, {})
    changed = {channel for track in requested for channel in track.channels}
    replaced = [track for track in source.tracks if changed & set(track.channels)]
    values = {track.name: source_floors.pop(track.name, None) for track in replaced}
    for definition in requested:
        matching = [
            value
            for track, value in values.items()
            if set(track_channels(track)) & set(definition.channels)
        ]
        if len(set(matching)) > 1:
            raise RecsError(
                'Cannot pair channels with different noise floors: '
                f'{definition.channels}'
            )
        if matching:
            source_floors[track_name(definition.channels)] = matching[0]
    if not source_floors:
        del floors[source.name]
    return floors


def get_cfg(
    control: 'RecordingControl', request: gui_protocol.GetCfg
) -> gui_protocol.CfgValue:
    try:
        value = control.cfg.get_attr(request.address)
    except ValueError as e:
        raise RecsError(str(e)) from None
    control.write_entry(
        EventRecord(
            timestamp=timestamp_to_json(times.timestamp()),
            type='cfg_get',
            address=request.address,
            value=value,
        )
    )
    return gui_protocol.CfgValue(type='cfg_value', address=request.address, value=value)


def set_cfg(
    control: 'RecordingControl', request: gui_protocol.SetCfg
) -> gui_protocol.CfgSet:
    value = set_cfg_value(control, request.address, request.value)
    return gui_protocol.CfgSet(type='cfg_set', address=request.address, value=value)


def set_cfg_value(
    control: 'RecordingControl', address: str, value: object, *, save: bool = True
) -> object:
    try:
        control.cfg = control.cfg.set_attr(address, value)
    except ValueError as e:
        raise RecsError(str(e)) from None
    value = control.cfg.get_attr(address)
    control.cfg_revision += 1
    revision = control.cfg_revision
    control.devices.set_cfg(control.cfg, revision=revision)
    control.cfg_changed(control.cfg)
    control.write_entry(
        EventRecord(
            timestamp=timestamp_to_json(times.timestamp()),
            type='cfg_set',
            address=address,
            value=value,
            cfg_revision=revision,
        )
    )
    if save:
        save_settings(control)
    return value


def save_settings(control: 'RecordingControl', *, required: bool = False) -> None:
    if control.cfg.save_settings:
        try:
            settings.save(
                control.cfg,
                control.track_names,
                control.saved_tracks,
                project_name=control.project_name,
                musicians=control.musicians,
                channel_musicians=control.channel_musicians,
            )
        except RecsError as e:
            control.write_entry(
                WarningRecord(
                    timestamp=timestamp_to_json(times.timestamp()),
                    message=str(e),
                )
            )
            if required:
                raise RecsError(
                    f'Musician change applied live but not saved: {e}'
                ) from e


def _validate_musician_edit(request: gui_protocol.EditMusician) -> None:
    for field, clear in (
        ('other_names', request.clear_other_names),
        ('public_keys', request.clear_public_keys),
        ('links', request.clear_links),
    ):
        if clear and getattr(request, field) is not None:
            raise RecsError(f'Cannot set and clear {field}')


def _unassign(
    control: 'RecordingControl', source: str, name: str, channels: list[int]
) -> None:
    labels = control.track_names.get(source, {})
    generated: set[tuple[str, int]] = set()
    for assignment in control.channel_musicians.get(source, []):
        if assignment.musician != name:
            continue
        assigned = set(assignment.channels)
        removed = assigned.intersection(channels) if channels else assigned
        if not removed:
            continue
        if assignment.instrument is not None:
            label = musician_track_label(
                control.musicians[name], assignment.channels, assignment.instrument
            )
            generated.add((label, assignment.channels[0]))
        elif assignment.track_name is True:
            for c in removed:
                generated.add((f'{c} + {name}', c))
                for first in (c - 1, c):
                    if {first, first + 1} <= assigned:
                        generated.add((f'{first}-{first + 1} + {name}', first))
    if generated.intersection(labels.items()):
        names = dict(control.track_names)
        names[source] = {k: v for k, v in labels.items() if (k, v) not in generated}
        if not names[source]:
            del names[source]
        control.track_names = names
        control.devices.set_track_names(names)
        control.state.set_track_names(names)
    remove_assignment(control.channel_musicians, source, name, channels)


def _record_musician_removal(
    control: 'RecordingControl', name: str, source: str, channels: list[int]
) -> None:
    control.write_entry(
        EventRecord(
            timestamp=timestamp_to_json(times.timestamp()),
            type='musician_removed_from_channels',
            source=source,
            value={'name': name, 'channels': channels},
        )
    )


def track_for_channel(
    control: 'RecordingControl', source_name: str, channel: int
) -> Track:
    source = control.devices.hardware.get(source_name)
    if source is None:
        raise RecsError(f'Unknown input device: {source_name}')
    if channel <= 0:
        raise RecsError('Channel must be positive')
    for track in source.tracks:
        if channel in track.channels:
            return track
    raise RecsError(f'Device {source_name} has no selected channel {channel}')


def track_channels(track_name: str) -> list[int]:
    return [int(channel) for channel in track_name.split('-') if channel]


def track_name(channels: list[int]) -> str:
    return '-'.join(str(channel) for channel in channels)
