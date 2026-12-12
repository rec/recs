import pytest

from recs.base.errors import RecsError
from recs.cfg import device, settings
from recs.cfg.cfg import Cfg
from recs.cfg.track import source_track
from recs.runtime.device_lifecycle import DeviceLifecycle
from recs.runtime.source_tracks import source_tracks


def _device_tracks(alias=(), exclude=(), include=()):
    cfg = Cfg(alias=alias, exclude=exclude, include=include)
    d = source_tracks(cfg)
    actual = {k.name.split()[0].lower(): v for k, v in d}
    return actual, cfg.aliases.to_track


def test_exclusion_splits_explicit_pair_and_removes_mono(mock_devices: object) -> None:
    actual, to_track = _device_tracks(
        alias=['Pair = ext + 1-2'],
        include=['Pair', 'ext+3'],
        exclude=['ext+2', 'ext+3'],
    )
    assert actual == {'ext': [to_track('ext+1')]}
    with pytest.raises(RecsError, match='share channels'):
        _device_tracks(include=['ext+1-2', 'ext+2'])


@pytest.mark.parametrize(
    'layout', [[[1, 3], [2]], [[2, 1], [3]], [[], [1, 2], [3]], [[1, 2], [2, 3]]]
)
def test_capture_rejects_malformed_saved_tracks(
    mock_devices: object, layout: list[list[int]]
) -> None:
    cfg = Cfg(include=['ext'])
    source, _ = next(source_tracks(cfg))
    saved = [settings.TrackSettings(channels=c) for c in layout]
    with pytest.raises(RecsError, match='invalid saved channel layout'):
        DeviceLifecycle.initial_tracks(cfg, {source.key: saved})


def test_empty__device_tracks(mock_devices):
    actual, to_track = _device_tracks()
    expected = {
        'ext': [
            to_track('ext + 1-2'),
            to_track('ext + 3'),
        ],
        'flower': [
            to_track('flower + 1-2'),
            to_track('flower + 3-4'),
            to_track('flower + 5-6'),
            to_track('flower + 7-8'),
            to_track('flower + 9-10'),
        ],
        'mic': [to_track('mic + 1')],
    }
    assert actual == expected


def test_no_devices_have_no_tracks(monkeypatch):
    monkeypatch.setattr(device, 'query_devices', lambda: [])

    assert list(source_tracks(Cfg())) == []


def test_missing_included_devices_have_no_tracks(mock_devices):
    assert list(source_tracks(Cfg(include=['XR18', 'Not connected']))) == []


def test_missing_included_devices_do_not_hide_present_matches(mock_devices):
    tracks = list(source_tracks(Cfg(include=['Mic', 'XR18', 'Not connected'])))

    assert [source.name for source, _ in tracks] == ['Mic']


def test_device_tracks_inc(mock_devices):
    aliases = 'e', 'Main = fl + 1', 'mai=Mic'
    actual, to_track = _device_tracks(aliases, include=['Main'])
    expected = {
        'flower': [to_track('flower + 1')],
    }
    assert actual == expected


def test_device_tracks_exc(mock_devices):
    aliases = 'x = e', 'Main = fl + 1', 'mai=Mic'
    actual, to_track = _device_tracks(aliases, exclude=('x', 'Main'))
    expected = {
        'flower': [
            to_track('flower + 2'),
            to_track('flower + 3-4'),
            to_track('flower + 5-6'),
            to_track('flower + 7-8'),
            to_track('flower + 9-10'),
        ],
        'mic': [to_track('mic + 1')],
    }
    assert actual == expected


def test_device_tracks_inc_exc(mock_devices):
    aliases = 'e', 'Main = fl + 1', 'mai=Mic'
    actual, to_track = _device_tracks(aliases, include=['e'], exclude=['e + 2'])
    expected = {
        'ext': [
            to_track('ext + 1'),
            to_track('ext + 3'),
        ],
    }
    assert actual == expected


def test_device_tracks_inc_exc2(mock_devices):
    aliases = 'e', 'Main = fl + 1', 'mai=Mic'
    actual, to_track = _device_tracks(aliases, include=['e+1', 'e + 2-3'])
    expected = {
        'ext': [
            to_track('ext + 1'),
            to_track('ext + 2-3'),
        ],
    }
    assert actual == expected


def test_device_track_inc(mock_devices):
    cfg = Cfg(alias=('x = e', 'Main = fl + 1', 'mai=Mic'))
    exc = cfg.aliases.to_tracks(('x', 'Main'))

    track = cfg.aliases.to_track('mic + 1')
    actual = list(source_track(track.source, exc=exc))
    expected = [track]
    assert actual == expected
