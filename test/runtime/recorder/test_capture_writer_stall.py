import multiprocessing
import threading
from collections.abc import Callable, Sequence
from functools import partial
from multiprocessing.connection import Connection
from multiprocessing.synchronize import Event
from pathlib import Path
from time import monotonic
from unittest.mock import patch

import numpy as np
import pytest
import soundfile
from threa import Runnable
from ufor.recording import GapReason

from recs.cfg import device
from recs.cfg.cfg import Cfg
from recs.cfg.source import Update
from recs.cfg.track import Track
from recs.recording import session_record
from recs.runtime import recorder, source_process
from recs.runtime.recorder import Recorder
from recs.runtime.source_messages import SourceFailure, SourceUpdate
from recs.runtime.source_process import _run_source_recorder
from test.runtime.recorder.fakes import FakePoller

RATE = 48_000
WINDOW = RATE // 20
GAP_START = RATE + WINDOW
GAP_END = GAP_START + 2 * WINDOW
END = GAP_END + RATE


@pytest.mark.parametrize('recover', [True, False], ids=['recover', 'forced-stop'])
def test_writer_stall_accounts_for_overflow_and_bounds_shutdown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recover: bool
) -> None:
    context = multiprocessing.get_context('spawn')
    queued = context.Event()
    release = context.Event()
    monkeypatch.setattr(source_process, 'mp', context)
    monkeypatch.setattr(
        source_process,
        '_run_source_recorder',
        partial(
            run_stalled_capture, queued=queued, release=release if recover else None
        ),
    )
    monkeypatch.setattr(recorder, 'DevicePoller', FakePoller)
    monkeypatch.setattr(
        device,
        'query_devices',
        lambda: [{'name': 'X18', 'default_samplerate': RATE, 'max_input_channels': 18}],
    )
    parent = Recorder(
        Cfg(
            include=['X18 + 17-18'],
            output_directory=str(tmp_path),
            formats=['wav'],
            sdtype='float32',
            record_midi=False,
            audio_buffer_seconds=1,
            shutdown_stall_seconds=0.3,
        ),
        display=False,
    )
    (source,) = parent._devices.hardware.values()
    parent._start_record()
    updates: list[SourceUpdate | SourceFailure] = []
    try:
        source.start()
        assert queued.wait(15), 'The writer did not reach the second stall'
        started = monotonic()
        source.stop()
        if recover:
            release.set()
        source.join(consume=updates.append)
        assert monotonic() - started < 8
        assert not source.is_alive
        for update in updates:
            parent._devices.receive_message(update)
    finally:
        if source.is_alive:
            if recover:
                release.set()
            source.stop()
            source.join()
        parent._finish_record()

    failures = [u for u in updates if isinstance(u, SourceFailure)]
    if not recover:
        assert [f.stop_kind for f in failures] == ['forced_termination']
        assert not any(
            isinstance(u, SourceUpdate) and u.capture_complete for u in updates
        )
        assert any('forced_termination' in e.message for e in parent.error_records())
        return

    assert any(isinstance(u, SourceUpdate) and u.capture_complete for u in updates), [
        u.frame_count for u in updates if isinstance(u, SourceUpdate)
    ]
    assert not failures
    root = parent.session_directory
    entries, errors = session_record.read_entries(root / 'session-record.jsonl')
    assert not errors
    assert isinstance(entries[-1], session_record.SessionFooter)
    overflow = [
        e
        for e in entries
        if isinstance(e, session_record.EventRecord) and e.type == 'buffer_overflow'
    ]
    assert overflow
    assert {e.dropped_frames for e in overflow} == {GAP_END - GAP_START}
    assert {e.dropped_blocks for e in overflow} == {2}
    (timeline,) = (
        e for e in entries if isinstance(e, session_record.AudioTimelineRecord)
    )
    assert (timeline.start, timeline.end) == (0, END)
    (gap,) = timeline.gaps
    assert (gap.start, gap.end, gap.reason) == (
        GAP_START,
        GAP_END,
        GapReason.input_overflow,
    )
    (finished,) = (
        e
        for e in entries
        if isinstance(e, session_record.AudioFileRecord) and e.type == 'file_finished'
    )
    assert finished.quantity_count == END - (GAP_END - GAP_START)
    assert [(s.asset_start, s.start, s.count) for s in finished.audio_spans or []] == [
        (0, 0, GAP_START),
        (GAP_START, GAP_END, END - GAP_END),
    ]
    actual, rate = soundfile.read(root / finished.path, dtype='float32', always_2d=True)
    assert rate == RATE
    samples = mix()
    expected = np.concatenate((samples[:GAP_START, -2:], samples[GAP_END:, -2:]))
    np.testing.assert_array_equal(actual, expected)


def run_stalled_capture(
    cfg: Cfg,
    control_connection: Connection,
    session_directory: Path,
    stop_event: Event,
    tracks: Sequence[Track],
    update_connection: Connection,
    *,
    queued: Event,
    release: Event | None,
    **kwargs: object,
) -> None:
    samples = mix()
    first_write = threading.Event()
    overflowed = threading.Event()
    last_queued_write = threading.Event()
    resume = release if release is not None else threading.Event()
    write = soundfile.SoundFile.write

    def input_stream(
        sdtype: object, update_callback: Callable[[Update], None]
    ) -> Runnable:
        def feed(start: int, end: int) -> None:
            for frame in range(start, end, WINDOW):
                update_callback(
                    Update(samples[frame : frame + WINDOW], 1000 + frame / RATE)
                )

        def produce() -> None:
            if first_write.wait(15):
                feed(WINDOW, GAP_END)
                overflowed.set()
            if last_queued_write.wait(15):
                feed(GAP_END, END)
                queued.set()

        class FakeInput(Runnable):
            def start(self) -> None:
                super().start()
                feed(0, WINDOW)
                threading.Thread(target=produce, daemon=True).start()

        return FakeInput()

    def stall(file: soundfile.SoundFile, data: np.ndarray) -> None:
        if file.tell() == 0:
            first_write.set()
            assert overflowed.wait(15)
        elif file.tell() == GAP_START - WINDOW:
            last_queued_write.set()
            assert resume.wait(15)
        write(file, data)

    tracks[0].source.input_stream = input_stream
    with patch.object(soundfile.SoundFile, 'write', stall):
        _run_source_recorder(
            cfg,
            control_connection,
            session_directory,
            stop_event,
            tracks,
            update_connection,
            **kwargs,
        )


def mix() -> np.ndarray:
    samples = np.zeros((END, 18), dtype=np.float32)
    positions = np.arange(END) / RATE
    samples[:, -2:] = (0.25 + 0.01 * positions[:, None]) * np.sin(
        (2 * np.pi * positions[:, None]) * np.array([220, 277])
    )
    return samples
