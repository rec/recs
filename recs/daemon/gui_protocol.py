from typing import Annotated, Literal

from pydantic import BaseModel, Field, TypeAdapter, field_validator
from reccy.entities import Musician
from reccy.protocol import ipc

from recs.base.audio_stream import AudioSubscription
from recs.base.errors import ErrorRecord
from recs.cfg.track_names import SourceTrackNames
from recs.musicians import MusicianAssignments, SourceMusician

from .instances import InstanceIdentity

VERSION = 12


class Hello(ipc.Hello):
    type: Literal['hello']
    version: int = VERSION

    @field_validator('role')
    @classmethod
    def validate_role(cls, role: str) -> str:
        if role not in ('daemon', 'gui'):
            raise ValueError('Role must be daemon or gui')
        return role


class RowsMessage(BaseModel):
    type: Literal['rows']
    rows: list[dict[str, object]]
    errors: list[ErrorRecord] = Field(default_factory=list)


class KeyPressed(BaseModel):
    type: Literal['key_pressed']
    key: str


class KeyReleased(BaseModel):
    type: Literal['key_released']
    key: str


class Calibrate(BaseModel):
    type: Literal['calibrate']
    channels: dict[str, list[int]] = Field(default_factory=dict)


class CardReplace(BaseModel):
    type: Literal['card_replace']


class Capabilities(BaseModel):
    type: Literal['capabilities']


class SubscribeAudio(BaseModel, frozen=True):
    type: Literal['subscribe_audio']
    source: str
    channels: list[Annotated[int, Field(gt=0, strict=True)]] = Field(
        min_length=1, max_length=2
    )


class UnsubscribeAudio(BaseModel, frozen=True):
    type: Literal['unsubscribe_audio']
    source: str
    subscription_id: str


class AudioStatusRequest(BaseModel, frozen=True):
    type: Literal['audio_status']


class AudioSubscribed(BaseModel, frozen=True):
    type: Literal['audio_subscribed'] = 'audio_subscribed'
    subscription: AudioSubscription
    instance: InstanceIdentity


class AudioUnsubscribed(BaseModel, frozen=True):
    type: Literal['audio_unsubscribed'] = 'audio_unsubscribed'
    stopped: bool


class AudioStatusResult(BaseModel, frozen=True):
    type: Literal['audio_status_result'] = 'audio_status_result'
    enabled: bool
    paused: bool
    sources: list[dict[str, object]]


class DiskStatusRequest(BaseModel):
    type: Literal['disk_status']


class GetCfg(BaseModel):
    type: Literal['get_cfg']
    address: str


class GetTrackNames(BaseModel):
    type: Literal['get_track_names']


class ListDevices(BaseModel):
    type: Literal['list_devices']


class MutableAttributes(BaseModel):
    type: Literal['mutable_attributes']


class NewSession(BaseModel):
    type: Literal['new_session']


class Mark(BaseModel):
    type: Literal['mark']
    label: str


class PauseRecording(BaseModel):
    type: Literal['pause_recording']


class PlaySession(BaseModel):
    type: Literal['play_session']
    session: int = Field(
        default=-1,
        strict=True,
        lt=0,
        description='Negative index: -1 is latest, -2 is previous.',
    )
    source: str | None = None
    channel: str | None = None
    output_channel: str | None = None


class StopPlayback(BaseModel):
    type: Literal['stop_playback']


class PausePlayback(BaseModel):
    type: Literal['pause_playback']


class ContinuePlayback(BaseModel):
    type: Literal['continue_playback']


class JumpPlayback(BaseModel):
    type: Literal['jump_playback']
    seconds: float = Field(strict=True)


class JumpSession(BaseModel):
    type: Literal['jump_session']
    offset: Literal[-1, 1]


class ReloadProfiles(BaseModel):
    type: Literal['reload_profiles']


class SwitchProject(BaseModel):
    type: Literal['switch_project']
    project_name: str | None = None


class ResumeRecording(BaseModel):
    type: Literal['resume_recording']


class SetCfg(BaseModel):
    type: Literal['set_cfg']
    address: str
    value: object


class SetKeyLabel(BaseModel):
    type: Literal['set_key_label']
    key: str
    label: str


class SetNoiseFloor(BaseModel):
    type: Literal['set_noise_floor']
    source: str
    channel: int
    noise_floor: float | None


class ChannelTrack(BaseModel):
    channels: list[int]
    name: str = ''


