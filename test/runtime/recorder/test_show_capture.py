from collections.abc import Callable
from pathlib import Path
from threading import Event

import numpy as np
import pytest
import soundfile
from threa import Runnable
from ufor.recording import GapReason

from recs.cfg import device
from recs.cfg.cfg import Cfg
from recs.cfg.source import Update
from recs.recording import session_record
from recs.runtime import recorder
from recs.runtime.recorder import Recorder
from recs.runtime.source_messages import SourceFailure, SourceUpdate
from recs.runtime.source_recorder import SourceRecorder
from recs.runtime.source_transport import SourceUpdateTransport
from test.runtime.recorder.fakes import FakePoller

SAMPLE_RATE = 48_000


@pytest.mark.parametrize('irregular', [False, True], ids=['steady', 'irregular'])
def test_show_capture_preserves_active_tracks_and_accounts_for_silence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, irregular: bool
) -> None:
    monkeypatch.setattr(recorder, 'DevicePoller', FakePoller)
    monkeypatch.setattr(
        device,
        'query_devices',
        lambda: [
            {'name': 'X18', 'default_samplerate': SAMPLE_RATE, 'max_input_channels': 18}
        ],
    )
    cfg = Cfg(
        output_directory=str(tmp_path),
        formats=['wav'],
        sdtype='float32',
        record_midi=False,
        quiet_before_start=0.5,
        quiet_after_end=0.5,
        stop_after_quiet=1,
        shortest_file_time=1,
    )
    parent = Recorder(cfg, display=False)
    (process,) = parent._devices.hardware.values()
    frame_count = 8 * SAMPLE_RATE + 17
    half_second = SAMPLE_RATE // 2
    samples = np.zeros((frame_count, 18), dtype=np.float32)
    positions = np.arange(frame_count) / SAMPLE_RATE
    activity = {
        1: [(2, 5), (6, 9)],
        3: [(2, 4), (8, 10)],
        5: [(11, 14)],
        17: [(0, 17)],
    }
    for channel, sections in activity.items():
        for start, end in sections:
            region = slice(start * half_second, end * half_second)
            for i in range(channel - 1, channel + 1):
                t = positions[region]
                samples[region, i] = (0.25 + 0.01 * t) * np.sin(
                    2 * np.pi * (110 + 19 * i) * t
                )

    sizes = [1, 257, 383, 959, 4097] if irregular else [960]
    stop = Event()

    def input_stream(
        sdtype: object, update_callback: Callable[[Update], None]
    ) -> Runnable:
        class ShowInput(Runnable):
            def start(self) -> None:
                super().start()
                cursor = 0
                index = 0
                while cursor < frame_count:
                    end = min(frame_count, cursor + sizes[index % len(sizes)])
                    jitter = (0.012, -0.009, 0.003)[index % 3] if irregular else 0
                    update_callback(
                        Update(
                            samples[cursor:end], 1000 + cursor / SAMPLE_RATE + jitter
                        )
                    )
                    cursor = end
                    index += 1
                stop.set()
                self.stop()

        return ShowInput()

    class CapturePipe:
        def __init__(self) -> None:
            self.updates: list[SourceUpdate | SourceFailure] = []

        def poll(self) -> bool:
            return False

        def send(self, message: SourceUpdate | SourceFailure) -> None:
            self.updates.append(message)

    pipe = CapturePipe()
    transport = SourceUpdateTransport(pipe)
    process.source.input_stream = input_stream
    parent._start_record()
    try:
        child = SourceRecorder(
            cfg, pipe, parent.session_directory, stop, process.tracks, transport
        )
        transport.start()
        try:
            child.run()
        finally:
            assert transport.finish()
        for update in pipe.updates:
            assert isinstance(update, SourceUpdate)
            parent._receive_update(update)
    finally:
        parent._finish_record()

    root = parent.session_directory
    entries, errors = session_record.read_entries(root / 'session-record.jsonl')
    assert not errors
    assert isinstance(entries[-1], session_record.SessionFooter)
    assert parent._devices.source_frames['X18'] == frame_count
    assert not any(e.type == 'buffer_overflow' for e in entries)

    expected = {
        1: [(24_000, 240_000)],
        3: [(24_000, 120_000), (168_000, 264_000)],
        5: [(240_000, 360_000)],
        17: [(0, frame_count)],
    }
    starts = [
        e
        for e in entries
        if isinstance(e, session_record.AudioFileRecord) and e.type == 'file_started'
    ]
    finishes = [
        e
        for e in entries
        if isinstance(e, session_record.AudioFileRecord) and e.type == 'file_finished'
    ]
    assert len(starts) == len(finishes) == 5
    starts_by_path = {e.path: e for e in starts}
    assert starts_by_path.keys() == {e.path for e in finishes}
    assert {root / e.path for e in finishes} == set(root.rglob('*.wav'))
    timelines = {
        e.source_channels[0]: e
        for e in entries
        if isinstance(e, session_record.AudioTimelineRecord)
    }
    assert set(timelines) == set(range(1, 18, 2))
    for channel, timeline in timelines.items():
        assert timeline.source_channels == [channel, channel + 1]
        assert (timeline.start, timeline.end) == (0, frame_count)
        ranges = expected.get(channel, [])
        files = sorted(
            (e for e in finishes if e.source_channels == [channel, channel + 1]),
            key=lambda e: e.frame_count or 0,
        )
        for file, (start, end) in zip(files, ranges, strict=True):
            assert starts_by_path[file.path].frame_count == start
            assert (file.frame_count, file.quantity_count) == (end, end - start)
            # Start and end records suffice for a contiguous file.
            if file.audio_spans is not None:
                assert [
                    (s.asset_start, s.start, s.count) for s in file.audio_spans
                ] == [(0, start, end - start)]
            audio, rate = soundfile.read(
                root / file.path, dtype='float32', always_2d=True
            )
            assert rate == SAMPLE_RATE
            np.testing.assert_array_equal(
                audio, samples[start:end, channel - 1 : channel + 1]
            )
        points = [0, *(n for r in ranges for n in r), frame_count]
        assert [(g.start, g.end) for g in timeline.gaps] == [
            (a, b) for a, b in zip(points[::2], points[1::2], strict=True) if a < b
        ]
        assert all(g.reason == GapReason.silence_suppressed for g in timeline.gaps)
