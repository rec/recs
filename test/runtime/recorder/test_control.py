from pathlib import Path

import pytest
from reccy.entities import Musician
from reccy.protocol import rpc

from recs.base.errors import RecsError
from recs.base.state import ChannelState
from recs.cfg import projects, settings
from recs.cfg.cfg import Cfg
from recs.cfg.track import Track
from recs.daemon import external_ipc, gui_protocol
from recs.musicians import SourceMusician
from recs.osc.config import Node
from recs.osc.recorder import OscNodeRecorder
from recs.recording import recording_paths
from recs.recording.session_record import EventRecord, MarkerPosition, read
from recs.runtime import (
    disk_space_controller,
    recorder,
    recording_track_config,
)
from recs.runtime.recorder import Recorder
from recs.runtime.source_messages import SourceUpdate
from test.conftest import DEVICES
from test.runtime.recorder.fakes import (
    DiskUsage,
    FakeControlDisplay,
    FakeControlRequest,
    FakePoller,
    FakeSourceProcess,
    _raise_recs_error,
    read_jsonl,
    record_path,
)


def test_project_claim_precedes_load_and_is_released_on_error(
    monkeypatch: pytest.MonkeyPatch, mock_devices: None, tmp_path: Path
) -> None:
    rec = _switchable_recorder(monkeypatch, tmp_path)
    held: list[str] = []

    def claim(path: str, identity: object) -> str:
        if path in held:
            raise ValueError('already held')
        held.append(path)
        return path

    def load(name: str) -> None:
        assert len(held) == 1
        with pytest.raises(RecsError, match='already held'):
            rec._switch_project(name)
        raise OSError('load failed')

    monkeypatch.setattr(recorder.instances, 'claim_settings', claim)
    monkeypatch.setattr(recorder.instances, 'release_settings', held.remove)
    monkeypatch.setattr(rec, '_load_project_workspace', load)
    with pytest.raises(OSError, match='load failed'):
        rec._switch_project('show')
    assert not held


def test_recorder_rejects_an_active_settings_writer(
    monkeypatch: pytest.MonkeyPatch,
    mock_devices: None,
) -> None:
    monkeypatch.setattr(recorder, 'SourceProcess', FakeSourceProcess)
    rec = Recorder(Cfg(save_settings=True, silent=True))
    writer = recorder.instances.InstanceDescriptor(
        identity=recorder.instances.InstanceIdentity(
            pid=999,
            start_token='writer',
            started_at=1,
            role='local',
        ),
        control_endpoint=str(Path.home() / 'writer.sock'),
        event_endpoint=str(Path.home() / 'writer-events.sock'),
        protocol_version=11,
        settings_path=rec.settings_path,
    )
    monkeypatch.setattr(
        recorder.instances,
        'claim_settings',
        lambda path, identity: _raise_recs_error(
            f'Recs PID {writer.identity.pid} is already saving {path}'
        ),
    )

    with pytest.raises(RecsError, match='Recs PID 999 is already saving'):
        rec.start()


def test_external_control_requests_use_recorder_handler(
    monkeypatch: pytest.MonkeyPatch,
    mock_devices: None,
) -> None:
    class External:
        def __init__(self) -> None:
            self.requests = [
                external_ipc.ControlRequest(rpc.Request(command='mutable_attributes'))
            ]
            self.responses: list[rpc.Result] = []

        def take_requests(self) -> list[external_ipc.ControlRequest]:
            return self.requests

        def respond(
            self, request: external_ipc.ControlRequest, response: rpc.Result
        ) -> None:
            self.responses.append(response)

    monkeypatch.setattr(recorder, 'SourceProcess', FakeSourceProcess)
    rec = Recorder(Cfg(silent=True))
    external = External()
    rec.external = external

    rec._receive_control_requests()

    assert external.responses == [
        {
            'type': 'mutable_attributes_result',
            'mutable_attributes': sorted(rec.cfg.mutable_attributes),
        }
    ]


def test_external_waveform_subscription_enables_source_updates(
    monkeypatch: pytest.MonkeyPatch,
    mock_devices: None,
) -> None:
    class External:
        def __init__(self) -> None:
            self.requests = [
                external_ipc.ControlRequest(rpc.Request(command='subscribe_waveforms'))
            ]
            self.responses: list[rpc.Result] = []
            self.subscription_changes: list[bool] = []

        def take_requests(self) -> list[external_ipc.ControlRequest]:
            return self.requests

        def set_waveform_subscription(
            self, active: bool, cfg: Cfg
        ) -> gui_protocol.WaveformSubscription:
            self.subscription_changes.append(active)
            return gui_protocol.WaveformSubscription(
                type='waveform_subscription',
                active=active,
                bucket_milliseconds=cfg.console.waveform_bucket_milliseconds,
                batch_milliseconds=cfg.console.waveform_batch_milliseconds,
            )

        def respond(
            self, request: external_ipc.ControlRequest, response: rpc.Result
        ) -> None:
            self.responses.append(response)

    monkeypatch.setattr(recorder, 'SourceProcess', FakeSourceProcess)
    rec = Recorder(Cfg(silent=True))
    external = External()
    rec.external = external

    rec._receive_control_requests()
    external.requests = [
        external_ipc.ControlRequest(rpc.Request(command='unsubscribe_waveforms'))
    ]
    rec._receive_control_requests()

    assert external.subscription_changes == [True, False]
    assert not rec._devices.waveforms_enabled
    assert external.responses == [
        {
            'type': 'waveform_subscription',
            'active': True,
            'bucket_milliseconds': 20,
            'batch_milliseconds': 100,
        },
        {
            'type': 'waveform_subscription',
            'active': False,
            'bucket_milliseconds': 20,
            'batch_milliseconds': 100,
        },
    ]