class SetTrackNames(BaseModel):
    type: Literal['set_track_names']
    track_names: SourceTrackNames
    expected_track_names: SourceTrackNames | None = None


class SetTracks(BaseModel):
    type: Literal['set_tracks']
    source: str
    tracks: list[ChannelTrack]


class AddMusician(BaseModel):
    type: Literal['add_musician']
    musician: Musician


class ListMusicians(BaseModel):
    type: Literal['list_musicians']


class EditMusician(BaseModel):
    type: Literal['edit_musician']
    name: str
    new_name: str | None = None
    other_names: list[str] | None = None
    public_keys: list[str] | None = None
    links: list[str] | None = None
    clear_other_names: bool = False
    clear_public_keys: bool = False
    clear_links: bool = False
    who: str | None = None
    instruments: list[str] | None = None


class DeleteMusician(BaseModel):
    type: Literal['delete_musician']
    name: str


class AssignMusician(BaseModel):
    type: Literal['assign_musician']
    name: str
    source: str
    channels: list[int]
    track_name: str | bool = True
    instrument: str | None = None


class RemoveMusician(BaseModel):
    type: Literal['remove_musician']
    name: str
    source: str | None = None
    channels: list[int] = Field(default_factory=list)


class StatusSnapshotRequest(BaseModel):
    type: Literal['status_snapshot']


class SubscribeWaveforms(BaseModel, frozen=True):
    type: Literal['subscribe_waveforms']


class UnsubscribeWaveforms(BaseModel, frozen=True):
    type: Literal['unsubscribe_waveforms']


class Calibrated(BaseModel):
    type: Literal['calibrated']
    measurements: dict[str, float]
    noise_floors: dict[str, dict[str, float]]


class CardReplaceStarted(BaseModel):
    type: Literal['card_replace_started']
    deadline: str
    old_mount: str
    old_uuid: str


class CapabilitiesResult(BaseModel):
    type: Literal['capabilities_result']
    commands: list[str]
    version: int
    instance: InstanceIdentity


class CfgSet(BaseModel):
    type: Literal['cfg_set']
    address: str
    value: object


class CfgValue(BaseModel):
    type: Literal['cfg_value']
    address: str
    value: object


class DiskStatus(BaseModel):
    type: Literal['disk_status_result']
    free_bytes: int
    path: str
    total_bytes: int
    used_bytes: int
    estimated_seconds_remaining: float | None = None
    alert_threshold: str | None = None
    alert_active: bool = False
    automatic_switch_armed: bool = False
    paused_for_disk_space: bool = False
    resume_disk: str | None = None


class Devices(BaseModel):
    type: Literal['devices']
    devices: list[dict[str, object]]


class KeyLabelSet(BaseModel):
    type: Literal['key_label_set']
    key: str
    label: str


class Marked(BaseModel):
    type: Literal['marked']
    label: str


class MutableAttributesResult(BaseModel):
    type: Literal['mutable_attributes_result']
    mutable_attributes: list[str]


class NoiseFloorSet(BaseModel):
    type: Literal['noise_floor_set']
    channel: int
    noise_floor: float | None
    source: str


class NewSessionStarted(BaseModel):
    type: Literal['new_session_started']
    session_id: str
    session_directory: str
    previous_record_path: str
    record_path: str


class ProfilesReloaded(BaseModel):
    type: Literal['profiles_reloaded']
    profiles_path: str


class ProjectSwitched(BaseModel):
    type: Literal['project_switched']
    project_name: str | None = None
    created: bool = False
    settings_path: str


class RecordingState(BaseModel):
    type: Literal['recording_state']
    paused: bool
    was_paused: bool | None = None


class PlaybackState(BaseModel):
    type: Literal['playback_state']
    state: Literal['waiting', 'playing', 'paused']
    session: int | None = None
    path: str | None = None
    source: str | None = None
    channel: str | None = None
    output_channel: str | None = None
    position_seconds: float | None = None
    duration_seconds: float | None = None


class ConfiguredInput(BaseModel, frozen=True):
    """Last resolved hardware for a configured input selector."""

    device: str
    source_key: str
    channels: list[int]


