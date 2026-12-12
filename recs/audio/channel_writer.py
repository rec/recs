import contextlib
import math
import time
from collections import deque
from collections.abc import Iterable, Sequence
from datetime import datetime
from functools import partial
from pathlib import Path
from threading import Lock
from typing import override

from numpy.typing import NDArray
from soundfile import SoundFile, SoundFileError
from threa import Runnable
from ufor.encoding import Format, Subtype
from ufor.recording import AudioSpan
from ufor.time import TickRange

from recs.base.memory import array_owners_bytes
from recs.base.state import ChannelState
from recs.base.types import Active
from recs.cfg import path_pattern, time_settings, track_names
from recs.cfg.cfg import Cfg
from recs.cfg.file_source import FileSource
from recs.cfg.track import Track
from recs.cfg.track_names import SourceTrackNames
from recs.misc import file_list

from .block import Block, Blocks
from .file_opener import FileOpener
from .header_size import header_size
from .meter import VolumeMeter

URL = 'https://github.com/rec/recs'

BUFFER = 0x80
MAX_WAV_SIZE = 0x1_0000_0000 - BUFFER

WAV_SAMPLE_BYTES = {
    Subtype.pcm_s8: 1,
    Subtype.pcm_u8: 1,
    Subtype.pcm_16: 2,
    Subtype.pcm_24: 3,
    Subtype.pcm_32: 4,
    Subtype.float: 4,
    Subtype.double: 8,
}


class TimedBlock(Block):
    start_frame: int
    timestamp: float
    sample_rate: int

    @override
    def __getitem__(self, index: int | slice) -> 'TimedBlock':
        start = index if isinstance(index, int) else index.indices(len(self))[0]
        return TimedBlock(
            block=self.block[index],
            start_frame=self.start_frame + start,
            timestamp=self.timestamp + start / self.sample_rate,
            sample_rate=self.sample_rate,
        )