def test_calibrate_control_request_sets_channel_noise_floor(
    monkeypatch: pytest.MonkeyPatch,
    mock_devices: None,
) -> None:
    monkeypatch.setattr(recorder, 'DevicePoller', FakePoller)
    monkeypatch.setattr(recorder, 'SourceProcess', FakeSourceProcess)
    rec = Recorder(
        Cfg(
            include=['Mic'],
            channel_noise_floors={'Mic': {'2': 37}},
            preview_headroom=9,
            silent=True,
        )
    )
    rec._devices.hardware['Mic'].start()
    request = FakeControlRequest(
        gui_protocol.Calibrate(type='calibrate', channels={'mic': [1]})
    )
    rec.live = FakeControlDisplay([request])

    rec._receive_control_requests()

    assert all(source.cfg is rec.cfg for source in rec._devices.sources.values())
    assert rec.cfg.recording.channel_noise_floors == {'Mic': {'1': 15.0, '2': 37}}
    assert request.responses == [
        gui_protocol.Calibrated(
            type='calibrated',
            measurements={'Mic - 1': 6.0},
            noise_floors={'Mic': {'1': 15.0}},
        )
    ]


def test_calibrate_control_request_requires_online_channels(
    monkeypatch: pytest.MonkeyPatch,
    mock_devices: None,
) -> None:
    monkeypatch.setattr(recorder, 'DevicePoller', FakePoller)
    monkeypatch.setattr(recorder, 'SourceProcess', FakeSourceProcess)
    rec = Recorder(Cfg(include=['Mic'], silent=True))
    request = FakeControlRequest()
    rec.live = FakeControlDisplay([request])

    rec._receive_control_requests()

    assert request.responses == [
        gui_protocol.Error(
            type='error', message='No online audio channels to calibrate'
        )
    ]


def test_calibration_selects_both_stereo_channels(
    monkeypatch: pytest.MonkeyPatch,
    mock_devices: None,
) -> None:
    monkeypatch.setattr(recorder, 'DevicePoller', FakePoller)
    monkeypatch.setattr(recorder, 'SourceProcess', FakeSourceProcess)
    rec = Recorder(Cfg(include=['Ext'], silent=True))
    rec._devices.hardware['Ext'].start()

    assert rec._calibration._tracks({'': [1]}) == {'Ext': ['1-2']}


def test_calibration_rejects_an_ambiguous_source_selector(
    monkeypatch: pytest.MonkeyPatch,
    mock_devices: None,
) -> None:
    monkeypatch.setattr(recorder, 'DevicePoller', FakePoller)
    monkeypatch.setattr(recorder, 'SourceProcess', FakeSourceProcess)
    rec = Recorder(Cfg(include=['Ext'], silent=True))
    rec._calibration.hardware['Extra'] = rec._calibration.hardware['Ext']

    with pytest.raises(RecsError, match='matches multiple devices'):
        rec._calibration._tracks({'e': [1]})

    with pytest.raises(RecsError, match='matches multiple devices'):
        rec._calibration._tracks({'': [1]})


def test_recorder_saves_and_restores_track_settings(
    monkeypatch: pytest.MonkeyPatch,
    mock_devices: None,
    tmp_path: Path,
) -> None:
    path = tmp_path / 'settings.json'
    monkeypatch.setattr(settings, 'settings_path', lambda: path)
    monkeypatch.setattr(recorder, 'DevicePoller', FakePoller)
    monkeypatch.setattr(recorder, 'SourceProcess', FakeSourceProcess)
    rec = Recorder(Cfg(include=['Ext'], save_settings=True, silent=True))
    request = gui_protocol.SetTracks(
        type='set_tracks',
        source='Ext',
        tracks=[
            gui_protocol.ChannelTrack(channels=[1], name='VL'),
            gui_protocol.ChannelTrack(channels=[2]),
        ],
    )

    rec._control.set_tracks(request)
    loaded = settings.load(Cfg(include=['Ext'], save_settings=True, silent=True))
    restored = Recorder(loaded.cfg, loaded)

    assert [track.name for track in restored._devices.sources['Ext'].tracks] == [
        '1',
        '2',
        '3',
    ]
    assert restored._control.track_names == {'Ext': {'VL': 1}}


def test_control_request_saves_output_directory_root(
    monkeypatch: pytest.MonkeyPatch,
    mock_devices: None,
    tmp_path: Path,
) -> None:
    settings_path = tmp_path / 'settings.json'
    output_directory = tmp_path / 'recs' / 'audio'
    monkeypatch.setattr(settings, 'settings_path', lambda: settings_path)
    monkeypatch.setattr(recorder, 'DevicePoller', FakePoller)
    monkeypatch.setattr(recorder, 'SourceProcess', FakeSourceProcess)
    rec = Recorder(Cfg(include=['Mic'], save_settings=True, silent=True))

    rec._control.set_cfg(
        gui_protocol.SetCfg(
            type='set_cfg',
            address='directory.output_directory',
            value=str(output_directory),
        )
    )
    loaded = settings.load(Cfg(include=['Mic'], save_settings=True, silent=True))

    assert rec.cfg.directory.output_directory == str(output_directory)
    assert rec.session_directory.parents[4] == output_directory
    assert loaded.cfg.directory.output_directory == str(output_directory)