class StatusSnapshot(BaseModel):
    type: Literal['status_snapshot_result']
    devices: list[dict[str, object]]
    disk: dict[str, object]
    errors: list[ErrorRecord]
    record_path: str
    midi: list[dict[str, object]] = Field(default_factory=list)
    osc: list[dict[str, object]] = Field(default_factory=list)
    playback: dict[str, object] = Field(default_factory=dict)
    recording: dict[str, bool]
    recording_tracks_count: int
    rows: list[dict[str, object]]
    session_directory: str
    instance: InstanceIdentity
    configured_audio_inputs: dict[str, ConfiguredInput | None] = Field(
        default_factory=dict
    )
    discovery_complete: bool = False
    missing_audio_inputs: list[str] = Field(default_factory=list)
    channel_musicians: MusicianAssignments = Field(default_factory=dict)


class TrackNames(BaseModel):
    type: Literal['track_names']
    track_names: SourceTrackNames


class TrackNamesConflict(BaseModel):
    type: Literal['track_names_conflict']
    message: str


class TracksSet(BaseModel):
    type: Literal['tracks_set']
    source: str
    tracks: list[ChannelTrack]


class MusicianResult(BaseModel):
    type: Literal['musician']
    musician: Musician


class Musicians(BaseModel):
    type: Literal['musicians']
    musicians: dict[str, Musician]


class MusicianRemoved(BaseModel):
    type: Literal['musician_removed']
    name: str


class MusicianAssignment(BaseModel):
    type: Literal['musician_assignment']
    source: str
    assignment: SourceMusician


class MusicianAssignmentRemoved(BaseModel):
    type: Literal['musician_assignment_removed']
    source: str | None = None
    channels: list[int] = Field(default_factory=list)


class WaveformSubscription(BaseModel, frozen=True):
    type: Literal['waveform_subscription']
    active: bool
    bucket_milliseconds: int
    batch_milliseconds: int


class Shutdown(ipc.Shutdown):
    type: Literal['shutdown']


class Error(ipc.Error):
    type: Literal['error']
    message: str


Request = (
    SubscribeAudio
    | UnsubscribeAudio
    | AudioStatusRequest
    | AddMusician
    | AssignMusician
    | Calibrate
    | CardReplace
    | Capabilities
    | DeleteMusician
    | DiskStatusRequest
    | EditMusician
    | GetCfg
    | GetTrackNames
    | ListDevices
    | ListMusicians
    | Mark
    | MutableAttributes
    | NewSession
    | PauseRecording
    | PlaySession
    | StopPlayback
    | PausePlayback
    | ContinuePlayback
    | JumpPlayback
    | JumpSession
    | ReloadProfiles
    | RemoveMusician
    | ResumeRecording
    | SwitchProject
    | SetCfg
    | SetKeyLabel
    | SetNoiseFloor
    | SetTrackNames
    | SetTracks
    | StatusSnapshotRequest
)

Response = (
    AudioSubscribed
    | AudioUnsubscribed
    | AudioStatusResult
    | Calibrated
    | CardReplaceStarted
    | CapabilitiesResult
    | CfgSet
    | CfgValue
    | DiskStatus
    | Devices
    | KeyLabelSet
    | Marked
    | MusicianAssignment
    | MusicianAssignmentRemoved
    | MusicianRemoved
    | MusicianResult
    | Musicians
    | MutableAttributesResult
    | NewSessionStarted
    | NoiseFloorSet
    | ProfilesReloaded
    | ProjectSwitched
    | RecordingState
    | PlaybackState
    | StatusSnapshot
    | TrackNames
    | TrackNamesConflict
    | TracksSet
    | Error
)

WaveformRequest = SubscribeWaveforms | UnsubscribeWaveforms

Message = Hello | RowsMessage | KeyPressed | KeyReleased | Request | Response | Shutdown

MESSAGE = TypeAdapter(Message)


def parse_message(line: str) -> Message:
    return MESSAGE.validate_json(line)


API_COMMANDS = [
    'subscribe_audio',
    'unsubscribe_audio',
    'audio_status',
    'add_musician',
    'assign_musician',
    'calibrate',
    'card_replace',
    'capabilities',
    'delete_musician',
    'disk_status',
    'edit_musician',
    'get_cfg',
    'get_track_names',
    'list_devices',
    'list_musicians',
    'mutable_attributes',
    'new_session',
    'mark',
    'pause_recording',
    'play_session',
    'stop_playback',
    'pause_playback',
    'continue_playback',
    'jump_playback',
    'jump_session',
    'reload_profiles',
    'remove_musician',
    'resume_recording',
    'switch_project',
    'set_key_label',
    'set_noise_floor',
    'set_track_names',
    'set_tracks',
    'set_cfg',
    'shutdown',
    'status_snapshot',
    'subscribe_waveforms',
    'unsubscribe_waveforms',
]
