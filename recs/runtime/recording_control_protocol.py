from collections.abc import Callable
from typing import Protocol

from reccy.errors import ReccyError
from reccy.protocol import rpc

from recs.base.errors import ErrorRecord, RecsError
from recs.cfg.cfg import Cfg
from recs.daemon import external_ipc, gui_ipc, gui_protocol
from recs.daemon.instances import InstanceIdentity


class ControlDisplay(Protocol):
    def take_control_requests(self) -> list[gui_ipc.ControlRequest]: ...


class RecordingControlTarget(Protocol):
    cfg: Cfg
    instance: InstanceIdentity
    shutdown_started: bool
    track_names: dict[str, dict[str, int]]

    @property
    def listening(self) -> bool: ...

    @property
    def recording_tracks_count(self) -> int: ...

    def subscribe_audio(
        self, request: gui_protocol.SubscribeAudio
    ) -> gui_protocol.AudioSubscribed: ...

    def unsubscribe_audio(
        self, request: gui_protocol.UnsubscribeAudio
    ) -> gui_protocol.AudioUnsubscribed: ...

    def audio_status(self) -> gui_protocol.AudioStatusResult: ...

    def calibrate(self, request: gui_protocol.Calibrate) -> gui_protocol.Calibrated: ...

    def add_musician(
        self, request: gui_protocol.AddMusician
    ) -> gui_protocol.MusicianResult: ...

    def list_musicians(self) -> gui_protocol.Musicians: ...

    def assign_musician(
        self, request: gui_protocol.AssignMusician
    ) -> gui_protocol.MusicianAssignment: ...

    def card_replace(self) -> gui_protocol.CardReplaceStarted: ...

    def device_status(self) -> list[dict[str, object]]: ...

    def delete_musician(
        self, request: gui_protocol.DeleteMusician
    ) -> gui_protocol.MusicianRemoved: ...

    def disk_status(self) -> gui_protocol.DiskStatus: ...

    def edit_musician(
        self, request: gui_protocol.EditMusician
    ) -> gui_protocol.MusicianResult: ...

    def get_cfg(self, request: gui_protocol.GetCfg) -> gui_protocol.CfgValue: ...

    def mark(self, request: gui_protocol.Mark) -> gui_protocol.Marked: ...

    def new_session(self) -> gui_protocol.NewSessionStarted: ...

    def pause_recording(self, reason: str) -> gui_protocol.RecordingState: ...

    def play_session(
        self, request: gui_protocol.PlaySession
    ) -> gui_protocol.PlaybackState: ...

    def stop_playback(self) -> gui_protocol.PlaybackState: ...

    def pause_playback(self) -> gui_protocol.PlaybackState: ...

    def continue_playback(self) -> gui_protocol.PlaybackState: ...

    def jump_playback(
        self, request: gui_protocol.JumpPlayback
    ) -> gui_protocol.PlaybackState: ...

    def jump_session(
        self, request: gui_protocol.JumpSession
    ) -> gui_protocol.PlaybackState: ...

    def reload_profiles(self) -> gui_protocol.ProfilesReloaded: ...

    def remove_musician(
        self, request: gui_protocol.RemoveMusician
    ) -> gui_protocol.MusicianAssignmentRemoved: ...

    def resume_recording(self, reason: str) -> gui_protocol.RecordingState: ...

    def set_cfg(self, request: gui_protocol.SetCfg) -> gui_protocol.CfgSet: ...

    def set_key_label(
        self, request: gui_protocol.SetKeyLabel
    ) -> gui_protocol.KeyLabelSet: ...

    def set_noise_floor(
        self, request: gui_protocol.SetNoiseFloor
    ) -> gui_protocol.NoiseFloorSet: ...

    def set_track_names(
        self, request: gui_protocol.SetTrackNames
    ) -> gui_protocol.TrackNames | gui_protocol.TrackNamesConflict: ...

    def set_tracks(self, request: gui_protocol.SetTracks) -> gui_protocol.TracksSet: ...

    def status_snapshot(self) -> gui_protocol.StatusSnapshot: ...

    def switch_project(
        self, request: gui_protocol.SwitchProject
    ) -> gui_protocol.ProjectSwitched: ...

    def set_waveforms_enabled(self, enabled: bool) -> None: ...