def test_project_switches_keep_independent_workspaces(
    monkeypatch: pytest.MonkeyPatch,
    mock_devices: None,
    tmp_path: Path,
) -> None:
    default_path = tmp_path / 'settings.json'
    project_settings = tmp_path / 'project-settings'
    monkeypatch.setattr(settings, 'settings_path', lambda: default_path)
    monkeypatch.setattr(
        settings,
        'project_settings_path',
        lambda name: project_settings / f'{name}.json',
    )
    monkeypatch.setattr(projects, 'projects_directory', lambda: tmp_path / 'projects')
    monkeypatch.setattr(
        recorder.instances, 'claim_settings', lambda path, identity: None
    )
    monkeypatch.setattr(recorder.instances, 'release_settings', lambda claim: None)
    monkeypatch.setattr(recorder.instances, 'publish', lambda descriptor: None)
    monkeypatch.setattr(recorder, 'DevicePoller', FakePoller)
    monkeypatch.setattr(recorder, 'SourceProcess', FakeSourceProcess)
    default_cfg = Cfg(
        include=['Ext'],
        output_directory=str(tmp_path / 'recordings'),
        save_settings=True,
        silent=True,
    ).set_attr('recording.noise_floor', 41)
    settings.save(default_cfg, {}, {})
    projects.save(
        projects.RecordingProject(
            name='show',
            cfg=default_cfg.set_attr('recording.noise_floor', 70),
            track_names={'Ext': {'Keys': 1}},
        ),
    )
    settings.save(
        default_cfg.set_attr('recording.noise_floor', 42),
        {'Ext': {'Keys': 1}},
        {},
        project_name='show',
    )
    rec = Recorder(default_cfg, settings.load(default_cfg))
    rec._start_record()
    previous_record = rec._record_path()
    assert previous_record.is_relative_to(tmp_path / 'recordings/-default-')
    assert read(previous_record).project_name == '-default-'

    switched = rec._control.switch_project(
        gui_protocol.SwitchProject(type='switch_project', project_name='show')
    )
    rec._control.set_cfg(
        gui_protocol.SetCfg(type='set_cfg', address='recording.noise_floor', value=43)
    )

    assert switched.project_name == 'show'
    assert not switched.created
    assert rec._control.project_name == 'show'
    assert rec.instance.project_name == 'show'
    assert rec._control.cfg.recording.noise_floor == 43
    assert rec.session_directory.is_relative_to(tmp_path / 'recordings/show')
    assert read(rec._record_path()).project_name == 'show'
    assert read(previous_record).ended_at is not None
    assert settings.load(default_cfg).cfg.recording.noise_floor == 41
    assert (
        settings.load(default_cfg, project_name='show').cfg.recording.noise_floor == 43
    )

    created = rec._control.switch_project(
        gui_protocol.SwitchProject(type='switch_project', project_name='new-show')
    )
    restored = rec._control.switch_project(
        gui_protocol.SwitchProject(type='switch_project')
    )

    assert created.created
    assert projects.project_path('new-show').exists()
    assert restored.project_name is None
    assert rec._control.cfg.recording.noise_floor == 41


def test_project_switch_restores_workspace_before_session_transition(
    monkeypatch: pytest.MonkeyPatch,
    mock_devices: None,
    tmp_path: Path,
) -> None:
    rec = _switchable_recorder(monkeypatch, tmp_path)
    old_cfg = rec._control.cfg
    old_path = rec.settings_path
    old_directory = rec.session_directory
    apply = rec._apply_project_workspace

    def fail_after_apply(loaded: settings.LoadedSettings) -> None:
        apply(loaded)
        if loaded.project_name == 'show':
            raise OSError('cannot apply source layout')

    monkeypatch.setattr(rec, '_apply_project_workspace', fail_after_apply)

    with pytest.raises(RecsError, match='previous project restored'):
        rec._switch_project('show')

    assert rec._control.cfg == old_cfg
    assert rec._control.project_name is None
    assert rec._control.track_names == {}
    assert rec.instance.project_name is None
    assert rec.settings_path == old_path
    assert rec.session_directory == old_directory


def test_project_switch_stops_after_irreversible_session_failure(
    monkeypatch: pytest.MonkeyPatch,
    mock_devices: None,
    tmp_path: Path,
) -> None:
    rec = _switchable_recorder(monkeypatch, tmp_path)
    rec._start_record()
    rec.running = True
    previous_path = rec.session.record_writer.path

    def fail_after_close() -> gui_protocol.NewSessionStarted:
        rec._finish_record()
        raise OSError('cannot open new session')

    monkeypatch.setattr(rec, '_new_session', fail_after_close)

    with pytest.raises(RecsError, match='recording stopped'):
        rec._switch_project('show')

    assert not rec.running
    assert rec.session.record_writer is None
    assert previous_path.exists()


def test_project_switch_stops_if_workspace_cannot_be_restored(
    monkeypatch: pytest.MonkeyPatch,
    mock_devices: None,
    tmp_path: Path,
) -> None:
    rec = _switchable_recorder(monkeypatch, tmp_path)
    rec.running = True

    def fail_apply(loaded: settings.LoadedSettings) -> None:
        raise OSError('source unavailable')

    monkeypatch.setattr(rec, '_apply_project_workspace', fail_apply)

    with pytest.raises(RecsError, match='recording stopped'):
        rec._switch_project('show')

    assert not rec.running


