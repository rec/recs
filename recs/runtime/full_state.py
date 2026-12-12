from collections.abc import Iterable, Iterator, Mapping, Sequence
from time import monotonic
from typing import Any

from recs.base import state, times
from recs.base.types import Active
from recs.cfg.aliases import Aliases
from recs.cfg.source import Source
from recs.cfg.track import Track


class FullState:
    def __init__(
        self,
        tracks: Sequence[tuple[Source, Sequence[Track]]],
        aliases: Aliases | None = None,
    ) -> None:
        self.state: dict[str, dict[str, state.ChannelState]] = {}
        self.source_names: dict[str, str] = {}
        self.track_names: dict[tuple[str, str], str] = {}
        self.default_track_names: dict[tuple[str, str], str] = {}
        self.capture_observed: dict[str, dict[str, float]] = {}
        self.online: set[str] = set()
        self.total = state.ChannelState()
        self.start_time = times.timestamp()
        for source, source_tracks in tracks:
            self.add_source(source, source_tracks, aliases)

    def add_source(
        self,
        source: Source,
        tracks: Sequence[Track],
        aliases: Aliases | None = None,
    ) -> None:
        def track_state(tr: Sequence[Track]) -> dict[str, state.ChannelState]:
            return {i.name: state.ChannelState() for i in tr}

        self.state[source.key] = track_state(tracks)
        self.capture_observed[source.key] = {}
        self.source_names[source.key] = (
            aliases.display_name(source) if aliases else source.name
        )
        for track in tracks:
            key = source.key, track.name
            label = aliases.display_name(track) if aliases else track.name
            self.default_track_names[key] = self.track_names[key] = label

    def replace_source(
        self,
        source: Source,
        tracks: Sequence[Track],
        aliases: Aliases | None = None,
    ) -> None:
        for name in self.state.get(source.key, {}):
            self.track_names.pop((source.key, name), None)
            self.default_track_names.pop((source.key, name), None)
        self.add_source(source, tracks, aliases)

    def set_track_names(self, names: dict[str, dict[str, int]]) -> None:
        self.track_names = self.default_track_names.copy()
        for source_key, tracks in self.state.items():
            for track_name in tracks:
                for name, channel in names.get(source_key, {}).items():
                    if channel in _track_channels(track_name):
                        self.track_names[source_key, track_name] = name
                        break

    @property
    def elapsed_time(self) -> float:
        return times.timestamp() - self.start_time

    def update(self, state: Mapping[str, Mapping[str, state.ChannelState]]) -> None:
        now = monotonic()
        for source_key, source_state in state.items():
            for channel_name, channel_state in source_state.items():
                if channel_state.write_requested is not None:
                    self.capture_observed[source_key][channel_name] = now
                self.state[source_key][channel_name] += channel_state
                self.total += channel_state
                if '-' in channel_name:
                    # This is a stereo channel, so count it again
                    self.total.recorded_time += channel_state.recorded_time

    def set_online(self, source_keys: Iterable[str]) -> None:
        self.online = set(source_keys) & self.state.keys()
        for source_key in self.state.keys() - self.online:
            for channel_state in self.state[source_key].values():
                channel_state.is_active = False
                channel_state.volume = []

    def rows(self) -> Iterator[dict[str, Any]]:
        now = monotonic()
        yield {
            'time': self.elapsed_time,
            'recorded': self.total.recorded_time,
            'file_size': self.total.file_size,
            'file_count': self.total.file_count,
        }

        for source_key, source_state in self.state.items():
            active = Active.active if source_key in self.online else Active.offline
            yield {
                'device': self.source_names[source_key],
                'source_key': source_key,
                'on': active,
            }

            for c, s in source_state.items():
                volume = len(s.volume) and sum(s.volume) / len(s.volume)
                captured_at = self.capture_observed[source_key].get(c)
                yield {
                    'channel': self.track_names[(source_key, c)],
                    'channels': _track_channels(c),
                    'on': Active.active if s.is_active else Active.inactive,
                    'recorded': s.recorded_time,
                    'file_size': s.file_size,
                    'file_count': s.file_count,
                    'signal': volume,
                    'volume': volume,
                    'capture_age_seconds': None
                    if captured_at is None
                    else now - captured_at,
                    'write_requested': s.write_requested,
                }

    def db_ranges(self) -> dict[str, float]:
        items = self.state.items()
        d = {f'{k} - {k2}': v2.db_range for k, v in items for k2, v2 in v.items()}
        return d | {'(all)': self.total.db_range}


def _track_channels(track_name: str) -> list[int]:
    return [int(channel) for channel in track_name.split('-') if channel]
