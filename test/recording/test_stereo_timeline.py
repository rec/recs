import json
from pathlib import Path

import numpy as np
import pytest
import soundfile
from ufor import recording
from ufor.codec import score_toml
from ufor.streams import AudioType
from ufor.time import Rate, Timebase

from recs.recording.files import sealed_asset
from recs.recording.session_quality import main
from recs.recording.stereo_timeline import TimelineReport

RATE = 48_000
LATER = (250 * 60 - 8) * RATE
LABEL = 'New players </script>'


@pytest.fixture
def timeline_session(tmp_path: Path) -> Path:
    session = tmp_path / 'recording'
    session.mkdir()
    return make_session(session, 1)


def make_session(path: Path, marker_count: int) -> Path:
    rng = np.random.default_rng(42)
    left = rng.normal(0, 0.1, 15 * RATE)
    right = left.copy()
    right[3 * RATE : 4 * RATE] = rng.normal(0, 0.1, RATE)
    right[7 * RATE : 11 * RATE] = rng.normal(0, 0.1, 4 * RATE)
    left[11 * RATE :] = 0

    audio = path / 'take.wav'
    soundfile.write(audio, np.column_stack((left, right)), RATE, subtype='FLOAT')
    journal = path / 'session-record.jsonl'
    with journal.open('w') as stream:
        stream.write('{"type":"header","version":4,"started_at":"start"}\n')
        for index in range(marker_count):
            stream.write(
                json.dumps(
                    {
                        'type': 'mark',
                        'timestamp': '2026-01-01T04:09:52Z',
                        'label': LABEL if index == 0 else f'marker {index}',
                        'positions': [
                            {
                                'source': 'Mixer',
                                'clock_id': 'mixer-clock',
                                'frame': LATER + index,
                                'sample_rate': RATE,
                                'observed_at': '2026-01-01T04:09:52Z',
                            }
                        ],
                    }
                )
                + '\n'
            )
        stream.write('{"type":"mark","timestamp":"later","label":"Loose note"}\n')

    document = recording.RecordingScore(
        name='timeline',
        title='Stereo timeline',
        assets=[
            sealed_asset(audio, path, 'audio', 'wav'),
            sealed_asset(journal, path, 'journal', 'recs-session-v4'),
        ],
        timebases=[Timebase(name='mixer-clock', rate=Rate(numerator=RATE))],
        body=recording.Recording(
            state='sealed',
            started_at='start',
            ended_at='end',
            journal='journal',
            streams=[
                recording.AudioStream(
                    name='pair-5-6',
                    source_id='Mixer',
                    track_name='5–6',
                    stream=AudioType(timebase='mixer-clock', channels=['5', '6']),
                    end=LATER + 8 * RATE,
                    fragments=[
                        recording.AudioFragment(asset='audio', start=0, count=7 * RATE),
                        recording.AudioFragment(
                            asset='audio',
                            start=LATER,
                            asset_start=7 * RATE,
                            count=8 * RATE,
                        ),
                    ],
                    gaps=[
                        recording.Gap(
                            start=7 * RATE,
                            end=8 * RATE,
                            reason=recording.GapReason.silence_suppressed,
                        ),
                        recording.Gap(
                            start=8 * RATE,
                            end=LATER,
                            reason=recording.GapReason.disconnected,
                        ),
                    ],
                )
            ],
        ),
    )
    (path / 'recording.toml').write_text(score_toml(document))
    return path


def test_timeline_finds_reused_pair_and_preserves_audition_positions(
    timeline_session: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    before = {p.name: p.stat().st_mtime_ns for p in timeline_session.iterdir()}
    arguments = [str(timeline_session), '--spectrum', 'pair-5-6', '0', str(3 * RATE)]
    assert main([*arguments, '--json']) == 0
    report = TimelineReport.model_validate_json(capsys.readouterr().out)
    lane = report.lanes[0]
    assert lane.end == 250 * 60 * RATE
    assert len(lane.windows) == 15
    assert lane.windows[-1].start == LATER + 7 * RATE
    assert lane.windows[-1].left_rms == 0
    assert lane.windows[-1].correlation is None
    assert [g.reason for g in lane.gaps] == ['silence_suppressed', 'disconnected']
    assert [f.changes[0].state for f in report.findings] == [
        'Matched',
        'Weak correlation',
        'Right only',
    ]
    assert report.findings[0].changes[0].end == 7 * RATE
    assert report.markers[0].frame == LATER
    assert report.unpositioned[0].label == 'Loose note'
    assert report.coherence is not None and report.coherence.spectrum is not None
    assert report.coherence.spectrum.magnitude_squared[100] == pytest.approx(1)
    assert main([*arguments, '--html']) == 0
    output = capsys.readouterr()
    assert output.err == ''
    html = output.out
    assert html.startswith('<!doctype html>\n')
    embedded = html.split('<script type="application/json" id="timeline-data">')[
        1
    ].split('</script>')[0]
    assert TimelineReport.model_validate_json(embedded) == report
    assert LABEL not in html
    assert {p.name: p.stat().st_mtime_ns for p in timeline_session.iterdir()} == before


def test_text_budget_keeps_overflow_markers_in_html(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = make_session(tmp_path, 103)
    assert main([str(path)]) == 0
    report = capsys.readouterr().out
    assert len(report.splitlines()) <= 100
    assert 'Omitted 3 findings and 7 markers.' in report
    assert main([str(path), '--html']) == 0
    html = capsys.readouterr().out
    assert 'marker 102' in html
    assert main([str(path), '--json']) == 0
    full = TimelineReport.model_validate_json(capsys.readouterr().out)
    assert len(full.findings) == 3
    assert 'Right only' in html


def test_html_and_json_are_mutually_exclusive(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match='mutually exclusive'):
        main([str(tmp_path), '--html', '--json'])
