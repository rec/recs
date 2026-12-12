from collections.abc import Iterator, Sequence

from recs.base.errors import RecsError

from . import hash_cmp
from .device import InputDevice
from .source import Source


class Track(hash_cmp.HashCmp):
    name: str

    def __init__(self, source: Source, channel: str | tuple[int, ...] = ()) -> None:
        self.source = source

        channels = channel or ()
        if isinstance(channels, str):
            self.channels = _channels(channels, source.name, source.channels)
        else:
            if channels:
                validate_channels(channels, source.channels)
            self.channels = channels

        self._key = source.key, self.channels

        if self.channels:
            a, b = self.channels[0], self.channels[-1]
            self.slice = slice(a - 1, b)
            self.name = f'{a}' if a == b else f'{a}-{b}'

        else:
            self.slice = slice(0)
            self.name = ''

    def __str__(self) -> str:
        if self.channels:
            return f'{self.source.name} + {self.name}'
        return self.source.name

    def __repr__(self) -> str:
        return f"Track('{self}')"


def validate_channels(channels: Sequence[int], maximum: int) -> None:
    if len(channels) not in (1, 2):
        raise RecsError('Only mono or stereo are supported')
    if channels[0] <= 0:
        raise RecsError('Channels must be positive')
    if len(channels) == 2 and channels[1] != channels[0] + 1:
        raise RecsError('Stereo channels must be adjacent and in order')
    if channels[-1] > maximum:
        suffix = 's' if maximum != 1 else ''
        raise RecsError(f'Device has only {maximum} channel{suffix}')


def _channels(channel: str, device_name: str, max_channels: int) -> tuple[int, ...]:
    try:
        split = channel.split('-')
        try:
            channels = tuple(int(i) for i in split)
        except ValueError:
            raise ValueError('Channels must be numbers') from None

        validate_channels(channels, max_channels)
        return channels

    except ValueError as e:
        msg = f'{e.args[0]}: device={device_name}, channel={channel}'
        raise RecsError(msg) from None


def source_track(
    d: InputDevice, exc: Sequence[Track] = (), inc: Sequence[Track] = ()
) -> Iterator[Track]:
    if Track(d) in exc:
        return

    excs = [i for i in exc if d.key == i.source.key]
    incs = [i for i in inc if d.key == i.source.key]
    if inc and not incs:
        return

    excluded = {c for t in excs for c in t.channels}
    explicit = [t for t in incs if t.channels]
    if explicit:
        selected: set[int] = set()
        for track in explicit:
            channels = tuple(c for c in track.channels if c not in excluded)
            if selected.intersection(channels):
                raise RecsError(f'Tracks cannot share channels: {track}')
            selected.update(channels)
            if channels:
                yield Track(d, channels)
        return

    for first in range(1, d.channels + 1, 2):
        channels = tuple(
            c for c in (first, first + 1) if c <= d.channels and c not in excluded
        )
        if channels:
            yield Track(d, channels)