class RecordingControlProtocol:
    def __init__(self, control: RecordingControlTarget) -> None:
        self.control = control
        self._listening: bool | None = None
        self._recording_tracks_count: int | None = None

    def publish_listening(self, external: external_ipc.ExternalServer | None) -> None:
        if external is not None and self.control.listening != self._listening:
            self._listening = self.control.listening
            external.publish_event('listening_state', listening=self._listening)

    def publish_recording_tracks_count(
        self, external: external_ipc.ExternalServer
    ) -> None:
        count = self.control.recording_tracks_count
        if count != self._recording_tracks_count:
            self._recording_tracks_count = count
            external.publish_event('recording_tracks_count', count=count)

    def receive(
        self,
        live: ControlDisplay | None,
        external: external_ipc.ExternalServer | None,
        warning: Callable[[str], None],
        shutdown: Callable[[], None],
    ) -> None:
        if isinstance(live, gui_ipc.DaemonGuiServer):
            for error in live.take_protocol_errors():
                warning(f'Malformed GUI protocol message: {error}')
        requests = live.take_control_requests() if live is not None else []
        for request in requests:
            if not request.start():
                continue
            try:
                if isinstance(request.request, gui_protocol.SubscribeAudio):
                    raise RecsError(
                        'Audio subscriptions require the external control endpoint'
                    )
                response = self.handle(request.request)
            except (RecsError, ReccyError, OSError) as error:
                response = gui_protocol.Error(type='error', message=str(error))
            request.respond(response)
        if external is None:
            return
        for request in external.take_requests():
            if not request.start():
                continue
            try:
                parsed = external_ipc.recs_request(request.request)
                if isinstance(parsed, gui_protocol.Shutdown):
                    if not self.control.shutdown_started:
                        self.control.shutdown_started = True
                        shutdown()
                    response = gui_protocol.RecordingState(
                        type='recording_state', paused=False
                    )
                elif isinstance(parsed, gui_protocol.WaveformRequest):
                    active = isinstance(parsed, gui_protocol.SubscribeWaveforms)
                    response = external.set_waveform_subscription(
                        active, self.control.cfg
                    )
                    self.control.set_waveforms_enabled(active)
                else:
                    response = self.handle(parsed)
            except (
                RecsError,
                ReccyError,
                OSError,
                AssertionError,
                ImportError,
                AttributeError,
                LookupError,
                TypeError,
                ValueError,
                RuntimeError,
                ArithmeticError,
            ) as error:
                warning(f'External Recs protocol error: {error}')
                if isinstance(error, RecsError):
                    result = rpc.error_response(ReccyError(str(error)))
                else:
                    result = rpc.error_response(error)
                external.respond(request, result)
                continue
            external.respond(request, external_ipc.response(request.request, response))

    def publish(
        self,
        external: external_ipc.ExternalServer | None,
        rows: list[dict[str, object]],
        errors: list[ErrorRecord],
    ) -> None:
        if external is not None:
            external.publish_rows(rows, errors)

    def handle(self, request: gui_protocol.Request) -> gui_protocol.Response:
        if isinstance(request, gui_protocol.SubscribeAudio):
            return self.control.subscribe_audio(request)
        if isinstance(request, gui_protocol.UnsubscribeAudio):
            return self.control.unsubscribe_audio(request)
        if isinstance(request, gui_protocol.AudioStatusRequest):
            return self.control.audio_status()
        if isinstance(request, gui_protocol.AddMusician):
            return self.control.add_musician(request)
        if isinstance(request, gui_protocol.AssignMusician):
            return self.control.assign_musician(request)
        if isinstance(request, gui_protocol.Calibrate):
            return self.control.calibrate(request)
        if isinstance(request, gui_protocol.CardReplace):
            return self.control.card_replace()
        if isinstance(request, gui_protocol.Capabilities):
            return gui_protocol.CapabilitiesResult(
                type='capabilities_result',
                commands=gui_protocol.API_COMMANDS,
                version=gui_protocol.VERSION,
                instance=self.control.instance,
            )
        if isinstance(request, gui_protocol.DeleteMusician):
            return self.control.delete_musician(request)
        if isinstance(request, gui_protocol.DiskStatusRequest):
            return self.control.disk_status()
        if isinstance(request, gui_protocol.EditMusician):
            return self.control.edit_musician(request)
        if isinstance(request, gui_protocol.GetCfg):
            return self.control.get_cfg(request)
        if isinstance(request, gui_protocol.GetTrackNames):
            return gui_protocol.TrackNames(
                type='track_names', track_names=self.control.track_names
            )
        if isinstance(request, gui_protocol.ListDevices):
            return gui_protocol.Devices(
                type='devices', devices=self.control.device_status()
            )
        if isinstance(request, gui_protocol.ListMusicians):
            return self.control.list_musicians()
        if isinstance(request, gui_protocol.MutableAttributes):
            return gui_protocol.MutableAttributesResult(
                type='mutable_attributes_result',
                mutable_attributes=sorted(self.control.cfg.mutable_attributes),
            )
        if isinstance(request, gui_protocol.Mark):
            return self.control.mark(request)
        if isinstance(request, gui_protocol.NewSession):
            return self.control.new_session()
        if isinstance(request, gui_protocol.PauseRecording):
            return self.control.pause_recording('pause_recording')
        if isinstance(request, gui_protocol.PlaySession):
            return self.control.play_session(request)
        if isinstance(request, gui_protocol.StopPlayback):
            return self.control.stop_playback()
        if isinstance(request, gui_protocol.PausePlayback):
            return self.control.pause_playback()
        if isinstance(request, gui_protocol.ContinuePlayback):
            return self.control.continue_playback()
        if isinstance(request, gui_protocol.JumpPlayback):
            return self.control.jump_playback(request)
        if isinstance(request, gui_protocol.JumpSession):
            return self.control.jump_session(request)
        if isinstance(request, gui_protocol.ReloadProfiles):
            return self.control.reload_profiles()
        if isinstance(request, gui_protocol.RemoveMusician):
            return self.control.remove_musician(request)
        if isinstance(request, gui_protocol.ResumeRecording):
            return self.control.resume_recording('resume_recording')
        if isinstance(request, gui_protocol.SetCfg):
            return self.control.set_cfg(request)
        if isinstance(request, gui_protocol.SetKeyLabel):
            return self.control.set_key_label(request)
        if isinstance(request, gui_protocol.SetNoiseFloor):
            return self.control.set_noise_floor(request)
        if isinstance(request, gui_protocol.SetTrackNames):
            return self.control.set_track_names(request)
        if isinstance(request, gui_protocol.SetTracks):
            return self.control.set_tracks(request)
        if isinstance(request, gui_protocol.StatusSnapshotRequest):
            return self.control.status_snapshot()
        if isinstance(request, gui_protocol.SwitchProject):
            return self.control.switch_project(request)
        raise RecsError(f'Unsupported request: {request.type}')
