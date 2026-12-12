"""Session selection and transport state for recorded-audio playback."""

from collections.abc import Callable
from pathlib import Path
from queue import Empty, SimpleQueue

from ufor.recording import AudioStream

from recs.audio.playback import (
    PlaybackRunner,
    PlaybackTimeline,
    default_output_channels,
    parse_channels,
    select_stream,
)
from recs.base.errors import RecsError
from recs.daemon import gui_protocol
from recs.recording.read import find_recordings, read_recording, recording_path


class PlaybackControl:
    def __init__(
        self,
        recordings_root: Callable[[], Path],
        pause_recording: Callable[[], gui_protocol.RecordingState],
        resume_recording: Callable[[], object],
        publish: Callable[[gui_protocol.PlaybackState], None],
        warning: Callable[[str], None],
    ) -> None:
        self.recordings_root = recordings_root
        self.pause_recording = pause_recording
        self.resume_recording = resume_recording
        self.publish = publish
        self.warning = warning
        self.runner: PlaybackRunner | None = None
        self.resume_after_playback = False
        self._results: SimpleQueue[str | None] = SimpleQueue()
        self.session_paths: list[Path] = []
        self.session_index: int | None = None
        self.path: Path | None = None
        self.source: str | None = None
        self.channel: str | None = None
        self.output_channel: str | None = None

    def play(self, request: gui_protocol.PlaySession) -> gui_protocol.PlaybackState:
        paths = self._sessions()
        index = len(paths) + request.session
        if not 0 <= index < len(paths):
            raise RecsError(
                f'No session {request.session}; use -1 for the latest of '
                f'{len(paths)} available session(s)'
            )
        return self._play_at(request, paths, index)

    def _play_at(
        self, request: gui_protocol.PlaySession, paths: list[Path], index: int
    ) -> gui_protocol.PlaybackState:
        score_path = paths[index]
        if not score_path.is_file():
            raise RecsError(f'Playback session no longer exists: {score_path}')
        score = read_recording(score_path)
        stream = select_stream(score, request.source, request.channel)
        output = (
            parse_channels(request.output_channel, 'output channel')
            if request.output_channel is not None
            else default_output_channels(len(stream.stream.channels))
        )
        if len(output) != len(stream.stream.channels):
            raise RecsError(
                'Output channel count must match the selected recorded channel count'
            )
        timeline = PlaybackTimeline(score_path.parent, score, stream)
        self.stop()
        self.session_paths = paths
        self.session_index = index
        self.path = score_path
        self.source = stream.source_name or stream.source_id
        self.channel = stream.track_name or _stream_channel(stream)
        self.output_channel = _channel_text(output)
        self.resume_after_playback = not self.pause_recording().was_paused
        try:
            results: SimpleQueue[str | None] = SimpleQueue()
            self._results = results
            runner = PlaybackRunner(
                timeline,
                output,
                lambda: results.put(None),
                results.put,
            )
            runner.start()
        except (OSError, RuntimeError, RecsError):
            resume_after_playback = self.resume_after_playback
            self.resume_after_playback = False
            try:
                timeline.close()
            finally:
                if resume_after_playback:
                    self.resume_recording()
            raise
        self.runner = runner
        return self._publish()

    def stop(self, *, resume: bool = True) -> gui_protocol.PlaybackState:
        if self.runner is None:
            return self._publish()
        if self.runner.stop() is False:
            raise RecsError('Playback output did not stop before shutdown deadline')
        if not resume:
            self.resume_after_playback = False
        return self._finished()

    def poll(self) -> None:
        """Apply completion only after the output worker has exited."""
        if self.runner is not None and self.runner.closed:
            self._finished()

    def pause(self) -> gui_protocol.PlaybackState:
        if self.runner is None:
            raise RecsError('No playback is active')
        self.runner.pause()
        return self._publish()

    def resume(self) -> gui_protocol.PlaybackState:
        if self.runner is None:
            raise RecsError('No playback is active')
        self.runner.resume()
        return self._publish()

    def jump(self, seconds: float) -> gui_protocol.PlaybackState:
        if self.runner is None:
            raise RecsError('No playback is active')
        self.runner.jump(seconds)
        return self._publish()

    def jump_session(self, offset: int) -> gui_protocol.PlaybackState:
        if self.session_index is None:
            raise RecsError('No session is selected for playback')
        target = self.session_index + offset
        if not 0 <= target < len(self.session_paths):
            raise RecsError('Requested session is outside the available range')
        return self._play_at(
            gui_protocol.PlaySession(
                type='play_session',
                session=target - len(self.session_paths),
                source=self.source,
                channel=self.channel,
                output_channel=self.output_channel,
            ),
            self.session_paths,
            target,
        )

    def state(self) -> gui_protocol.PlaybackState:
        if self.runner is None:
            return gui_protocol.PlaybackState(type='playback_state', state='waiting')
        return gui_protocol.PlaybackState(
            type='playback_state',
            state='paused' if self.runner.paused else 'playing',
            session=(self.session_index or 0) - len(self.session_paths),
            path=str(self.path),
            source=self.source,
            channel=self.channel,
            output_channel=self.output_channel,
            position_seconds=self.runner.seconds,
            duration_seconds=self.runner.timeline.duration,
        )

    def _sessions(self) -> list[Path]:
        root = self.recordings_root()
        records = find_recordings(recording_path(root))
        sessions: list[tuple[str, Path]] = []
        for path in sorted(records):
            try:
                score = read_recording(path)
            except RecsError as error:
                self.warning(str(error))
                continue
            if score.body.state == 'sealed':
                sessions.append((score.body.started_at or '', path))
        if not sessions:
            raise RecsError(f'No completed sessions under {root}')
        return [path for _, path in sorted(sessions)]

    def _finished(self) -> gui_protocol.PlaybackState:
        try:
            message = self._results.get_nowait()
        except Empty:
            message = None
        if message is not None:
            self.warning(f'Playback stopped: {message}')
        self.runner = None
        if self.resume_after_playback:
            self.resume_after_playback = False
            self.resume_recording()
        return self._publish()

    def _publish(self) -> gui_protocol.PlaybackState:
        state = self.state()
        self.publish(state)
        return state


def _channel_text(channels: tuple[int, ...]) -> str:
    return '-'.join(str(channel) for channel in channels)


def _stream_channel(stream: AudioStream) -> str:
    return '-'.join(channel.rsplit('-', 1)[-1] for channel in stream.stream.channels)
