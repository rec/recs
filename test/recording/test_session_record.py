import json
from pathlib import Path

import pytest

from recs.musicians import SourceMusician
from recs.recording import session_record
from recs.recording.finalize import finalize_recording
from recs.recording.read import read_recording
from recs.recording.session_record import (
    AudioFileRecord,
    EventRecord,
    SessionFooter,
    SessionRecordWriter,
)


def test_session_record_writer_batches_fsync(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    fsynced: list[int] = []
    times = iter([0.0, 0.5, 2.0, 2.0, 2.0])
    monkeypatch.setattr(session_record.os, 'fsync', fsynced.append)
    monkeypatch.setattr(session_record.time, 'monotonic', lambda: next(times))
    writer = SessionRecordWriter(tmp_path / 'session-record.jsonl', started_at='start')

    writer.write(
        EventRecord(timestamp='event', type='key_pressed', key='g'),
    )
    writer.write(
        EventRecord(timestamp='event', type='key_pressed', key='h'),
    )
    writer.close()

    lines = (tmp_path / 'session-record.jsonl').read_text().splitlines()
    assert [json.loads(line)['type'] for line in lines] == [
        'header',
        'key_pressed',
        'key_pressed',
    ]
    assert len(fsynced) == 3


def test_session_record_writes_device_parameters(tmp_path: Path) -> None:
    writer = SessionRecordWriter(tmp_path / 'session-record.jsonl', started_at='start')

    writer.write(
        EventRecord(
            type='source_online',
            timestamp='online',
            source='Mic',
            clock_id='mic-clock',
            channel_count=2,
            sample_rate=48_000,
        )
    )
    writer.close()

    assert json.loads(writer.path.read_text().splitlines()[1]) == {
        'type': 'source_online',
        'timestamp': 'online',
        'source': 'Mic',
        'clock_id': 'mic-clock',
        'channel_count': 2,
        'sample_rate': 48_000,
    }


def test_session_record_preserves_channel_musician_snapshot(tmp_path: Path) -> None:
    assignments = {'Ext': [SourceMusician(musician='mike', channels=[1, 2])]}
    writer = SessionRecordWriter(
        tmp_path / 'session-record.jsonl',
        started_at='start',
        channel_musicians=assignments,
    )
    writer.close()

    assert session_record.read(writer.path).channel_musicians == assignments


def test_finalized_recording_preserves_musician_assignment_changes(
    tmp_path: Path,
) -> None:
    writer = SessionRecordWriter(
        tmp_path / 'session-record.jsonl',
        started_at='2026-09-04T12:00:00Z',
        channel_musicians={'X18': [SourceMusician(musician='mike', channels=[1, 2])]},
    )
    writer.write(
        EventRecord(
            type='musician_removed_from_channels',
            timestamp='2026-09-04T12:00:01Z',
            source='X18',
            value={'name': 'mike', 'channels': [2]},
        )
    )
    writer.write(
        EventRecord(
            type='musician_deleted',
            timestamp='2026-09-04T12:00:02Z',
            value={'name': 'mike', 'sources': ['X18']},
        )
    )
    writer.write(
        EventRecord(
            type='musician_assigned',
            timestamp='2026-09-04T12:00:03Z',
            source='X18',
            value=SourceMusician(musician='alex', channels=[1]).model_dump(),
        )
    )
    writer.write(
        EventRecord(
            type='musician_removed_from_channels',
            timestamp='2026-09-04T12:00:04Z',
            source='X18',
            value={'name': 'alex', 'channels': []},
        )
    )
    writer.write(SessionFooter(ended_at='2026-09-04T12:00:05Z', duration_seconds=5))
    writer.close()

    observations = read_recording(
        finalize_recording(writer.path)
    ).body.musician_assignments
    assert [o.observed_at for o in observations] == [
        '2026-09-04T12:00:00Z',
        '2026-09-04T12:00:01Z',
        '2026-09-04T12:00:02Z',
        '2026-09-04T12:00:03Z',
        '2026-09-04T12:00:04Z',
    ]
    assert [(o.musician, o.channels) for o in observations] == [
        ('mike', [1, 2]),
        ('mike', [1]),
        (None, []),
        ('alex', [1]),
        (None, []),
    ]


def test_session_record_writer_reports_fsync_errors(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    def fail_sync(fd: int) -> None:
        raise OSError('disk is unhappy')

    monkeypatch.setattr(session_record.os, 'fsync', fail_sync)
    writer = SessionRecordWriter(tmp_path / 'session-record.jsonl', started_at='start')

    assert 'disk is unhappy' in writer.errors[0]
    for _ in range(500):
        writer.write(EventRecord(timestamp='event', type='mark'))
    assert writer.sync_failures == 1
    writer.sync()
    assert len(writer.errors) == 1
    assert writer.sync_failures == 2
    monkeypatch.setattr(session_record.os, 'fsync', lambda fd: None)
    assert writer.close()
    assert 'disk is unhappy' in writer.errors[0]


def test_session_record_reader_ignores_truncated_final_line(tmp_path: Path) -> None:
    record = tmp_path / 'session-record.jsonl'
    record.write_text(
        '{"type":"header","version":4,"started_at":"start"}\n'
        '{"type":"key_pressed","timestamp":"event","key":"g"}\n'
        '{"type":'
    )

    result = session_record.read(record)

    assert result.started_at == 'start'
    assert result.events == [
        EventRecord(timestamp='event', type='key_pressed', key='g')
    ]
    assert 'truncated final line' in result.errors[0]


def test_session_record_reader_reports_bad_nonfinal_line(tmp_path: Path) -> None:
    record = tmp_path / 'session-record.jsonl'
    record.write_text(
        '{"type":"header","version":4,"started_at":"start"}\n'
        '{"type":\n'
        '{"type":"key_pressed","timestamp":"event","key":"g"}\n'
    )

    result = session_record.read(record)

    assert result.events == [
        EventRecord(timestamp='event', type='key_pressed', key='g')
    ]
    assert 'line 2' in result.errors[0]


def test_session_record_reader_keeps_file_lifecycle(tmp_path: Path) -> None:
    record = tmp_path / 'session-record.jsonl'
    record.write_text(
        '{"type":"header","version":4,"started_at":"start"}\n'
        '{"type":"file_started","media_type":"audio","clock_id":"audio","stream_id":"audio:test:1","format":"wav","timestamp":"start","path":"take.wav",'
        '"track_name":"1","source_channels":[1],"channels":1,'
        '"sample_rate":48000,"bit_depth":32}\n'
        '{"type":"file_finished","media_type":"audio","clock_id":"audio","stream_id":"audio:test:1","format":"wav","timestamp":"end","path":"take.wav",'
        '"track_name":"1","source_channels":[1],"channels":1,'
        '"sample_rate":48000,"bit_depth":32}\n'
        '{"type":"footer","ended_at":"end","duration_seconds":1}\n'
    )

    result = session_record.read(record)

    assert result.files == [
        AudioFileRecord(
            clock_id='audio',
            type='file_started',
            media_type='audio',
            timestamp='start',
            stream_id='audio:test:1',
            format='wav',
            path='take.wav',
            track_name='1',
            source_channels=[1],
            channels=1,
            sample_rate=48_000,
            bit_depth=32,
        ),
        AudioFileRecord(
            clock_id='audio',
            type='file_finished',
            media_type='audio',
            timestamp='end',
            stream_id='audio:test:1',
            format='wav',
            path='take.wav',
            track_name='1',
            source_channels=[1],
            channels=1,
            sample_rate=48_000,
            bit_depth=32,
        ),
    ]
    assert result.ended_at == 'end'
    assert result.duration_seconds == 1


def test_session_record_reader_rejects_untyped_media(tmp_path: Path) -> None:
    record = tmp_path / 'session-record.jsonl'
    record.write_text(
        '{"type":"header","version":4,"started_at":"start",'
        '"metadata":{"venue":"hall"}}\n'
        '{"type":"file_finished","timestamp":"end",'
        '"stream_id":"org.example.motion:stage","media_type":'
        '"org.example.motion-capture","path":"motion.bin",'
        '"format":"org.example.motion-v1","quantity_count":3,'
        '"metadata":{"components":["x","y","z"]}}\n'
        '{"type":"footer","ended_at":"end","duration_seconds":1}\n'
    )

    result = session_record.read(record)

    assert result.metadata == {'venue': 'hall'}
    assert result.files == []
    assert 'media_type' in result.errors[0]
