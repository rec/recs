import shutil
from typing import TYPE_CHECKING

from recs.base import times
from recs.base.errors import RecsError
from recs.daemon import gui_protocol

from ..recording import recording_paths
from ..recording.session_record import EventRecord, timestamp_to_json
from . import disk_space

if TYPE_CHECKING:
    from .recording_control import RecordingControl


def mark(
    control: 'RecordingControl', request: gui_protocol.Mark
) -> gui_protocol.Marked:
    control.write_entry(
        EventRecord(
            timestamp=timestamp_to_json(times.timestamp()),
            type='mark',
            label=request.label,
            positions=[
                s.marker_position
                for _, s in sorted(control.devices.sources.items())
                if s.is_alive and s.writing_enabled and s.marker_position is not None
            ]
            or None
            if not control.recording_paused
            else None,
        )
    )
    return gui_protocol.Marked(type='marked', label=request.label)


def pause_recording(
    control: 'RecordingControl',
    reason: str,
    disk: disk_space.Disk | None = None,
) -> gui_protocol.RecordingState:
    if reason != 'playback' and control.playback is not None:
        control.playback.resume_after_playback = False
    if reason == 'pause_recording':
        control.disk.paused = False
    if control.recording_paused:
        control.close_paused_record()
        return recording_state(control, was_paused=True)
    control.recording_paused = True
    control.devices.stop_hardware()
    control.devices.join_hardware()
    control.receive_pending_updates()
    try:
        control.write_entry(
            EventRecord(
                timestamp=timestamp_to_json(times.timestamp()),
                type='recording_paused',
                label=reason,
                reason=reason,
                current_path=str(control.cfg.directory.output_directory),
                free_bytes=disk.free_bytes if disk else None,
            )
        )
    finally:
        control.close_paused_record()
    return recording_state(control, was_paused=False)


def resume_recording(
    control: 'RecordingControl',
    reason: str,
    disk: disk_space.Disk | None = None,
) -> gui_protocol.RecordingState:
    if control.playback is not None:
        if control.playback.runner is not None:
            control.playback.stop(resume=False)
    if control.recording_paused:
        control.reopen_paused_record()
    control.disk.paused = False
    control.runtime_state.resume()
    control.write_entry(
        EventRecord(
            timestamp=timestamp_to_json(times.timestamp()),
            type='recording_resumed',
            label=reason,
            reason=reason,
            path=str(control.cfg.directory.output_directory),
            free_bytes=disk.free_bytes if disk else None,
        )
    )
    return recording_state(control)


def reload_profiles(control: 'RecordingControl') -> gui_protocol.ProfilesReloaded:
    if not control.cfg.device.profiles.name:
        raise RecsError('Cannot reload profiles without --profiles')
    try:
        cfg = control.cfg.reload_device_profiles()
    except (OSError, ValueError) as error:
        raise RecsError(str(error)) from error
    control.cfg = cfg
    control.cfg_revision += 1
    control.devices.set_cfg(cfg, revision=control.cfg_revision)
    control.cfg_changed(cfg)
    control.write_entry(
        EventRecord(
            timestamp=timestamp_to_json(times.timestamp()),
            type='profiles_reloaded',
            path=str(cfg.device.profiles),
            cfg_revision=control.cfg_revision,
        )
    )
    return gui_protocol.ProfilesReloaded(
        type='profiles_reloaded', profiles_path=str(control.cfg.device.profiles)
    )


def status_snapshot(control: 'RecordingControl') -> gui_protocol.StatusSnapshot:
    record_path = control.record_path()
    rows = list(control.rows())
    for row in rows:
        if (
            isinstance(key := row.get('source_key'), str)
            and (source := control.devices.sources.get(key)) is not None
        ):
            row['capture_running'] = bool(
                source.is_alive
                and source.running
                and (
                    key not in control.devices.hardware
                    or key in control.devices.present
                )
            )
            row['writing_enabled'] = (
                control.cfg.general.writes_files
                and control.devices.writing_enabled
                and key not in control.devices.writing_suspended
            )
    return gui_protocol.StatusSnapshot(
        type='status_snapshot_result',
        disk=disk_status(control).model_dump(exclude={'type'}),
        devices=device_status(control),
        errors=control.error_records(),
        record_path=str(record_path),
        midi=control.midi_status(),
        osc=control.osc_status(),
        playback=control.playback_state().model_dump(exclude={'type'}),
        recording={
            **recording_state(control).model_dump(exclude={'type', 'was_paused'}),
            'listening': control.listening,
        },
        recording_tracks_count=control.recording_tracks_count,
        rows=rows,
        session_directory=str(record_path.parent),
        instance=control.instance,
        configured_audio_inputs=control.devices.configured_audio_inputs.copy(),
        discovery_complete=control.devices.discovery_complete,
        missing_audio_inputs=control.devices.missing_audio_inputs,
        channel_musicians=control.channel_musicians,
    )


def disk_status(control: 'RecordingControl') -> gui_protocol.DiskStatus:
    path = recording_paths.existing_parent(control.record_path()).resolve()
    usage = shutil.disk_usage(path)
    resume_disk = next(
        (
            disk.path
            for disk in control.disk.removable_disks()
            if disk.free_bytes >= control.disk.emergency_threshold(disk)
        ),
        None,
    )
    return gui_protocol.DiskStatus(
        type='disk_status_result',
        free_bytes=usage.free,
        path=str(path),
        total_bytes=usage.total,
        used_bytes=usage.used,
        estimated_seconds_remaining=(
            usage.free / control.disk.rate.bytes_per_second
            if control.disk.rate.bytes_per_second
            else None
        ),
        alert_threshold=control.disk.alert_threshold,
        alert_active=control.disk.first_alert,
        automatic_switch_armed=(
            control.disk.first_alert and control.cfg.recording.disk_auto_switch
        ),
        paused_for_disk_space=control.disk.paused,
        resume_disk=str(resume_disk) if resume_disk else None,
    )


def device_status(control: 'RecordingControl') -> list[dict[str, object]]:
    devices: list[dict[str, object]] = []
    for name, source in sorted(control.devices.sources.items()):
        device = source.source
        devices.append(
            {
                'channels': device.channels,
                'name': name,
                'display_name': device.name,
                'online': name in control.devices.present,
                'sample_rate': device.samplerate,
            }
        )
    return devices


def recording_state(
    control: 'RecordingControl', was_paused: bool | None = None
) -> gui_protocol.RecordingState:
    return gui_protocol.RecordingState(
        type='recording_state',
        paused=control.recording_paused,
        was_paused=was_paused,
    )
