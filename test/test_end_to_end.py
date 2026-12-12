import json
from collections.abc import Sequence
from pathlib import Path
from typing import cast

import numpy as np
import pytest
import soundfile
import tdir
from dvice.device import DeviceDict
from pytest_regressions.data_regression import DataRegressionFixture
from threa import HasThread
from ufor.encoding import Format
from ufor.journal import audio_stream_id, audio_stream_parts

from recs.base import times
from recs.cfg import device, run_cli
from recs.cfg.cfg import Cfg
from recs.recording import session_record
from recs.runtime.source_process import SourceProcess

from .conftest import BLOCK_SIZE, DEVICES, DEVICES_FILE
from .recs_runner import RecsRunner

EVENT_COUNT = 218
EVENT_COUNT_SINGLE = 75
SAMPLERATE = 48_000
BLOCK_TIME = BLOCK_SIZE / SAMPLERATE


TESTDATA = Path(__file__).parent / 'testdata/end_to_end'
FILE_INPUTS = Path(__file__).parent / 'testdata/file_inputs'
REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def capture_processes(monkeypatch: pytest.MonkeyPatch) -> dict[str, SourceProcess]:
    processes: dict[str, SourceProcess] = {}
    start = SourceProcess.start

    def start_capture(source: SourceProcess) -> None:
        processes[source.name] = source
        start(source)

    monkeypatch.setattr(SourceProcess, 'start', start_capture)
    return processes


CASES = (
    ('default', {}, EVENT_COUNT),
    ('default', {'dry_run': True, 'silent': True}, EVENT_COUNT),
    ('single', {'include': ['flow'], 'silent': True}, EVENT_COUNT_SINGLE),
    ('time', {'output_directory': '{sdate}', 'silent': True}, EVENT_COUNT),
    (
        'device_channel',
        {'output_directory': '{device}/{channel}', 'silent': True},
        EVENT_COUNT,
    ),
)


@pytest.mark.parametrize('name, cfg, event_count', CASES)
@tdir
def test_end_to_end(name, cfg, event_count, mock_mp, mock_devices, monkeypatch):
    test_case = RecsRunner(cfg, monkeypatch, event_count)
    test_case.run()
    assert not test_case.state.error, test_case.state.error

    events = sorted(test_case.events())
    events = [(int(o * 1_000_000), s.channels) for o, s in events]
    assert len(events) == event_count

    if test_case.cfg.general.dry_run:
        assert not test_case.paths()
        return

    test_case.assert_matches(TESTDATA / name)


def test_info(mock_input_streams, capsys):
    run_cli.run_cli(Cfg(info=True))
    data = capsys.readouterr().out

    actual = json.loads(data)
    assert actual == DEVICES


