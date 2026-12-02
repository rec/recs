from collections.abc import Callable
from pathlib import Path
from typing import cast

from pydantic import BaseModel
from reccy.entities import Musician

from recs.base.errors import ErrorRecord, RecsError
from recs.cfg import mic_mute, settings
from recs.cfg.cfg import Cfg
from recs.cfg.track import Track
from recs.cfg.track_names import SourceTrackNames
from recs.daemon import gui_protocol
from recs.daemon.instances import InstanceIdentity
from recs.musicians import SourceMusician

from ..recording import recording_session
from ..recording.session_record import Record
from . import (
    audio_forwarding,
    disk_space,
    disk_space_policy,
    recording_commands,
    recording_control_protocol,
    recording_track_config,
)
from .audio_source import MAX_SUBSCRIPTIONS
from .device_lifecycle import DeviceLifecycle
from .full_state import FullState
from .playback_control import PlaybackControl
from .recording_control_protocol import RecordingControlTarget


class RecordingRuntimeState(BaseModel):
    recording_paused: bool = False
    shutdown_started: bool = False

    def resume(self) -> None:
        self.recording_paused = False


class RecordingControl:
    @property
    def listening(self) -> bool:
        return not self.recording_paused and any(
            s.is_alive and s.running for s in self.devices.hardware.values()
        )

    @property
    def recording_tracks_count(self) -> int:
        if not self.cfg.general.writes_files or not self.devices.writing_enabled:
            return 0
        return sum(
            c.is_active
            for name, source in self.devices.sources.items()
            if source.is_alive
            and source.running
            and name not in self.devices.writing_suspended
            for c in self.state.state[name].values()
        )

    def __init__(
        self,
        cfg: Cfg,
        saved_tracks: dict[str, list[settings.TrackSettings]],
        track_names: SourceTrackNames,
        musicians: dict[str, Musician],
        channel_musicians: dict[str, SourceMusician],
        state: FullState,
        session: recording_session.RecordingSession,
        devices: DeviceLifecycle,
        disk: disk_space_policy.DiskSpacePolicy,
        write_entry: Callable[[Record], None],
        cfg_changed: Callable[[Cfg], None],
        rows: Callable[[], list[dict[str, object]]],
        error_records: Callable[[], list[ErrorRecord]],
        midi_status: Callable[[], list[dict[str, object]]],
        osc_status: Callable[[], list[dict[str, object]]],
        record_path: Callable[[], Path],
        receive_pending_updates: Callable[[], None],
        close_paused_record: Callable[[], None],
        reopen_paused_record: Callable[[], None],
        card_replace: Callable[[], gui_protocol.CardReplaceStarted],
        new_session: Callable[[], gui_protocol.NewSessionStarted],
        switch_project: Callable[[str | None], gui_protocol.ProjectSwitched],
        instance: InstanceIdentity,
        project_name: str | None,
    ) -> None:
        self.cfg = cfg
        self.saved_tracks = saved_tracks
        self.track_names = track_names
        self.musicians = musicians
        self.channel_musicians = channel_musicians
        self.state = state
        self.session = session
        self.devices = devices
        self.disk = disk
        self.write_entry = write_entry
        self.cfg_changed = cfg_changed
        self.rows = rows
        self.error_records = error_records
        self.midi_status = midi_status
        self.osc_status = osc_status
        self.record_path = record_path
        self.receive_pending_updates = receive_pending_updates
        self.close_paused_record = close_paused_record
        self.reopen_paused_record = reopen_paused_record
        self.card_replace_callback = card_replace
        self.new_session_callback = new_session
        self.switch_project_callback = switch_project
        self.instance = instance
        self.project_name = project_name
        self.calibrate: Callable[[gui_protocol.Calibrate], gui_protocol.Calibrated]
        self.playback: PlaybackControl | None = None
        self.runtime_state = RecordingRuntimeState()
        self.cfg_revision = 0
        self.protocol = recording_control_protocol.RecordingControlProtocol(
            cast(RecordingControlTarget, self)
        )

    @property
    def recording_paused(self) -> bool:
        return self.runtime_state.recording_paused

    @recording_paused.setter
    def recording_paused(self, value: bool) -> None:
        self.runtime_state.recording_paused = value

    @property
    def shutdown_started(self) -> bool:
        return self.runtime_state.shutdown_started

    @shutdown_started.setter
    def shutdown_started(self, value: bool) -> None:
        self.runtime_state.shutdown_started = value

    def mark(self, request: gui_protocol.Mark) -> gui_protocol.Marked:
        return recording_commands.mark(self, request)

    def new_session(self) -> gui_protocol.NewSessionStarted:
        return self.new_session_callback()

    def card_replace(self) -> gui_protocol.CardReplaceStarted:
        return self.card_replace_callback()

    def pause_recording(
        self, reason: str, disk: disk_space.Disk | None = None
    ) -> gui_protocol.RecordingState:
        return recording_commands.pause_recording(self, reason, disk)

    def set_playback(self, playback: PlaybackControl) -> None:
        self.playback = playback

    def play_session(
        self, request: gui_protocol.PlaySession
    ) -> gui_protocol.PlaybackState:
        return self._playback().play(request)

    def stop_playback(self) -> gui_protocol.PlaybackState:
        return self._playback().stop()

    def pause_playback(self) -> gui_protocol.PlaybackState:
        return self._playback().pause()

    def continue_playback(self) -> gui_protocol.PlaybackState:
        return self._playback().resume()

    def jump_playback(
        self, request: gui_protocol.JumpPlayback
    ) -> gui_protocol.PlaybackState:
        return self._playback().jump(request.seconds)

    def jump_session(
        self, request: gui_protocol.JumpSession
    ) -> gui_protocol.PlaybackState:
        return self._playback().jump_session(request.offset)

    def playback_state(self) -> gui_protocol.PlaybackState:
        return self._playback().state()

    def resume_recording(
        self, reason: str, disk: disk_space.Disk | None = None
    ) -> gui_protocol.RecordingState:
        return recording_commands.resume_recording(self, reason, disk)

    def reload_profiles(self) -> gui_protocol.ProfilesReloaded:
        return recording_commands.reload_profiles(self)

    def status_snapshot(self) -> gui_protocol.StatusSnapshot:
        return recording_commands.status_snapshot(self)

    def switch_project(
        self, request: gui_protocol.SwitchProject
    ) -> gui_protocol.ProjectSwitched:
        return self.switch_project_callback(request.project_name)

    def disk_status(self) -> gui_protocol.DiskStatus:
        return recording_commands.disk_status(self)

    def device_status(self) -> list[dict[str, object]]:
        return recording_commands.device_status(self)

    def recording_state(self) -> gui_protocol.RecordingState:
        return recording_commands.recording_state(self)

    def set_waveforms_enabled(self, enabled: bool) -> None:
        self.devices.set_waveforms_enabled(enabled)

    def subscribe_audio(
        self, request: gui_protocol.SubscribeAudio
    ) -> gui_protocol.AudioSubscribed:
        if not self.cfg.general.forward_audio:
            raise RecsError(
                'Audio forwarding is disabled; enable --forward-audio at startup'
            )
        if self.recording_paused or self.shutdown_started:
            raise RecsError(
                'Audio forwarding is unavailable while paused or shutting down'
            )
        source = self.devices.hardware.get(request.source)
        if source is None:
            raise RecsError(f'Unknown hardware source: {request.source}')
        saved_mute = mic_mute.load()
        if source.source.name == self.cfg.muted_device_name or (
            saved_mute is not None
            and saved_mute.is_muted
            and saved_mute.device_name == source.source.name
        ):
            raise RecsError('This microphone is muted')
        if (
            not source.is_alive
            or not source.running
            or source.name in self.devices.failed
            or not self.devices.capture_progressing(source)
        ):
            raise RecsError('The selected source is not delivering audio')
        if source.audio is None:
            raise RecsError(
                source.audio_error or 'Audio forwarding is unavailable for this capture'
            )
        if (
            sum(
                s.audio is not None and s.audio.active
                for s in self.devices.hardware.values()
            )
            >= MAX_SUBSCRIPTIONS
        ):
            raise RecsError('Audio forwarding subscription limit reached')
        return gui_protocol.AudioSubscribed(
            subscription=source.audio.subscribe(
                request.channels, self.instance.start_token
            ),
            instance=self.instance,
        )

    def unsubscribe_audio(
        self, request: gui_protocol.UnsubscribeAudio
    ) -> gui_protocol.AudioUnsubscribed:
        source = self.devices.hardware.get(request.source)
        return gui_protocol.AudioUnsubscribed(
            stopped=source is not None
            and source.audio is not None
            and source.audio.unsubscribe(request.subscription_id)
        )

    def audio_status(self) -> gui_protocol.AudioStatusResult:
        sources: list[dict[str, object]] = []
        for source in self.devices.hardware.values():
            status = (
                source.audio.status()
                if source.audio is not None
                else {
                    'source': source.name,
                    'state': 'disabled'
                    if not self.cfg.general.forward_audio
                    else 'unavailable',
                    'error': source.audio_error,
                }
            )
            if not source.is_alive or not source.running:
                status['state'] = 'stopped'
            status['recording_enabled'] = (
                self.cfg.general.writes_files
                and self.devices.writing_enabled
                and source.name not in self.devices.writing_suspended
                and bool(source.running)
            )
            status['muted'] = source.source.name == self.cfg.muted_device_name or (
                source.audio is not None
                and source.audio.counters[audio_forwarding.ERROR] == 4
            )
            sources.append(status)
        return gui_protocol.AudioStatusResult(
            enabled=self.cfg.general.forward_audio,
            paused=self.recording_paused,
            sources=sources,
        )

    def set_key_label(
        self, request: gui_protocol.SetKeyLabel
    ) -> gui_protocol.KeyLabelSet:
        return recording_track_config.set_key_label(self, request)

    def set_noise_floor(
        self, request: gui_protocol.SetNoiseFloor
    ) -> gui_protocol.NoiseFloorSet:
        return recording_track_config.set_noise_floor(self, request)

    def set_track_names(
        self, request: gui_protocol.SetTrackNames
    ) -> gui_protocol.TrackNames | gui_protocol.TrackNamesConflict:
        return recording_track_config.set_track_names(self, request)

    def set_tracks(self, request: gui_protocol.SetTracks) -> gui_protocol.TracksSet:
        return recording_track_config.set_tracks(self, request)

    def add_musician(
        self, request: gui_protocol.AddMusician
    ) -> gui_protocol.MusicianResult:
        return recording_track_config.add_musician(self, request)

    def list_musicians(self) -> gui_protocol.Musicians:
        return recording_track_config.list_musicians(self)

    def edit_musician(
        self, request: gui_protocol.EditMusician
    ) -> gui_protocol.MusicianResult:
        return recording_track_config.edit_musician(self, request)

    def delete_musician(
        self, request: gui_protocol.DeleteMusician
    ) -> gui_protocol.MusicianRemoved:
        return recording_track_config.delete_musician(self, request)

    def assign_musician(
        self, request: gui_protocol.AssignMusician
    ) -> gui_protocol.MusicianAssignment:
        return recording_track_config.assign_musician(self, request)

    def remove_musician(
        self, request: gui_protocol.RemoveMusician
    ) -> gui_protocol.MusicianAssignmentRemoved:
        return recording_track_config.remove_musician(self, request)

    def get_cfg(self, request: gui_protocol.GetCfg) -> gui_protocol.CfgValue:
        return recording_track_config.get_cfg(self, request)

    def set_cfg(self, request: gui_protocol.SetCfg) -> gui_protocol.CfgSet:
        return recording_track_config.set_cfg(self, request)

    def set_cfg_value(
        self, address: str, value: object, *, save: bool = True
    ) -> object:
        return recording_track_config.set_cfg_value(self, address, value, save=save)

    def save_settings(self) -> None:
        recording_track_config.save_settings(self)

    def track_for_channel(self, source_name: str, channel: int) -> Track:
        return recording_track_config.track_for_channel(self, source_name, channel)

    def _playback(self) -> PlaybackControl:
        if self.playback is None:
            raise RecsError('Playback is not available')
        return self.playback