def test_project_switch_stops_if_instance_publication_fails(
    monkeypatch: pytest.MonkeyPatch,
    mock_devices: None,
    tmp_path: Path,
) -> None:
    rec = _switchable_recorder(monkeypatch, tmp_path)
    rec._start_record()
    rec.running = True

    def fail_publication(descriptor: object) -> None:
        raise OSError('instance disk unavailable')

    monkeypatch.setattr(recorder.instances, 'publish', fail_publication)

    with pytest.raises(RecsError, match='recording stopped'):
        rec._switch_project('show')

    assert not rec.running
    assert rec.session.record_writer is not None
    assert rec.session.record_writer.path.is_relative_to(tmp_path / 'recordings/show')
    rec._finish_record()


def test_project_switch_restores_unrecorded_workspace_after_publication_failure(
    monkeypatch: pytest.MonkeyPatch,
    mock_devices: None,
    tmp_path: Path,
) -> None:
    rec = _switchable_recorder(monkeypatch, tmp_path)
    rec.running = True
    original_cfg = rec._control.cfg
    publishes = 0

    def publish(descriptor: object) -> None:
        nonlocal publishes
        publishes += 1
        if publishes == 1:
            raise OSError('instance disk unavailable')

    monkeypatch.setattr(recorder.instances, 'publish', publish)

    with pytest.raises(RecsError, match='previous project restored'):
        rec._switch_project('show')

    assert publishes == 2
    assert rec.running
    assert rec._control.cfg == original_cfg
    assert rec._control.project_name is None
    assert rec.instance.project_name is None