@tdir
def test_file_inputs(
    data_regression: DataRegressionFixture,
    mock_mp: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    files = [FILE_INPUTS / 'mono.wav', FILE_INPUTS / 'stereo.wav']
    run_cli.run_cli(
        Cfg(
            files=files,
            output_directory='files',
            record_midi=False,
            quiet_after_end=0,
            quiet_before_start=0,
            shortest_file_time=0,
            silent=True,
        )
    )

    outputs = sorted(Path('files').glob(f'**/audio/*.{Format.wav}'))
    assert [path.name for path in outputs] == ['mono-1.wav', 'stereo-1.wav']

    session_directory = outputs[0].parent.parent
    record = session_record.read(session_directory / 'session-record.jsonl')
    data_regression.check(
        _stable_record(record),
        basename='file_inputs_record',
    )

    for source, output in zip(files, outputs, strict=True):
        source_audio, source_samplerate = soundfile.read(source)
        output_audio, output_samplerate = soundfile.read(output)
        assert output_samplerate == source_samplerate
        assert np.allclose(output_audio, source_audio)

    summary = capsys.readouterr().out
    assert summary.startswith('Recording time: ')
    assert [line.rsplit('/', 1)[-1] for line in summary.splitlines()[-2:]] == [
        'mono-1.wav',
        'stereo-1.wav',
    ]


@tdir
def test_flaky_device_end_to_end(
    mock_mp: None,
    monkeypatch: pytest.MonkeyPatch,
    capture_processes: dict[str, SourceProcess],
) -> None:
    schedule = DeviceSchedule()
    monkeypatch.setattr(device, 'query_devices', schedule)
    runner = RecsRunner(
        _dynamic_cfg('flaky', ['Mic']),
        monkeypatch,
        input_audio={'Mic': _blocks(1, [1] * 8)},
        total_run_time=BLOCK_TIME * 4,
    )

    with HasThread(runner.run_cli, name='RunCli') as thread:
        schedule.set()
        schedule.set('Mic')
        first = _wait_for_stream(runner, 'Mic')
        _send_blocks(runner, [first], 2)

        schedule.set()
        capture_processes['Mic'].stop()
        _wait_until_stopped(first)

        schedule.set('Mic')
        second = _wait_for_stream(runner, 'Mic', offset=1)
        _send_blocks(runner, [second], 2)
        _wait_for_thread(thread, runner)

    assert _path_names(Path('flaky')) == [
        f'flaky/audio/Mic/1/1.{Format.flac}',
        f'flaky/audio/Mic/1/1_1.{Format.flac}',
    ]


@tdir
def test_long_gaps_end_to_end(
    mock_devices: None, mock_mp: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = RecsRunner(
        _gap_cfg('long-gaps', ['flow + 1-2', 'flow + 3-4']),
        monkeypatch,
        expected_streams=1,
        input_audio={
            'Flower 8': _multi_track_blocks(
                10,
                {
                    0: [1, 1, 1, 0, 0, 0, 1, 1, 1],
                    1: [1, 1, 1, 0, 0, 0, 1, 1, 1],
                    2: [0, 1, 1, 1, 0, 0, 0, 1, 1],
                    3: [0, 1, 1, 1, 0, 0, 0, 1, 1],
                },
            )
        },
        event_multiplier=1,
        total_run_time=BLOCK_TIME * 9,
        wait_for_stop=True,
    )

    runner.run()

    assert _path_names(Path('long-gaps')) == [
        f'long-gaps/audio/Flower 8/1-2/1.{Format.flac}',
        f'long-gaps/audio/Flower 8/1-2/2.{Format.flac}',
        f'long-gaps/audio/Flower 8/3-4/1.{Format.flac}',
        f'long-gaps/audio/Flower 8/3-4/2.{Format.flac}',
    ]


@tdir
def test_flaky_device_and_long_gaps_end_to_end(
    mock_mp: None,
    monkeypatch: pytest.MonkeyPatch,
    capture_processes: dict[str, SourceProcess],
) -> None:
    schedule = DeviceSchedule()
    monkeypatch.setattr(device, 'query_devices', schedule)
    runner = RecsRunner(
        _gap_cfg('flaky-and-gaps', ['Mic', 'Ext + 1-2', 'flow + 1-2']),
        monkeypatch,
        input_audio={
            'Mic': _blocks(1, [1] * 8),
            'Ext': _multi_track_blocks(3, {0: [1, 1, 0, 0, 0, 1, 1]}),
            'Flower 8': _multi_track_blocks(10, {0: [1, 0, 0, 0, 1, 1, 1]}),
        },
        total_run_time=BLOCK_TIME * 7,
    )

    with HasThread(runner.run_cli, name='RunCli') as thread:
        schedule.set('Ext', 'Flower 8')
        ext = _wait_for_stream(runner, 'Ext')
        flower = _wait_for_stream(runner, 'Flower 8')
        _send_blocks(runner, [ext, flower], 1)

        schedule.set('Ext', 'Flower 8', 'Mic')
        mic = _wait_for_stream(runner, 'Mic')
        _send_blocks(runner, [ext, flower, mic], 2)

        schedule.set('Ext', 'Flower 8')
        capture_processes['Mic'].stop()
        _wait_until_stopped(mic)
        _send_blocks(runner, [ext, flower], 2)

        schedule.set('Ext', 'Flower 8', 'Mic')
        mic_returned = _wait_for_stream(runner, 'Mic', offset=1)
        _send_blocks(runner, [ext, flower, mic_returned], 2)
        schedule.set('Ext', 'Flower 8')
        capture_processes['Mic'].stop()
        _wait_until_stopped(mic_returned)
        _wait_for_thread(thread, runner)

    assert _path_names(Path('flaky-and-gaps')) == [
        f'flaky-and-gaps/audio/Ext/1-2/1.{Format.flac}',
        f'flaky-and-gaps/audio/Ext/1-2/2.{Format.flac}',
        f'flaky-and-gaps/audio/Flower 8/1-2/1.{Format.flac}',
        f'flaky-and-gaps/audio/Flower 8/1-2/2.{Format.flac}',
        f'flaky-and-gaps/audio/Mic/1/1.{Format.flac}',
        f'flaky-and-gaps/audio/Mic/1/1_1.{Format.flac}',
    ]


def _stable_record(record: session_record.SessionRecord) -> dict[str, object]:
    result = record.model_dump(mode='json', exclude_none=True) | {
        'started_at': '<timestamp>',
        'ended_at': '<timestamp>',
        'duration_seconds': '<duration>',
    }
    result.pop('continued_from', None)
    result.pop('errors', None)
    result.pop('session_id', None)
    result['files'] = sorted(
        (f for f in result['files'] if f['type'] == 'file_finished'),
        key=lambda f: f['path'],
    )
    for file in result['files']:
        assert isinstance(file, dict)
        file.pop('timestamp')
        file.pop('type')
        path = Path(str(file['path'])).as_posix()
        parts = Path(path).parts
        if len(parts) >= 6 and parts[0] == 'files' and _is_session_part(parts, 4):
            path = Path('files', '<session>', *parts[5:]).as_posix()
        file['path'] = path
        source, track_name = audio_stream_parts(str(file['stream_id']))
        source = Path(source).relative_to(REPO_ROOT).as_posix()
        file['clock_id'] = f'clock:{source}'
        file['stream_id'] = audio_stream_id(source, track_name)
    result['events'] = [
        e for e in result.get('events', []) if e['type'] != 'capture_diagnostics'
    ]
    for event in result.get('events', []):
        assert isinstance(event, dict)
        event.pop('dropped_blocks', None)
        event.pop('dropped_frames', None)
        event.pop('address', None)
        event.pop('key', None)
        event.pop('label', None)
        event.pop('max_queued_seconds', None)
        event.pop('queued_seconds', None)
        event.pop('value', None)
        event.pop('disk', None)
        event.pop('estimated_seconds_remaining', None)
        event.pop('free_bytes', None)
        event.pop('path', None)
        event.pop('severity', None)
        event.pop('threshold', None)
        event.pop('continued_at', None)
        event.pop('current_path', None)
        event.pop('disk_kind', None)
        event.pop('from_free_bytes', None)
        event.pop('from_path', None)
        event.pop('reason', None)
        event.pop('to_free_bytes', None)
        event.pop('to_path', None)
        if event.get('start_frame') is None:
            event.pop('start_frame', None)
        event['timestamp'] = '<timestamp>'
        source = Path(str(event['source']))
        if source.is_absolute():
            event['source'] = source.relative_to(REPO_ROOT).as_posix()
    # Independent file readers can interleave. Preserve each source's event order.
    result['events'].sort(key=lambda e: e['source'])
    return result


class DeviceSchedule:
    def __init__(self) -> None:
        self.names: set[str] = set()

    def set(self, *names: str) -> None:
        self.names = set(names)

    def __call__(self) -> list[DeviceDict]:
        return [
            cast(DeviceDict, info.copy())
            for info in DEVICES
            if info['name'] in self.names
        ]


def _dynamic_cfg(root: str, include: list[str]) -> dict[str, object]:
    return {
        'band_mode': False,
        'clear_terminal': False,
        'devices': DEVICES_FILE,
        'include': include,
        'moving_average_time': BLOCK_TIME,
        'silence_window_seconds': BLOCK_TIME,
        'processing_batch_seconds': BLOCK_TIME * 2,
        'noise_floor': 20.0,
        'output_directory': f'{root}/{{device}}/{{channel}}/{{index}}',
        'quiet_after_end': 0,
        'quiet_before_start': 0,
        'silent': True,
        'sleep_time_device': 0.001,
        'stop_after_quiet': BLOCK_TIME * 1.5,
    }


def _gap_cfg(root: str, include: list[str]) -> dict[str, object]:
    return _dynamic_cfg(root, include) | {'sleep_time_device': 0.1}


def _blocks(channels: int, levels: list[float]) -> np.ndarray:
    wave = np.resize(np.array([1, -1], dtype=np.float32), BLOCK_SIZE)
    return np.vstack(
        [np.tile((wave * level / 2).reshape(-1, 1), (1, channels)) for level in levels]
    )


def _multi_track_blocks(
    channels: int, channel_levels: dict[int, list[float]]
) -> np.ndarray:
    block_count = max(len(levels) for levels in channel_levels.values())
    audio = np.zeros((block_count * BLOCK_SIZE, channels), dtype=np.float32)
    for channel, levels in channel_levels.items():
        audio[:, channel] = _blocks(1, levels).reshape(-1)
    return audio


def _send_blocks(
    runner: RecsRunner, streams: Sequence[object], block_count: int
) -> None:
    for _ in range(block_count):
        runner.state.timestamp += BLOCK_TIME
        for stream in streams:
            report = cast(list[str], stream._recs_report)
            if 'stop' not in report:
                stream._recs_callback()
        times.sleep(0.001)


def _wait_for_stream(runner: RecsRunner, device_name: str, offset: int = 0) -> object:
    for _ in range(1000):
        matches = [
            stream for stream in runner.state.streams if stream.device == device_name
        ]
        if len(matches) > offset:
            return matches[offset]
        times.sleep(0.001)
    raise AssertionError(f'Stream did not start: {device_name}')


def _wait_until_stopped(stream: object) -> None:
    for _ in range(1000):
        if 'stop' in stream._recs_report:
            return
        times.sleep(0.001)
    raise AssertionError(f'Stream did not stop: {stream}')


def _wait_for_thread(thread: HasThread, runner: RecsRunner) -> None:
    for _ in range(1000):
        if not thread.running:
            if runner.state.error:
                raise AssertionError(runner.state.error)
            return
        times.sleep(0.001)
    raise AssertionError('run_cli thread did not stop')


def _path_names(root: Path) -> list[str]:
    return [
        _without_session_directory(path).as_posix()
        for path in sorted(root.glob(f'**/*.{Format.flac}'))
    ]


def _without_session_directory(path: Path) -> Path:
    parts = path.parts
    for index in range(len(parts)):
        if _is_session_part(parts, index):
            return Path(*parts[: index - 4], *parts[index + 1 :])
    return path


def _is_session_part(parts: tuple[str, ...], index: int) -> bool:
    if index < 3:
        return False
    year, month, day, time = parts[index - 3 : index + 1]
    return (
        len(year) == 4
        and year.isdigit()
        and len(month) == len(day) == 2
        and month.isdigit()
        and day.isdigit()
        and len(time) == len('20-34-10')
        and time[2] == time[5] == '-'
    )