class ChannelWriter(Runnable):
    bytes_in_file: int = 0

    frames_in_file: int = 0
    frames_written: int = 0  # Used elsewhere

    largest_file_size: int = 0
    longest_file_frames: int = 0

    timestamp: float = 0
    timeline_frame: int = 0
    max_write_seconds: float = 0.0
    quiet_frames: int = 0

    _sfs: Sequence[SoundFile] = ()

    @property
    def active(self) -> Active:
        return Active.active if self._sfs else Active.inactive

    @property
    def active_files(self) -> list[Path]:
        return self.created_files[-len(self._sfs) :] if self._sfs else []

    def __init__(
        self,
        cfg: Cfg,
        times: time_settings.TimeSettings[int],
        track: Track,
        session_directory: Path | None = None,
    ) -> None:
        super().__init__()

        self.cfg = cfg
        self.write_audio = cfg.general.writes_files
        self.metadata = cfg.metadata_dict
        self.session_directory = session_directory
        self.output_path_pattern = _output_path_pattern(cfg, session_directory)
        self.times = times
        self.track = track
        self.noise_floor = _noise_floor(cfg, track)
        self.track_names: SourceTrackNames = {}

        self._blocks = Blocks[TimedBlock]()
        self._recovery_blocks: deque[TimedBlock] = deque()
        self._recovery_frames = 0
        self._last_flush_time: float | None = None
        self._frames_since_flush = 0
        self._lock = Lock()
        self.suppressed_frames = 0
        self.max_flush_seconds = 0.0

        if track.source.format is None or 'formats' in cfg.model_fields_set:
            self.formats = cfg.audio.formats
        else:
            self.formats = [track.source.format]

        subtype = cfg.audio.subtype

        self.files_written = file_list.FileList()
        self.created_files: list[Path] = []
        self.file_end_frames: dict[Path, int] = {}
        self.file_end_timestamps: dict[Path, float] = {}
        self.file_start_frames: dict[Path, int] = {}
        self.file_start_timestamps: dict[Path, float] = {}
        self.file_trigger_frames: dict[Path, int] = {}
        self.file_spans: dict[Path, list[AudioSpan]] = {}
        self.observed_ranges: list[TickRange] = []
        self.finished_files: set[Path] = set()
        self._retain_short = False
        self.discarded_files: set[Path] = set()
        self.discarded_spans: list[AudioSpan] = []
        self.frame_size = 0
        self.longest_file_frames = _longest_file_frames(times)

        opener = partial(
            FileOpener,
            channels=len(track.channels),
            samplerate=track.source.samplerate,
            subtype=subtype,
        )

        self.openers = [opener(format=f) for f in self.formats]
        self._volume = VolumeMeter(times.moving_average_time)
        self.reported_size = 0

        def size(f: str) -> int:
            return (
                MAX_WAV_SIZE
                if f == Format.wav and not self.cfg.recording.infinite_length
                else 0
            )

        self.largest_file_size = max(0, *(size(f) for f in self.formats))

    def set_track_names(self, names: SourceTrackNames) -> None:
        self.track_names = names

    def set_cfg(self, cfg: Cfg, times: time_settings.TimeSettings[int]) -> None:
        self.cfg = cfg
        self.write_audio = cfg.general.writes_files
        self.metadata = cfg.metadata_dict
        self.output_path_pattern = _output_path_pattern(cfg, self.session_directory)
        self.times = times
        self.noise_floor = _noise_floor(cfg, self.track)
        self.longest_file_frames = _longest_file_frames(times)

    def set_session_directory(self, session_directory: Path) -> None:
        self.session_directory = session_directory
        self.output_path_pattern = _output_path_pattern(self.cfg, session_directory)

    def to_block(self, array: NDArray) -> Block:
        samples = array[:, self.track.slice]
        # A retained view of a single pair can pin an entire multichannel input.
        if self.write_audio and samples.shape[1] < array.shape[1]:
            samples = samples.copy()
        return Block(block=samples)

    def receive_update(
        self,
        block: Block,
        timestamp: float,
        should_record: bool | None = None,
        timeline_frame: int = 0,
    ) -> ChannelState:
        with self._lock:
            if should_record is None:
                should_record = self.should_record(block)
            return self._receive_block(block, timestamp, should_record, timeline_frame)

    def should_record(self, block: Block) -> bool:
        return (
            self.times.record_everything
            or block.volume >= time_settings.db_to_amplitude(self.noise_floor)
        )

    @override
    def stop(self) -> None:
        with self._lock:
            if self.stopped:
                return
            self.running = False
            self._write_and_close(stopping=True)
            self.stopped = True

    def stop_after_write_error(self) -> None:
        with self._lock:
            self.running = False
            sfs, self._sfs = self._sfs, ()
            for sf in sfs:
                with contextlib.suppress(OSError, SoundFileError):
                    sf.close()
            self.stopped = True

    def retain_unwritten(
        self, block: Block, start_frame: int, timestamp: float
    ) -> None:
        """Keep the current window when an earlier writer failed mid-batch."""
        self._blocks.append(
            TimedBlock(
                block=block.block,
                start_frame=start_frame,
                timestamp=timestamp,
                sample_rate=self.track.source.samplerate,
            )
        )

    def replay_to(self, replacement: 'ChannelWriter') -> None:
        blocks = list(self._recovery_blocks)
        end = blocks[-1].start_frame + len(blocks[-1]) if blocks else 0
        for block in self._blocks.blocks:
            if block.start_frame + len(block) > end:
                blocks.append(block[max(0, end - block.start_frame) :])
        if not blocks:
            return
        for block in blocks:
            begin = block.start_frame
            end = begin + len(block)
            if (
                replacement.observed_ranges
                and replacement.observed_ranges[-1].end == begin
            ):
                replacement.observed_ranges[-1] = TickRange(
                    start=replacement.observed_ranges[-1].start, end=end
                )
            else:
                replacement.observed_ranges.append(TickRange(start=begin, end=end))
            replacement.timeline_frame = end
            replacement.timestamp = (
                block.timestamp + len(block) / self.track.source.samplerate
            )
        replacement._write_blocks(blocks, retain_short=True)

    def _close(self) -> None:
        sfs, self._sfs = self._sfs, ()
        self._last_flush_time = None
        self._frames_since_flush = 0
        for index, sf in enumerate(sfs):
            try:
                retain = (
                    self.times.record_everything
                    or self._retain_short
                    or (sf.frames and sf.frames >= self.times.shortest_file_time)
                )
                sf.close()
            except (OSError, SoundFileError):
                self._sfs = sfs[index:]
                raise
            if retain:
                self.finished_files.add(Path(sf.name))
            else:
                with contextlib.suppress(OSError):
                    Path(sf.name).unlink()
                self._discard_file(Path(sf.name))
        self.files_written.finish()

    def _open(
        self, start_frame: int, timestamp: float, trigger_frame: int | None = None
    ) -> Sequence[SoundFile]:
        date = datetime.fromtimestamp(timestamp).isoformat()
        index = 1 + len(self.created_files)
        metadata = {'date': date, 'software': URL, 'tracknumber': str(index)}
        metadata |= self.metadata

        # libsndfile may add chunks such as FACT and PEAK for floating-point WAV.
        self.bytes_in_file = (
            header_size(metadata, Format.wav) + BUFFER if self.largest_file_size else 0
        )
        self.frames_in_file = 0

        if name := track_names.track_name(self.track_names, self.track):
            path = self.output_path_pattern.make_track_name_path(
                name, self.track, self.cfg.aliases, timestamp, index
            )
        else:
            path = self.output_path_pattern.make_path(
                self.track, self.cfg.aliases, timestamp, index
            )
        with contextlib.ExitStack() as cleanup:
            sfs = []
            for opener in self.openers:
                sf = opener.create(metadata, path, self.file_start_frames)
                cleanup.callback(Path(sf.name).unlink, missing_ok=True)
                cleanup.callback(sf.close)
                sfs.append(sf)
                if opener.format == Format.wav:
                    self.frame_size = (
                        WAV_SAMPLE_BYTES.get(sf.subtype.lower(), 8) * sf.channels
                    )
                    if self.largest_file_size:
                        self.bytes_in_file += 8 * sf.channels
            cleanup.pop_all()
        paths = [Path(sf.name) for sf in sfs]
        self.file_start_frames.update(dict.fromkeys(paths, start_frame))
        self.file_start_timestamps.update(dict.fromkeys(paths, timestamp))
        if trigger_frame is not None:
            self.file_trigger_frames.update(dict.fromkeys(paths, trigger_frame))
        self.file_end_frames.update(dict.fromkeys(paths, start_frame))
        self.file_end_timestamps.update(dict.fromkeys(paths, timestamp))
        self.file_spans.update({p: [] for p in paths})
        self._retain_short = False
        self.files_written.extend(paths)
        self.created_files.extend(paths)
        self._last_flush_time = None
        self._frames_since_flush = 0
        return sfs

    def _discard_file(self, path: Path) -> None:
        self.discarded_files.add(path)
        self.discarded_spans.extend(self.file_spans.get(path, []))
        self.suppressed_frames += sum(s.count for s in self.file_spans.get(path, []))
        self.files_written.remove_path(path)
        self.file_end_frames.pop(path, None)
        self.file_end_timestamps.pop(path, None)
        self.file_spans.pop(path, None)

    def _receive_block(
        self,
        block: Block,
        timestamp: float,
        should_record: bool,
        timeline_frame: int = 0,
    ) -> ChannelState:
        previous_count = len(self.files_written)
        previous_written = self.frames_written
        previous_frame = self.timeline_frame
        self.timestamp = timestamp
        self.timeline_frame = timeline_frame or self.timeline_frame + len(block)
        if previous_frame and self.timeline_frame - len(block) != previous_frame:
            should_record = True
        self._volume.accumulate(block)

        if self.write_audio and (self._sfs or not self.stopped):
            begin = self.timeline_frame - len(block)
            if self.observed_ranges and self.observed_ranges[-1].end == begin:
                self.observed_ranges[-1] = TickRange(
                    start=self.observed_ranges[-1].start, end=self.timeline_frame
                )
            elif len(block):
                self.observed_ranges.append(
                    TickRange(start=begin, end=self.timeline_frame)
                )
            self._blocks.append(
                TimedBlock(
                    block=block.block,
                    start_frame=self.timeline_frame - len(block),
                    timestamp=timestamp - len(block) / self.track.source.samplerate,
                    sample_rate=self.track.source.samplerate,
                )
            )

            if should_record:
                trigger_frame = None
                if not self._sfs:  # Record some quiet before the first block
                    length = self.times.quiet_before_start + len(self._blocks[-1])
                    self.suppressed_frames += sum(
                        len(b) for b in self._blocks.clip(length, from_start=True)
                    )
                    if (
                        not self.times.record_everything
                        and block.volume
                        >= time_settings.db_to_amplitude(self.noise_floor)
                    ):
                        trigger_frame = self.timeline_frame - len(block)

                self._write_blocks(
                    self._blocks.blocks, trigger_frame, retain_short=True
                )
                self._blocks.clear()
                self.quiet_frames = 0
            else:
                self.quiet_frames += len(block)
                if not self._sfs:
                    self.suppressed_frames += sum(
                        len(b)
                        for b in self._blocks.clip(
                            self.times.quiet_before_start, from_start=True
                        )
                    )
                self._flush_if_due()

            quiet_limit = max(
                self.times.stop_after_quiet,
                self.times.quiet_before_start + self.times.quiet_after_end,
            )
            if self.stopped or self.quiet_frames > quiet_limit:
                self._write_and_close()

        size = self.files_written.cached_total_size
        delta = size - self.reported_size
        self.reported_size = size
        return ChannelState(
            file_count=len(self.files_written) - previous_count,
            file_size=delta,
            max_amp=max(block.max) / block.scale,
            min_amp=min(block.min) / block.scale,
            is_active=bool(self._sfs),
            max_write_seconds=self.max_write_seconds,
            recorded_time=(self.frames_written - previous_written)
            / self.track.source.samplerate,
            timestamp=self.timestamp,
            volume=self._volume.mean().tolist(),
            write_requested=should_record,
        )

    def _write_and_close(self, stopping: bool = False) -> None:
        quiet = self._blocks.duration
        written = 0
        if self._sfs:
            # Write the quiet immediately following sound, retaining the latest
            # quiet separately for the next file's preroll.
            trailing = Blocks[TimedBlock](
                blocks=list(self._blocks.blocks), duration=self._blocks.duration
            )
            trailing.clip(self.times.quiet_after_end, from_start=False)
            if trailing.blocks:
                self._write_blocks(trailing.blocks)
            written = trailing.duration
            self._blocks.clip(self.times.quiet_before_start, from_start=True)
            if not stopping:
                self.suppressed_frames += max(
                    0, quiet - written - self._blocks.duration
                )
        if stopping:
            self.suppressed_frames += quiet - written
            self._blocks.clear()
        self._close()

    def _write_blocks(
        self,
        blox: Iterable[TimedBlock],
        trigger_frame: int | None = None,
        retain_short: bool = False,
    ) -> None:
        for block in blox:
            self._remember_recovery_block(block)
            remaining = block
            while len(remaining):
                if self._sfs and self._file_capacity(len(remaining)) <= 0:
                    self._close()
                if not self._sfs:
                    self._sfs = self._open(
                        remaining.start_frame, remaining.timestamp, trigger_frame
                    )
                    trigger_frame = None
                count = self._file_capacity(len(remaining))
                if count <= 0:
                    raise ValueError('Audio file header leaves no room for samples')
                if retain_short:
                    self._retain_short = True
                if count == len(remaining):
                    self._write_piece(remaining)
                    break
                self._write_piece(remaining[:count])
                remaining = remaining[count:]

    def _file_capacity(self, requested: int) -> int:
        if self.longest_file_frames:
            requested = min(requested, self.longest_file_frames - self.frames_in_file)
        if self.largest_file_size:
            available = self.largest_file_size - self.bytes_in_file
            requested = min(requested, available // self.frame_size)
        return requested

    def _write_piece(self, b: TimedBlock) -> None:
        paths = self.active_files
        for sf, path in zip(self._sfs, paths, strict=True):
            start = time.monotonic()
            sf.write(b.block)
            self.max_write_seconds = max(
                self.max_write_seconds, time.monotonic() - start
            )
            spans = self.file_spans[path]
            if spans and spans[-1].start + spans[-1].count == b.start_frame:
                spans[-1] = spans[-1].model_copy(
                    update={'count': spans[-1].count + len(b)}
                )
            else:
                spans.append(
                    AudioSpan(
                        asset_start=self.frames_in_file,
                        start=b.start_frame,
                        count=len(b),
                    )
                )
        end_frame = b.start_frame + len(b)
        end_timestamp = b.timestamp + len(b) / self.track.source.samplerate
        for path in paths:
            self.file_end_frames[path] = end_frame
            self.file_end_timestamps[path] = end_timestamp

        self.frames_in_file += len(b)
        self.frames_written += len(b)
        self.bytes_in_file += len(b) * self.frame_size
        self._frames_since_flush += len(b)
        self._flush_if_due()

    def retained_audio_bytes(self) -> dict[str, int]:
        return {
            'preroll_and_quiet': array_owners_bytes(
                b.block for b in self._blocks.blocks
            ),
            'recovery': array_owners_bytes(b.block for b in self._recovery_blocks),
        }

    def _remember_recovery_block(self, block: TimedBlock) -> None:
        limit = math.ceil(
            (self.cfg.recording.flush_time + self.cfg.recording.flush_overlap_time)
            * self.track.source.samplerate
        )
        if not limit:
            return
        if isinstance(self.track.source, FileSource):
            block = TimedBlock(
                block=block.block.copy(),
                start_frame=block.start_frame,
                timestamp=block.timestamp,
                sample_rate=block.sample_rate,
            )
        self._recovery_blocks.append(block)
        self._recovery_frames += len(block)
        while self._recovery_frames > limit:
            first = self._recovery_blocks[0]
            excess = self._recovery_frames - limit
            if excess >= len(first):
                self._recovery_blocks.popleft()
                self._recovery_frames -= len(first)
            else:
                self._recovery_blocks[0] = TimedBlock(
                    block=first.block[excess:],
                    start_frame=first.start_frame + excess,
                    timestamp=first.timestamp + excess / self.track.source.samplerate,
                    sample_rate=first.sample_rate,
                )
                self._recovery_frames = limit

    def _flush_if_due(self) -> None:
        if not self._sfs or not self._frames_since_flush:
            return
        now = time.monotonic()
        if self._last_flush_time is None:
            self._last_flush_time = now
        interval = self.cfg.recording.flush_time
        if now - self._last_flush_time < interval and (
            isinstance(self.track.source, FileSource)
            or self._frames_since_flush
            < math.ceil(interval * self.track.source.samplerate)
        ):
            return
        for sf in self._sfs:
            started = time.monotonic()
            sf.flush()
            self.max_flush_seconds = max(
                self.max_flush_seconds, time.monotonic() - started
            )
        self._frames_since_flush = 0
        self._last_flush_time = time.monotonic()


def _noise_floor(cfg: Cfg, track: Track) -> float:
    floors = cfg.recording.channel_noise_floors.get(track.source.key, {})
    if (noise_floor := floors.get(track.name)) is not None:
        return noise_floor
    return cfg.recording.noise_floor


def _output_path_pattern(
    cfg: Cfg, session_directory: Path | None
) -> path_pattern.PathPattern:
    if session_directory is None:
        return cfg.output_path_pattern
    media_directory = Path(*session_directory.parts[-5:])
    if session_directory.parent.name != 'audio':
        media_directory /= 'audio'
    return cfg.path_pattern(
        cfg.directory.output_directory,
        media_directory=media_directory.as_posix(),
    )


def _longest_file_frames(times: time_settings.TimeSettings[int]) -> int:
    if times.record_everything:
        return 0
    return times.longest_file_time