def _switchable_recorder(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Recorder:
    monkeypatch.setattr(recorder, 'DevicePoller', FakePoller)
    monkeypatch.setattr(recorder, 'SourceProcess', FakeSourceProcess)
    monkeypatch.setattr(recorder.settings, 'save', lambda *args, **kwargs: None)
    monkeypatch.setattr(
        recorder.instances, 'claim_settings', lambda path, identity: None
    )
    monkeypatch.setattr(recorder.instances, 'release_settings', lambda claim: None)
    monkeypatch.setattr(recorder.instances, 'publish', lambda descriptor: None)
    cfg = Cfg(
        include=['Mic'],
        output_directory=str(tmp_path / 'recordings'),
        save_settings=True,
        silent=True,
    )
    rec = Recorder(cfg)
    loaded = settings.LoadedSettings(
        cfg=cfg.set_attr('recording.noise_floor', 70),
        track_names={'Mic': {'Vocal': 1}},
        project_name='show',
    )
    monkeypatch.setattr(rec, '_load_project_workspace', lambda name: (loaded, False))
    return rec


def test_track_layout_updates_state_on_next_source_update(
    monkeypatch: pytest.MonkeyPatch,
    mock_devices: None,
) -> None:
    monkeypatch.setattr(recorder, 'DevicePoller', FakePoller)
    monkeypatch.setattr(recorder, 'SourceProcess', FakeSourceProcess)
    rec = Recorder(Cfg(include=['Ext'], silent=True))
    source = rec._devices.sources['Ext']
    rec._control.track_names = {'Ext': {'VL': 1}}
    source.set_tracks(
        [
            Track(source.source, '1'),
            Track(source.source, '2'),
            Track(source.source, '3'),
        ],
        rec._control.track_names,
    )

    rec._receive_update(
        SourceUpdate(
            channels={'1': ChannelState(), '2': ChannelState(), '3': ChannelState()},
            files=[],
            frames=0,
            source_name='Ext',
            track_layout=['1', '2', '3'],
        )
    )

    assert set(rec.state.state['Ext']) == {'1', '2', '3'}
    assert rec.state.track_names['Ext', '1'] == 'VL'


def test_control_request_reports_capabilities(
    monkeypatch: pytest.MonkeyPatch,
    mock_devices: None,
) -> None:
    monkeypatch.setattr(recorder, 'DevicePoller', FakePoller)
    monkeypatch.setattr(recorder, 'SourceProcess', FakeSourceProcess)
    rec = Recorder(Cfg(include=['Mic'], silent=True))
    request = FakeControlRequest(gui_protocol.Capabilities(type='capabilities'))
    rec.live = FakeControlDisplay([request])

    rec._receive_control_requests()

    response = request.responses[0]
    assert isinstance(response, gui_protocol.CapabilitiesResult)
    assert response.version == 12
    assert response.instance == rec.instance
    assert 'status_snapshot' in response.commands
    assert 'subscribe_waveforms' in response.commands
    assert 'unsubscribe_waveforms' in response.commands
    assert 'new_session' in response.commands
    assert 'shutdown' in response.commands
    assert 'add_musician' in response.commands
    assert 'list_musicians' in response.commands
    assert 'edit_musician' in response.commands
    assert 'delete_musician' in response.commands
    assert 'assign_musician' in response.commands
    assert 'remove_musician' in response.commands
    assert 'switch_project' in response.commands


def test_control_request_marks_record(
    monkeypatch: pytest.MonkeyPatch,
    mock_devices: None,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(recorder, 'DevicePoller', FakePoller)
    monkeypatch.setattr(recorder, 'SourceProcess', FakeSourceProcess)
    rec = Recorder(Cfg(include=['Mic'], output_directory=str(tmp_path), silent=True))
    request = FakeControlRequest(gui_protocol.Mark(type='mark', label='guitar solo'))
    rec.live = FakeControlDisplay([request])
    rec._start_record()

    rec._receive_control_requests()

    records = read_jsonl(record_path(rec))
    assert request.responses == [
        gui_protocol.Marked(type='marked', label='guitar solo')
    ]
    assert records[1] == {
        'type': 'mark',
        'timestamp': records[1]['timestamp'],
        'label': 'guitar solo',
    }


def test_marks_keep_source_boundaries_but_not_paused_or_restarted_positions(
    monkeypatch: pytest.MonkeyPatch,
    mock_devices: None,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(recorder, 'DevicePoller', FakePoller)
    monkeypatch.setattr(recorder, 'SourceProcess', FakeSourceProcess)
    rec = Recorder(Cfg(include=['Mic'], output_directory=str(tmp_path), silent=True))
    rec._start_record()
    source = rec._devices.sources['Mic']
    source.start()
    position = MarkerPosition(
        source='Mic',
        clock_id='clock-first',
        frame=96_000,
        sample_rate=48_000,
        observed_at='2026-09-16T12:00:00Z',
    )
    rec._devices.receive_message(
        SourceUpdate(
            channels={}, files=[], frames=0, source_name='Mic', marker_position=position
        )
    )
    rec._control.mark(gui_protocol.Mark(type='mark', label='anchored'))
    rec._control.recording_paused = True
    rec._control.mark(gui_protocol.Mark(type='mark', label='paused'))
    rec._control.recording_paused = False
    source.stop()
    source.start()
    rec._control.mark(gui_protocol.Mark(type='mark', label='restarted'))
    marks = [e for e in read(record_path(rec)).events if e.type == 'mark']
    assert marks[0].positions == [position]
    assert marks[1].positions is None
    assert marks[2].positions is None


def test_control_request_sets_key_label(
    monkeypatch: pytest.MonkeyPatch,
    mock_devices: None,
) -> None:
    monkeypatch.setattr(recorder, 'DevicePoller', FakePoller)
    monkeypatch.setattr(recorder, 'SourceProcess', FakeSourceProcess)
    rec = Recorder(Cfg(include=['Mic'], silent=True))
    request = FakeControlRequest(
        gui_protocol.SetKeyLabel(type='set_key_label', key='g', label='guitar solo')
    )
    rec.live = FakeControlDisplay([request])

    rec._receive_control_requests()

    assert rec.cfg.keys.labels['g'] == 'guitar solo'
    assert request.responses == [
        gui_protocol.KeyLabelSet(type='key_label_set', key='g', label='guitar solo')
    ]


def test_explicit_resume_closes_playback_before_resuming_capture(
    monkeypatch: pytest.MonkeyPatch, mock_devices: None, tmp_path: Path
) -> None:
    monkeypatch.setattr(recorder, 'DevicePoller', FakePoller)
    monkeypatch.setattr(recorder, 'SourceProcess', FakeSourceProcess)
    rec = Recorder(Cfg(include=['Mic'], output_directory=str(tmp_path), silent=True))
    rec._start_record()
    rec._control.pause_recording('playback')
    rec._playback.resume_after_playback = True
    stopped: list[bool] = []

    class Runner:
        def stop(self) -> None:
            stopped.append(rec._control.recording_paused)

    rec._playback.runner = Runner()
    rec._control.resume_recording('resume_recording')

    assert stopped == [True]
    assert rec._playback.runner is None
    assert not rec._control.recording_paused
    assert [r['type'] for r in read_jsonl(record_path(rec))].count(
        'recording_resumed'
    ) == 1


def test_manual_pause_during_playback_prevents_automatic_resume(
    monkeypatch: pytest.MonkeyPatch, mock_devices: None, tmp_path: Path
) -> None:
    monkeypatch.setattr(recorder, 'DevicePoller', FakePoller)
    monkeypatch.setattr(recorder, 'SourceProcess', FakeSourceProcess)
    rec = Recorder(Cfg(include=['Mic'], output_directory=str(tmp_path), silent=True))
    rec._start_record()
    rec._control.pause_recording('playback')
    rec._playback.resume_after_playback = True

    class Runner:
        def stop(self) -> None:
            pass

    rec._playback.runner = Runner()

    rec._control.pause_recording('pause_recording')
    rec._playback.stop()

    assert not rec._playback.resume_after_playback
    assert rec._control.recording_paused


def test_control_request_pauses_and_resumes_recording(
    monkeypatch: pytest.MonkeyPatch,
    mock_devices: None,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(recorder, 'DevicePoller', FakePoller)
    monkeypatch.setattr(recorder, 'SourceProcess', FakeSourceProcess)
    mount = tmp_path / 'recordings'
    mount.mkdir()
    mounted = True
    monkeypatch.setattr(Path, 'is_mount', lambda path: path == mount and mounted)
    monkeypatch.setattr(
        recording_paths,
        'mounted_disk',
        lambda path: (
            recording_paths.MountedDisk(mount, 'test-disk') if mounted else None
        ),
    )
    nodes = tmp_path / 'osc.toml'
    nodes.touch()
    rec = Recorder(
        Cfg(include=['Mic'], output_directory=str(mount), osc_nodes=nodes, silent=True)
    )
    mic_info = next(info for info in DEVICES if info['name'] == 'Mic')
    assert rec._devices.poller is not None
    rec._devices.poller.snapshots = [[mic_info]]
    rec._poll_devices()
    assert rec._devices.hardware['Mic'].running
    pause = FakeControlRequest(gui_protocol.PauseRecording(type='pause_recording'))
    repeated_pause = FakeControlRequest(
        gui_protocol.PauseRecording(type='pause_recording')
    )
    resume = FakeControlRequest(gui_protocol.ResumeRecording(type='resume_recording'))
    rec.live = FakeControlDisplay([pause, repeated_pause])
    osc = OscNodeRecorder(
        Node(name='X18'), rec.session_directory, lambda _: None, rec.session.write, None
    )
    rec._osc.nodes['X18'] = osc
    rec._start_record()
    rec.session.write(EventRecord(type='key_pressed', key='a', timestamp='now'))
    old_record = record_path(rec)
    assert rec.session.record_writer is not None
    assert rec.session.key_writer is not None
    assert osc.writer is not None
    outputs = (
        rec.session.record_writer.fp,
        rec.session.key_writer.output,
        osc.writer.output,
    )

    rec._receive_control_requests()

    assert rec._control.recording_paused
    assert all(f.closed for f in outputs)
    assert pause.responses == [
        gui_protocol.RecordingState(
            type='recording_state', paused=True, was_paused=False
        )
    ]
    assert repeated_pause.responses == [
        gui_protocol.RecordingState(
            type='recording_state', paused=True, was_paused=True
        )
    ]
    assert not rec._devices.hardware['Mic'].running
    assert not rec._devices.hardware['Mic'].started
    assert rec._devices.hardware['Mic'].stop_count == 1
    assert rec._devices.hardware['Mic'].join_count == 1
    records = read_jsonl(old_record)
    assert sum(r['type'] == 'recording_paused' for r in records) == 1
    assert records[-1]['type'] == 'footer'

    removed_disk = mount.rename(tmp_path / 'removed-disk')
    mount.mkdir()
    mounted = False
    rec._disk_space_controller.monitor_disk_space()
    rec._osc.poll()
    rec._midi.poll()
    with pytest.raises(RecsError, match='is mounted'):
        rec._control.resume_recording('resume_recording')
    assert rec._control.recording_paused
    assert not list(mount.iterdir())

    mounted = True
    resume_time = rec.session_start_time + 2
    monkeypatch.setattr(recorder.times, 'timestamp', lambda: resume_time)
    rec.live = FakeControlDisplay([resume])
    rec._receive_control_requests()

    assert resume.responses == [
        gui_protocol.RecordingState(type='recording_state', paused=False)
    ]
    assert old_record != record_path(rec)
    assert (removed_disk / old_record.relative_to(mount)).is_file()
    assert any(r['type'] == 'recording_resumed' for r in read_jsonl(record_path(rec)))
    assert osc.writer is not None
    assert osc.writer.path.is_relative_to(rec.session_directory)
    rec._finish_record()


def test_control_request_reports_device_and_disk_status(
    monkeypatch: pytest.MonkeyPatch,
    mock_devices: None,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(recorder, 'DevicePoller', FakePoller)
    monkeypatch.setattr(recorder, 'SourceProcess', FakeSourceProcess)
    monkeypatch.setattr(
        disk_space_controller.shutil, 'disk_usage', lambda path: DiskUsage(100, 40, 60)
    )
    rec = Recorder(Cfg(include=['Mic'], output_directory=str(tmp_path), silent=True))
    devices = FakeControlRequest(gui_protocol.ListDevices(type='list_devices'))
    disk = FakeControlRequest(gui_protocol.DiskStatusRequest(type='disk_status'))
    status = FakeControlRequest(
        gui_protocol.StatusSnapshotRequest(type='status_snapshot')
    )
    rec.live = FakeControlDisplay([devices, disk, status])

    rec._receive_control_requests()

    assert devices.responses == [
        gui_protocol.Devices(
            type='devices',
            devices=[
                {
                    'channels': 1,
                    'name': 'Mic',
                    'display_name': 'Mic',
                    'online': False,
                    'sample_rate': 48000,
                }
            ],
        )
    ]
    assert disk.responses == [
        gui_protocol.DiskStatus(
            type='disk_status_result',
            free_bytes=60,
            path=str(tmp_path),
            total_bytes=100,
            used_bytes=40,
        )
    ]
    response = status.responses[0]
    assert isinstance(response, gui_protocol.StatusSnapshot)
    assert response.disk == disk.responses[0].model_dump(exclude={'type'})
    assert response.devices == devices.responses[0].devices
    assert response.errors == []
    assert response.recording == {'paused': False, 'listening': False}


def test_control_request_sets_and_gets_track_names(
    monkeypatch: pytest.MonkeyPatch,
    mock_devices: None,
) -> None:
    monkeypatch.setattr(recorder, 'DevicePoller', FakePoller)
    monkeypatch.setattr(recorder, 'SourceProcess', FakeSourceProcess)
    rec = Recorder(Cfg(include=['Mic'], silent=True))
    set_request = FakeControlRequest(
        gui_protocol.SetTrackNames(
            type='set_track_names', track_names={'Mic': {'Lead Vocal': 1}}
        )
    )
    get_request = FakeControlRequest(gui_protocol.GetTrackNames(type='get_track_names'))
    rec.live = FakeControlDisplay([set_request, get_request])

    rec._receive_control_requests()

    expected = gui_protocol.TrackNames(
        type='track_names', track_names={'Mic': {'Lead Vocal': 1}}
    )
    assert set_request.responses == [expected]
    assert get_request.responses == [expected]
    assert rec._devices.sources['Mic'].track_names == {'Mic': {'Lead Vocal': 1}}


def test_serialized_track_name_requests_reject_stale_second_client(
    monkeypatch: pytest.MonkeyPatch,
    mock_devices: None,
) -> None:
    monkeypatch.setattr(recorder, 'DevicePoller', FakePoller)
    monkeypatch.setattr(recorder, 'SourceProcess', FakeSourceProcess)
    rec = Recorder(Cfg(include=['Mic'], silent=True))
    first_read = FakeControlRequest(gui_protocol.GetTrackNames(type='get_track_names'))
    second_read = FakeControlRequest(gui_protocol.GetTrackNames(type='get_track_names'))
    rec.live = FakeControlDisplay([first_read, second_read])
    rec._receive_control_requests()

    first_snapshot = first_read.responses[0]
    assert isinstance(first_snapshot, gui_protocol.TrackNames)
    expected = first_snapshot.track_names.copy()
    assert second_read.responses == [first_snapshot]
    first_write = FakeControlRequest(
        gui_protocol.SetTrackNames(
            type='set_track_names',
            expected_track_names=expected,
            track_names={'Mic': {'Vocal': 1}},
        )
    )
    second_write = FakeControlRequest(
        gui_protocol.SetTrackNames(
            type='set_track_names',
            expected_track_names=expected,
            track_names={'Mic': {'Guitar': 1}},
        )
    )
    rec.live = FakeControlDisplay([first_write, second_write])
    rec._receive_control_requests()

    assert first_write.responses == [
        gui_protocol.TrackNames(type='track_names', track_names={'Mic': {'Vocal': 1}})
    ]
    assert second_write.responses == [
        gui_protocol.TrackNamesConflict(
            type='track_names_conflict',
            message='Track names changed since they were read',
        )
    ]
    assert rec._control.track_names == {'Mic': {'Vocal': 1}}
    assert rec._devices.sources['Mic'].track_names == rec._control.track_names


def test_control_request_sets_and_gets_cfg(
    monkeypatch: pytest.MonkeyPatch,
    mock_devices: None,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(recorder, 'DevicePoller', FakePoller)
    monkeypatch.setattr(recorder, 'SourceProcess', FakeSourceProcess)
    rec = Recorder(Cfg(include=['Mic'], output_directory=str(tmp_path), silent=True))
    set_request = FakeControlRequest(
        gui_protocol.SetCfg(
            type='set_cfg', address='recording.longest_file_time', value=3600
        )
    )
    get_request = FakeControlRequest(
        gui_protocol.GetCfg(type='get_cfg', address='recording.longest_file_time')
    )
    rec.live = FakeControlDisplay([set_request, get_request])
    rec._start_record()

    rec._receive_control_requests()

    expected = 3600.0
    assert rec.cfg.recording.longest_file_time == expected
    assert rec._devices.sources['Mic'].cfg is rec.cfg
    assert set_request.responses == [
        gui_protocol.CfgSet(
            type='cfg_set', address='recording.longest_file_time', value=expected
        )
    ]
    assert get_request.responses == [
        gui_protocol.CfgValue(
            type='cfg_value', address='recording.longest_file_time', value=expected
        )
    ]
    records = read_jsonl(record_path(rec))
    assert [record['type'] for record in records[1:3]] == ['cfg_set', 'cfg_get']
    assert records[1]['cfg_revision'] == 1


def test_source_update_records_applied_cfg_revision(
    monkeypatch: pytest.MonkeyPatch,
    mock_devices: None,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(recorder, 'DevicePoller', FakePoller)
    monkeypatch.setattr(recorder, 'SourceProcess', FakeSourceProcess)
    rec = Recorder(Cfg(include=['Mic'], output_directory=str(tmp_path), silent=True))
    rec._start_record()

    rec._receive_update(
        SourceUpdate(
            channels={'1': ChannelState()},
            files=[],
            frames=0,
            source_name='Mic',
            config_revisions_applied=[3],
        )
    )

    records = read_jsonl(record_path(rec))
    assert records[1]['type'] == 'cfg_applied'
    assert records[1]['source'] == 'Mic'
    assert records[1]['value'] == 3


def test_save_settings_failure_records_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    records: list[object] = []
    control = object.__new__(recorder.recording_control.RecordingControl)
    control.cfg = Cfg(save_settings=True)
    control.track_names = {}
    control.saved_tracks = {}
    control.musicians = {}
    control.channel_musicians = {}
    control.project_name = None
    control.write_entry = records.append
    monkeypatch.setattr(
        recording_track_config.settings,
        'save',
        lambda cfg, track_names, tracks, project_name, **kwargs: _raise_recs_error(
            'cannot save settings'
        ),
    )

    recording_track_config.save_settings(control)

    assert records[0].message == 'cannot save settings'
    with pytest.raises(
        RecsError, match='applied live but not saved: cannot save settings'
    ):
        recording_track_config.add_musician(
            control,
            gui_protocol.AddMusician(
                type='add_musician', musician=Musician(name='Tom')
            ),
        )
    assert 'Tom' in control.musicians
    assert records[1].type == 'musician_added'
    assert records[2].message == 'cannot save settings'


def test_control_request_reports_mutable_attributes(
    monkeypatch: pytest.MonkeyPatch,
    mock_devices: None,
) -> None:
    monkeypatch.setattr(recorder, 'DevicePoller', FakePoller)
    monkeypatch.setattr(recorder, 'SourceProcess', FakeSourceProcess)
    rec = Recorder(Cfg(include=['Mic'], silent=True))
    request = FakeControlRequest(
        gui_protocol.MutableAttributes(type='mutable_attributes')
    )
    rec.live = FakeControlDisplay([request])

    rec._receive_control_requests()

    assert request.responses == [
        gui_protocol.MutableAttributesResult(
            type='mutable_attributes_result',
            mutable_attributes=sorted(rec.cfg.mutable_attributes),
        )
    ]


def test_recorder_snapshots_and_records_musician_assignments(
    monkeypatch: pytest.MonkeyPatch,
    mock_devices: None,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(recorder, 'DevicePoller', FakePoller)
    monkeypatch.setattr(recorder, 'SourceProcess', FakeSourceProcess)
    musicians = {'mike': Musician(name='mike', links=['insta:mike'])}
    assignments = {'Mic': [SourceMusician(musician='mike', channels=[1])]}
    rec = Recorder(
        Cfg(include=['Mic'], output_directory=str(tmp_path), silent=True),
        settings.LoadedSettings(
            cfg=Cfg(include=['Mic'], output_directory=str(tmp_path), silent=True),
            musicians=musicians,
            channel_musicians=assignments,
        ),
    )
    rec._start_record()
    request = FakeControlRequest(
        gui_protocol.RemoveMusician(type='remove_musician', name='mike')
    )
    rec.live = FakeControlDisplay([request])

    rec._receive_control_requests()

    assert read(record_path(rec)).channel_musicians == assignments
    assert request.responses == [
        gui_protocol.MusicianAssignmentRemoved(type='musician_assignment_removed')
    ]
    assert read(record_path(rec)).events[-1].type == 'musician_removed_from_channels'


def test_control_request_rejects_immutable_cfg(
    monkeypatch: pytest.MonkeyPatch,
    mock_devices: None,
) -> None:
    monkeypatch.setattr(recorder, 'DevicePoller', FakePoller)
    monkeypatch.setattr(recorder, 'SourceProcess', FakeSourceProcess)
    rec = Recorder(Cfg(include=['Mic'], silent=True))
    request = FakeControlRequest(
        gui_protocol.SetCfg(
            type='set_cfg', address='recording.memory_reserve_megabytes', value=4
        )
    )
    rec.live = FakeControlDisplay([request])

    rec._receive_control_requests()

    assert request.responses == [
        gui_protocol.Error(
            type='error',
            message=(
                'Immutable configuration attribute: recording.memory_reserve_megabytes'
            ),
        )
    ]


def test_control_request_reload_profiles(
    monkeypatch: pytest.MonkeyPatch,
    mock_devices: None,
    tmp_path: Path,
) -> None:
    profiles = tmp_path / 'profiles.json'
    profiles.write_text('{"Mic": {"noise_floor": 42.5}}')
    monkeypatch.setattr(recorder, 'DevicePoller', FakePoller)
    monkeypatch.setattr(recorder, 'SourceProcess', FakeSourceProcess)
    rec = Recorder(Cfg(profiles=profiles, include=['Mic'], silent=True))
    source = rec._devices.sources['Mic']
    source.start()
    profiles.write_text('{"Mic": {"noise_floor": 51}}')
    request = FakeControlRequest(gui_protocol.ReloadProfiles(type='reload_profiles'))
    rec.live = FakeControlDisplay([request])

    rec._receive_control_requests()

    assert request.responses == [
        gui_protocol.ProfilesReloaded(
            type='profiles_reloaded', profiles_path=str(profiles)
        )
    ]
    assert source.cfg.with_device_profile('Mic').recording.noise_floor == 51
    assert source.cfg_revision == 1
    assert source.start_count == 1
    assert source.stop_count == 0


@pytest.mark.parametrize(
    ('replacement', 'message'),
    [
        ('{', 'Expecting property name'),
        (
            '{"Mic": {"noise_floor": 51, "formats": ["flac"]}, '
            '"Offline": {"unknown": true}}',
            'Unknown profile field',
        ),
        (
            '{"Mic": {"noise_floor": 51, "formats": ["wav"]}}',
            'startup-only setting changed: audio.formats',
        ),
        (
            '{"Other": {"noise_floor": 51}}',
            'startup-only setting changed: audio.formats',
        ),
    ],
)
def test_rejected_profile_reload_preserves_all_active_configuration(
    monkeypatch: pytest.MonkeyPatch,
    mock_devices: None,
    tmp_path: Path,
    replacement: str,
    message: str,
) -> None:
    profiles = tmp_path / 'profiles.json'
    profiles.write_text('{"Mic": {"noise_floor": 42, "formats": ["flac"]}}')
    monkeypatch.setattr(recorder, 'DevicePoller', FakePoller)
    monkeypatch.setattr(recorder, 'SourceProcess', FakeSourceProcess)
    # A removed startup override must also be rejected, even when its old value
    # differs from the global default rather than appearing in the new file.
    rec = Recorder(
        Cfg(
            profiles=profiles,
            formats=['wav'],
            subtype='pcm_24',
            include=['Mic'],
            silent=True,
        )
    )
    source = rec._devices.sources['Mic']
    source.start()
    previous = rec.cfg
    source_cfg = source.cfg
    profiles.write_text(replacement)
    request = FakeControlRequest(gui_protocol.ReloadProfiles(type='reload_profiles'))
    rec.live = FakeControlDisplay([request])

    rec._receive_control_requests()

    assert len(request.responses) == 1
    assert isinstance(request.responses[0], gui_protocol.Error)
    assert message in request.responses[0].message
    assert rec.cfg is previous
    assert source.cfg is source_cfg
    assert source.cfg.with_device_profile('Mic').recording.noise_floor == 42
    assert rec._control.cfg_revision == 0
    assert source.start_count == 1
    assert source.stop_count == 0
