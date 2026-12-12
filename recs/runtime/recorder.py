import json
import os
import sys
import uuid
from collections.abc import Iterator, Sequence
from contextlib import suppress
from pathlib import Path
from time import monotonic
from typing import cast

from reccy.runtime import logging
from reccy.runtime.claims import ResourceClaim
from threa import HasThread, Runnable, Runnables

from recs.base import times
from recs.base.errors import ErrorRecord, RecsError
from recs.base.signals import handle_termination_signals
from recs.base.waveform import WaveformBatchData, WaveformLayoutData
from recs.cfg import settings
from recs.cfg.cfg import Cfg
from recs.cfg.file_source import FileSource
from recs.cfg.source import Source
from recs.cfg.track import Track
from recs.daemon import external_ipc, gui_ipc, gui_protocol, instances
from recs.midi.recorder import MidiRecorder
from recs.osc.recorder import OscRecorder
from recs.runtime.source_messages import BufferStats, SourceFailure, SourceUpdate
from recs.runtime.source_recorder import POLL_TIMEOUT

from ..recording import (
    recording_paths,
    recording_session,
    session_record,
)
from ..ui import gui_process, live, recording_summary
from ..ui.key_events import KeyEvent, make_key_recorder
from . import (
    calibration,
    card_replacement,
    device_lifecycle,
    disk_space,
    disk_space_controller,
    disk_space_policy,
    playback_control,
    recording_control,
    recording_control_protocol,
)
from .device_poller import DevicePoller
from .full_state import FullState
from .source_process import SourceProcess

LOGGER = logging.get_logger(__name__)
SOURCE_STALL_TIMEOUT = device_lifecycle.SOURCE_STALL_TIMEOUT
MAX_DISPLAY_WARNINGS = 256


class Recorder(Runnables):
    def __init__(
        self,
        cfg: Cfg,
        saved_settings: settings.LoadedSettings | None = None,
        *,
        display: bool = True,
    ) -> None:
        super().__init__()

        saved_settings = saved_settings or settings.LoadedSettings(cfg=cfg)
        self.saved_tracks = {
            name: list(tracks) for name, tracks in saved_settings.tracks.items()
        }
        self.musicians = dict(saved_settings.musicians)
        self.channel_musicians = dict(saved_settings.channel_musicians)
        all_tracks = device_lifecycle.DeviceLifecycle.initial_tracks(
            cfg, self.saved_tracks
        )
        self._instance_sources = sorted(source.name for source, _ in all_tracks)
        self.warnings: list[ErrorRecord] = []
        self._warning_indexes: dict[str, int] = {}
        self._recorded_warning_counts: dict[str, int] = {}
        self.awaiting_card: ErrorRecord | None = None
        self._output_unmounted = False
        track_names = saved_settings.track_names
        self.state = FullState(all_tracks, cfg.aliases)
        self.session_start_time = self.state.start_time
        self.daemon_record_directory = (
            recording_paths.daemon_record_directory(cfg)
            if not cfg.directory.output_directory
            else None
        )
        self.cfg = recording_paths.with_default_output_directory(
            cfg, self.state.start_time
        )
        self.session_directory = recording_paths.session_directory(
            self.cfg.directory.output_directory,
            self.session_start_time,
            saved_settings.project_name,
        )
        self.instance = instances.new_identity(
            'daemon' if gui_ipc.daemon_mode_enabled() else 'local',
            saved_settings.project_name,
        )
        self.settings_path = (
            str(settings.mutable_settings_path(saved_settings.project_name))
            if self.cfg.save_settings
            else None
        )
        self.settings_claim: ResourceClaim | None = None
        self.external = external_ipc.ExternalServer(
            control_path=(
                None
                if self.instance.role == 'daemon'
                else instances.local_control_endpoint(self.instance)
            ),
            event_path=(
                None
                if self.instance.role == 'daemon'
                else instances.local_event_endpoint(self.instance)
            ),
        )
        if not display:
            self.live = None
        elif gui_ipc.daemon_mode_enabled():
            self.live = gui_ipc.DaemonGuiServer(
                self.rows, self.cfg, errors=self.error_records
            )
        elif self.cfg.console.gui:
            self.live = gui_process.GuiProcess(
                self.rows, self.cfg, errors=self.error_messages
            )
        else:
            self.live = live.Live(self.rows, self.cfg, errors=self.error_messages)
        session_id = str(uuid.uuid4())
        self.session = recording_session.RecordingSession(
            session_id,
            self.session_start_time,
            finalize_on_shutdown=self.cfg.recording.finalize_on_shutdown,
        )
        self._midi = MidiRecorder(
            self.cfg,
            recording_paths.media_session_directory(self.session_directory, 'midi'),
            self._record_warning,
            self.session.write,
            write_error=self._record_write_error,
        )
        self._osc = OscRecorder(
            self.cfg,
            recording_paths.media_session_directory(self.session_directory, 'osc'),
            self._record_warning,
            self.session.write,
            self._record_write_error,
        )
        self.key_recorder = make_key_recorder(cfg)
        self._disk_space_policy = disk_space_policy.DiskSpacePolicy(self.cfg)
        self._devices = device_lifecycle.DeviceLifecycle(
            self.cfg,
            self.state,
            self.session_directory,
            self.saved_tracks,
            track_names,
            all_tracks,
            self._record_warning,
            self._record_event,
            self._record_device_file_update,
            self._record_calibration_result,
            self._record_device_buffer_update,
            self._record_write_error,
            SourceProcess,
            DevicePoller,
            waveform_update=self._publish_live_waveforms,
        )
        self._control = recording_control.RecordingControl(
            self.cfg,
            self.saved_tracks,
            track_names,
            self.musicians,
            self.channel_musicians,
            self.state,
            self.session,
            self._devices,
            self._disk_space_policy,
            lambda record: self._write_record_entry(record),
            self._replace_cfg,
            lambda: list(self.rows()),
            self.error_records,
            self._midi.status,
            self._osc.status,
            self._record_path,
            self._receive_pending_updates,
            self._close_paused_record,
            self._reopen_paused_record,
            self._card_replace,
            self._new_session,
            self._switch_project,
            self.instance,
            saved_settings.project_name,
        )
        self._playback = playback_control.PlaybackControl(
            lambda: Path(self.cfg.directory.output_directory),
            lambda: self._control.pause_recording('playback'),
            lambda: self._control.resume_recording('playback'),
            self._publish_playback_state,
            self._record_warning,
        )
        self._control.set_playback(self._playback)
        self._card_replacement = card_replacement.CardReplacement()
        self._recording_disk = recording_paths.mounted_disk(self.session_directory)
        self._record_outputs_paused = False
        self._calibration = calibration.Calibration(
            self.cfg,
            self._devices.hardware,
            self._control.track_for_channel,
            self._devices.wait_for_updates,
            self._record_event,
            self._control.set_cfg_value,
        )
        self._control.calibrate = self._calibration.calibrate
        self._disk_space_controller = disk_space_controller.DiskSpaceController(
            self.cfg,
            self.session,
            self._devices,
            self._disk_space_policy,
            self._control,
            lambda record: self._write_record_entry(record),
            self._record_warning,
            self._replace_cfg,
            self._receive_pending_updates,
            self._start_record,
            self._finish_record,
            self._record_path,
            lambda: self.session_start_time,
            self._refresh_recording_disk,
        )
        if isinstance(self.live, gui_ipc.DaemonGuiServer):
            self.live.external_rows = self._publish_external_rows

        runnables = tuple(self._devices.files.values()) + (
            self._midi,
            self._osc,
            self.key_recorder,
        )
        if self._devices.poller is not None:
            runnables += (self._devices.poller,)
        if self.live and self.live.enabled:
            ui_time = 1 / self.cfg.console.ui_refresh_rate
            live_thread = HasThread(
                self.live.update,
                looping=True,
                name='LiveUpdate',
                pre_delay=ui_time,
            )
            runnables += live_thread, self.live

        self.runnables = runnables
        self._record_startup_input_errors(all_tracks)

    def _record_device_file_update(
        self, update: SourceUpdate, source: SourceProcess
    ) -> None:
        if not self._output_unmounted:
            self.session.record_files(
                update.files,
                update.file_end_frames or {},
                update.file_end_timestamps or {},
                update.file_spans or {},
            )
            for file_record in update.file_records or []:
                self.session.record_file_started(
                    file_record,
                    file_record.source_name
                    if isinstance(source.source, FileSource)
                    else None,
                )
            for path in update.finished_files or []:
                self.session.record_file_finished(path)
            for path in update.discarded_files or []:
                self.session.record_file_discarded(path)
            for timeline in update.timelines or []:
                self.session.write(timeline)
            for event in update.capture_events or []:
                self.session.write(event)
        if update.track_layout is not None:
            self.state.replace_source(source.source, source.tracks, self.cfg.aliases)
            self.state.set_track_names(self._control.track_names)

    def _record_calibration_result(self, source: str, values: dict[str, float]) -> None:
        self._calibration.results[source] = values

    def _record_device_buffer_update(self, source: str, stats: BufferStats) -> None:
        self._write_record_entry(
            session_record.EventRecord(
                type='buffer_overflow'
                if stats.dropped_frames
                else (
                    'buffer_pressure'
                    if stats.max_queued_seconds
                    >= self.cfg.recording.audio_buffer_seconds * 0.8
                    else 'capture_diagnostics'
                ),
                timestamp=session_record.timestamp_to_json(times.timestamp()),
                source=source,
                dropped_blocks=stats.dropped_blocks,
                dropped_frames=stats.dropped_frames,
                max_queued_seconds=stats.max_queued_seconds,
                max_write_seconds=stats.max_write_seconds or None,
                queued_seconds=stats.queued_seconds,
                metadata={'cumulative': True, 'capture': stats.model_dump()},
            )
        )

    def start(self) -> None:
        if self.settings_path is not None:
            try:
                self.settings_claim = instances.claim_settings(
                    self.settings_path, self.instance
                )
            except (OSError, ValueError) as error:
                raise RecsError(str(error)) from None
        try:
            self.external.start()
            self._publish_instance()
        except OSError as e:
            self.external.close()
            if self.settings_claim is not None:
                instances.release_settings(self.settings_claim)
                self.settings_claim = None
            raise RecsError(f'Cannot start Recs control server: {e}') from None
        super().start()
        Runnable.start(self)

    def rows(self) -> Iterator[dict[str, object]]:
        for row in self.state.rows():
            if device := row.get('device'):
                for source, name in self.state.source_names.items():
                    if name == device and (
                        stats := self._devices.buffer_stats.get(source)
                    ):
                        row |= {
                            'buffer': stats.queued_seconds,
                            'dropped': stats.dropped_frames,
                        }
            yield row

    def error_messages(self) -> list[str]:
        return [warning.message for warning in self.warnings]

    def error_records(self) -> list[ErrorRecord]:
        messages = list(self.session.record_errors)
        if self.session.record_writer is not None:
            messages.extend(self.session.record_writer.errors)
        record_errors = [
            ErrorRecord(
                timestamp=session_record.timestamp_to_json(times.timestamp()),
                message=message,
            )
            for message in messages
        ]
        return [
            *self.warnings,
            *([self.awaiting_card] if self.awaiting_card is not None else []),
            *record_errors,
        ]

    def _record_startup_input_errors(
        self,
        all_tracks: Sequence[tuple[Source, Sequence[Track]]],
    ) -> None:
        if self._devices.files:
            return
        if not self.cfg.input_devices:
            if not self.cfg.selection.include:
                self._report_no_devices()
        elif not all_tracks:
            included = self.cfg.aliases.to_tracks(
                self.cfg.selection.include, allow_missing=True
            )
            if included or not self.cfg.selection.include:
                self._report_no_channels()

    def run(self) -> None:
        with handle_termination_signals():
            try:
                self._start_record()
                self._run()
            except KeyboardInterrupt:
                print('Interrupted', file=sys.stderr)
            finally:
                self._playback.resume_after_playback = False
                try:
                    self._playback.stop()
                except RecsError as error:
                    self._record_warning(str(error))
                self.external.close()
                instances.remove(self.instance)
                if self.settings_claim is not None:
                    instances.release_settings(self.settings_claim)
                    self.settings_claim = None
                self._receive_pending_updates()
                self._finish_record()
                if self.cfg.general.silence_preview:
                    print(json.dumps(self._silence_preview_report(), indent=2))
                elif self.cfg.general.calibrate or self.cfg.general.verbose:
                    print(json.dumps(self.state.db_ranges(), indent=2))
        recording_summary.print_summary(
            self.cfg,
            self.state.elapsed_time,
            self.session.files_written,
            sorted(self._devices.failed),
            any(self._devices.frames.values()),
        )
        if self.cfg.console.open_output_folder:
            recording_paths.open_folder(self._output_folder())

    def _run(self) -> None:
        if self.cfg.console.gui:
            self._poll_devices()
        with self:
            try:
                while self.running:
                    if self._display_closed():
                        break
                    if not self._monitor_card_replacement():
                        self._disk_space_controller.monitor_disk_space()
                    self._receive_key_events()
                    self._receive_control_requests()
                    self._playback.poll()
                    self._midi.poll()
                    self._osc.poll()
                    self._poll_devices()
                    self._reap_sources()
                    self._stop_stalled_sources()
                    self._control.protocol.publish_listening(self.external)
                    sources = [
                        source
                        for source in self._devices.sources.values()
                        if source.is_alive
                    ]
                    self.state.set_online(
                        source.name for source in sources if source.running
                    )
                    self._control.protocol.publish_recording_tracks_count(self.external)
                    if self._done(sources):
                        break

                    self._devices.wait_for_updates(POLL_TIMEOUT)
            finally:
                for source in self._devices.hardware.values():
                    source.stop()
                self._devices.join_hardware()

    def _done(self, sources: Sequence[SourceProcess]) -> bool:
        if self._devices.files and not self._devices.hardware:
            return not sources
        return self._invocation_expired() and not any(
            source.running for source in sources
        )

    def _invocation_expired(self) -> bool:
        total = self.cfg.recording.total_run_time
        return bool(total and self.state.elapsed_time >= total)

    def _display_closed(self) -> bool:
        return bool(self.live and self.live.closed)

    def _refresh_recording_disk(self) -> None:
        if disk := recording_paths.mounted_disk(self.session_directory):
            self._recording_disk = disk

    def _record_write_error(self, source: str, error: str) -> None:
        if self._card_replacement.active:
            return
        old_mount = self._recording_disk
        if old_mount is None or any(
            disk.uuid == old_mount.uuid
            for disk in recording_paths.mounted_disks_with_uuid()
        ):
            self._record_warning(f'Device {source} write failed: {error}')
            return
        self._card_replacement.previous_record_path = (
            self.session.record_writer.path
            if self.session.record_writer is not None
            else self._record_path()
        )
        self._card_replacement.start_after_unmount(
            self.cfg,
            Path(self.cfg.directory.output_directory),
            old_mount,
            times.timestamp(),
        )
        self._set_awaiting_card(True)
        self._output_unmounted = True
        self._devices.set_writing_enabled(False)
        self._midi.suspend_after_unmount()
        self._osc.suspend_after_unmount()
        self._monitor_card_replacement()
        LOGGER.error(
            'Device %s write failed after %s was unmounted: %s',
            source,
            old_mount.path,
            error,
        )

    def _card_replace(self) -> gui_protocol.CardReplaceStarted:
        if self._control.recording_paused:
            raise RecsError('Recording is already paused for disk removal')
        result = self._card_replacement.start(
            self.cfg, self.session_directory, times.timestamp()
        )
        self._card_replacement.previous_record_path = (
            self.session.record_writer.path
            if self.session.record_writer is not None
            else self._record_path()
        )
        self._set_awaiting_card(True)
        self._devices.set_writing_enabled(False)
        deadline = monotonic() + external_ipc.EXTERNAL_RESPONSE_TIMEOUT
        while not self._devices.writing_is_suspended:
            self._devices.wait_for_updates(POLL_TIMEOUT)
            if monotonic() >= deadline:
                self._devices.set_writing_enabled(True)
                self._card_replacement.active = False
                self._set_awaiting_card(False)
                raise RecsError('Timed out closing audio files for card replacement')
        self._midi.suspend_for_card_replace()
        self._osc.suspend_for_card_replace()
        self._write_record_entry(
            session_record.EventRecord(
                type='card_replace_started',
                timestamp=session_record.timestamp_to_json(times.timestamp()),
                disk=str(result.old_mount),
                disk_uuid=result.old_uuid,
            )
        )
        self._finish_record()
        self._monitor_card_replacement()
        return result

    def _new_session(self) -> gui_protocol.NewSessionStarted:
        if self._card_replacement.active:
            raise RecsError('Cannot start a new session while awaiting a card')
        if self.session.record_writer is None:
            raise RecsError('Cannot start a new session without an active record')

        timestamp = times.timestamp()
        previous_record_path = self.session.record_writer.path
        session_directory = recording_paths.session_directory(
            self.cfg.directory.output_directory,
            timestamp,
            self._control.project_name,
        )
        session_directory = recording_paths.reserve_directory(session_directory)
        record_path = session_directory / 'session-record.jsonl'
        session_id = str(uuid.uuid4())
        successor = recording_session.RecordingSession(session_id, timestamp)
        successor.continued_from = _relative_record_path(
            previous_record_path, record_path
        )
        self._suspend_audio_writing('new session')
        try:
            self._open_journal(successor, session_directory)
            assert successor.record_writer is not None
            if successor.record_writer.sync_error:
                raise RecsError(successor.record_writer.sync_error)
        except (OSError, ValueError):
            self._devices.set_writing_enabled(True)
            if successor.record_writer is not None:
                successor.record_writer.close()
            raise
        try:
            self._midi.suspend_for_card_replace()
            self._osc.suspend_for_card_replace()
            self._write_record_entry(
                session_record.EventRecord(
                    type='session_continued_at',
                    timestamp=session_record.timestamp_to_json(timestamp),
                    continued_at=_relative_record_path(
                        successor.record_writer.path, previous_record_path
                    ),
                )
            )
            result = self._finish_record()
            if not result.journal_completed or not result.final_sync_succeeded:
                raise RecsError('Cannot finish previous session')
            self.session_start_time = timestamp
            self.session.reset(timestamp, session_id=session_id)
            self.session.record_writer = successor.record_writer
            self._set_session_directory(session_directory)
            self._open_event_outputs()
            self._devices.set_writing_enabled(True)
        except (OSError, ValueError) as error:
            self.running = False
            if self.session.record_writer is not successor.record_writer:
                successor.finish(times.timestamp())
            raise RecsError(
                f'Session switch failed and recording stopped: {error}'
            ) from error
        return gui_protocol.NewSessionStarted(
            type='new_session_started',
            session_id=session_id,
            session_directory=str(session_directory),
            previous_record_path=str(previous_record_path),
            record_path=str(self.session.record_writer.path),
        )

    def _suspend_audio_writing(self, operation: str) -> None:
        self._devices.set_writing_enabled(False)
        deadline = monotonic() + external_ipc.EXTERNAL_RESPONSE_TIMEOUT
        while not self._devices.writing_is_suspended:
            self._devices.wait_for_updates(POLL_TIMEOUT)
            if monotonic() >= deadline:
                self._devices.set_writing_enabled(True)
                raise RecsError(f'Timed out closing audio files for {operation}')

    def _can_use_replacement(self, path: Path) -> bool:
        disk = disk_space.disk(path, True)
        return (
            disk is not None
            and disk.free_bytes >= self._disk_space_policy.emergency_threshold(disk)
        )

    def _monitor_card_replacement(self) -> bool:
        if not self._card_replacement.active:
            return False
        if self._control.recording_paused:
            return True
        if self._output_unmounted and not self._devices.writing_is_suspended:
            return True
        recovery_failover = self._output_unmounted
        if (
            destination := self._card_replacement.destination(
                self.cfg,
                times.timestamp(),
                self._can_use_replacement,
            )
        ) is None:
            return self._card_replacement.active
        timestamp = times.timestamp()
        self.session_start_time = timestamp
        self.session.reset(timestamp)
        self._set_session_directory(
            recording_paths.session_directory(
                str(destination.output_directory),
                timestamp,
                self._control.project_name,
            )
        )
        self._devices.set_runtime_output_directory(destination.output_directory)
        self._recording_disk = destination.disk
        self._output_unmounted = False
        self._set_awaiting_card(False)
        self._start_record()
        assert self._card_replacement.previous_record_path is not None
        assert self._card_replacement.old_mount is not None
        self._write_record_entry(
            session_record.EventRecord(
                type='card_replace_finished',
                timestamp=session_record.timestamp_to_json(timestamp),
                from_path=str(self._card_replacement.previous_record_path),
                to_path=str(destination.output_directory),
                disk_uuid=self._card_replacement.old_mount.uuid,
                reason=destination.reason,
            )
        )
        self._card_replacement.previous_record_path = None
        self._devices.set_writing_enabled(True, recovery_failover=recovery_failover)
        return False

    def _poll_devices(self) -> None:
        self._devices.poll(
            self._control.recording_paused,
            self._invocation_expired(),
        )

    def _report_no_devices(self) -> None:
        if self._devices.no_devices_reported:
            return
        warning = 'No input devices detected'
        self._record_warning(warning)
        self._devices.no_devices_reported = True

    def _report_no_channels(self) -> None:
        if self._devices.no_channels_reported:
            return
        warning = 'No channels selected'
        self._record_warning(warning)
        self._devices.no_channels_reported = True

    def _reap_sources(self) -> None:
        self._devices.reap()

    def _stop_stalled_sources(self) -> None:
        self._devices.stop_stalled()

    def _receive_pending_updates(self) -> None:
        self._receive_key_events()
        self._devices.receive_pending_updates()

    def _receive_key_events(self) -> None:
        for event in self.key_recorder.take_events():
            self._record_key_event(event)
        if self.live is None:
            return
        for event in self.live.take_key_events():
            self._record_key_event(event)

    def _receive_control_requests(self) -> None:
        self._control.protocol.receive(
            cast(recording_control_protocol.ControlDisplay | None, self.live),
            self.external,
            self._record_warning,
            self.stop,
        )

    def _publish_live_waveforms(
        self,
        layout: WaveformLayoutData | None,
        batches: list[WaveformBatchData],
    ) -> None:
        if self.external is not None:
            self.external.publish_waveforms(layout, batches)

    def _publish_external_rows(
        self,
        rows: list[dict[str, object]],
        errors: list[ErrorRecord],
    ) -> None:
        self._control.protocol.publish(self.external, rows, errors)

    def _publish_playback_state(self, state: gui_protocol.PlaybackState) -> None:
        if self.external is not None:
            self.external.publish_event(
                'playback_state', **state.model_dump(exclude={'type'})
            )

    def _receive_source_message(self, message: SourceUpdate | SourceFailure) -> None:
        self._devices.receive_message(message)
        if isinstance(message, SourceFailure) and message.device_unavailable:
            for descriptor in instances.source_users(
                message.source_name, self.instance
            ):
                project = (
                    f' with project {descriptor.identity.project_name!r}'
                    if descriptor.identity.project_name is not None
                    else ''
                )
                self._record_warning(
                    f'Device {message.source_name} is also selected by Recs '
                    f'PID {descriptor.identity.pid} ({descriptor.identity.role})'
                    f'{project}'
                )

    def _receive_update(self, update: SourceUpdate) -> None:
        self._devices.receive_message(update)

    def _record_event(
        self,
        event_type: str,
        *,
        source: str,
        track: str | None = None,
        frame_count: int | None = None,
        start_frame: int | None = None,
        timestamp: float | None = None,
        value: object | None = None,
        channel_count: int | None = None,
        sample_rate: int | None = None,
        clock_id: str | None = None,
    ) -> None:
        self._write_record_entry(
            session_record.EventRecord(
                timestamp=session_record.timestamp_to_json(
                    recording_paths.timestamp_or_now(timestamp)
                ),
                type=event_type,
                source=source,
                track=track,
                frame_count=frame_count,
                start_frame=start_frame,
                value=value,
                channel_count=channel_count,
                sample_rate=sample_rate,
                clock_id=clock_id,
            )
        )

    def _record_key_event(self, event: KeyEvent) -> None:
        self._write_record_entry(
            session_record.EventRecord(
                timestamp=session_record.timestamp_to_json(times.timestamp()),
                type=event.type,
                key=event.key,
                label=self.cfg.keys.labels.get(event.key),
            )
        )

    def _start_record(self) -> None:
        if self.cfg.general.writes_files:
            directory = recording_paths.reserve_directory(self.session_directory)
            if directory != self.session_directory:
                self._set_session_directory(directory)
        self._open_journal(self.session, self.session_directory)
        self._open_event_outputs()

    def _open_journal(
        self, session: recording_session.RecordingSession, directory: Path
    ) -> None:
        session.start(
            directory / 'session-record.jsonl',
            enabled=self.cfg.general.writes_files,
            project_name=self._control.project_name
            or recording_paths.DEFAULT_PROJECT_DIRECTORY,
            channel_musicians=self._control.channel_musicians,
        )

    def _open_event_outputs(self) -> None:
        if self.cfg.general.writes_files and self.cfg.midi.record_midi:
            self._midi.open_session(
                recording_paths.media_session_directory(self.session_directory, 'midi')
            )
        if self.cfg.general.writes_files and self.cfg.osc.osc_nodes.name:
            self._osc.open_session(
                recording_paths.media_session_directory(self.session_directory, 'osc')
            )
        self._record_outputs_paused = False

    def _close_paused_record(self) -> None:
        if any(s.is_alive for s in self._devices.files.values()):
            self._suspend_audio_writing('pause')
        if self.session.record_writer is not None:
            self._record_outputs_paused = True
        self._finish_record()

    def _reopen_paused_record(self) -> None:
        if self._card_replacement.active:
            return
        if self._record_outputs_paused:
            output = self._devices.runtime_output_directory or Path(
                self.cfg.directory.output_directory
            )
            if (
                (disk := self._recording_disk) is not None
                and output.resolve().is_relative_to(disk.path.resolve())
                and not disk.path.is_mount()
            ):
                raise RecsError(f'Cannot resume recording until {disk.path} is mounted')
            timestamp = times.timestamp()
            self.session_start_time = timestamp
            self.session.reset(timestamp, session_id=str(uuid.uuid4()))
            self._set_session_directory(
                recording_paths.session_directory(
                    str(output), timestamp, self._control.project_name
                )
            )
            try:
                self._recording_disk = recording_paths.mounted_disk(
                    self.session_directory
                )
                self._start_record()
            except OSError as error:
                self._finish_record()
                raise RecsError(f'Cannot resume recording: {error}') from error
        self._devices.set_writing_enabled(True)

    def _finish_record(self) -> recording_session.FinishResult:
        try:
            self._midi.close_session()
            self._osc.close_session()
            self._flush_warning_summaries()
        finally:
            result = self.session.finish(times.timestamp())
        return result

    def _replace_cfg(self, cfg: Cfg) -> None:
        output_directory_changed = (
            cfg.directory.output_directory != self.cfg.directory.output_directory
        )
        self.cfg = cfg
        self.session.finalize_on_shutdown = cfg.recording.finalize_on_shutdown
        self._devices.cfg = cfg
        self._disk_space_policy.cfg = cfg
        self._disk_space_controller.cfg = cfg
        self._calibration.cfg = cfg
        if output_directory_changed:
            self._devices.set_runtime_output_directory(None)
            self._set_session_directory(
                recording_paths.session_directory(
                    self.cfg.directory.output_directory,
                    self.session_start_time,
                    self._control.project_name,
                )
            )

    def _switch_project(self, project_name: str | None) -> gui_protocol.ProjectSwitched:
        control = self._control
        if not control.cfg.save_settings:
            raise RecsError('Project switching requires saved settings')
        if project_name == control.project_name:
            assert self.settings_path is not None
            return gui_protocol.ProjectSwitched(
                type='project_switched',
                project_name=project_name,
                settings_path=self.settings_path,
            )

        settings.save(
            control.cfg,
            control.track_names,
            control.saved_tracks,
            project_name=control.project_name,
            musicians=control.musicians,
            channel_musicians=control.channel_musicians,
        )
        new_path = str(settings.mutable_settings_path(project_name))
        new_identity = self.instance.model_copy(update={'project_name': project_name})
        try:
            new_claim = instances.claim_settings(new_path, new_identity)
        except (OSError, ValueError) as error:
            raise RecsError(str(error)) from None

        try:
            loaded, created = self._load_project_workspace(project_name)
        except (OSError, ValueError):
            instances.release_settings(new_claim)
            raise

        old_identity = self.instance
        old_path = self.settings_path
        old_claim = self.settings_claim
        old_directory = self.session_directory
        old_runtime_output_directory = self._devices.runtime_output_directory
        had_record = self.session.record_writer is not None
        old_workspace = settings.LoadedSettings(
            cfg=control.cfg,
            track_names={
                name: dict(names) for name, names in control.track_names.items()
            },
            tracks={
                name: list(tracks) for name, tracks in control.saved_tracks.items()
            },
            musicians=dict(control.musicians),
            channel_musicians=dict(control.channel_musicians),
            project_name=control.project_name,
        )
        try:
            self._apply_project_workspace(loaded)
        except (OSError, RecsError, ValueError) as error:
            try:
                self._apply_project_workspace(old_workspace)
                self._devices.set_runtime_output_directory(old_runtime_output_directory)
                self._set_session_directory(old_directory)
            except (OSError, RecsError, ValueError) as rollback_error:
                self.running = False
                with suppress(OSError):
                    instances.release_settings(new_claim)
                raise RecsError(
                    f'Project switch failed and recording stopped: {rollback_error}'
                ) from error
            with suppress(OSError):
                instances.release_settings(new_claim)
            raise RecsError(
                f'Project switch failed; previous project restored: {error}'
            ) from None
        control.project_name = project_name
        try:
            if had_record:
                self._new_session()
            self.instance = new_identity
            control.instance = new_identity
            self.settings_path = new_path
            self.settings_claim = new_claim
            self._publish_instance()
            control.write_entry(
                session_record.EventRecord(
                    type='project_switched',
                    timestamp=session_record.timestamp_to_json(times.timestamp()),
                    value={'project_name': project_name, 'created': created},
                )
            )
            if old_claim is not None:
                instances.release_settings(old_claim)
        except (OSError, RecsError, ValueError) as error:
            if not had_record:
                try:
                    control.project_name = old_workspace.project_name
                    self.instance = old_identity
                    control.instance = old_identity
                    self.settings_path = old_path
                    self.settings_claim = old_claim
                    self._apply_project_workspace(old_workspace)
                    self._devices.set_runtime_output_directory(
                        old_runtime_output_directory
                    )
                    self._set_session_directory(old_directory)
                    self._publish_instance()
                except (OSError, RecsError, ValueError) as rollback_error:
                    error = RecsError(f'{error}; rollback failed: {rollback_error}')
                else:
                    with suppress(OSError):
                        instances.release_settings(new_claim)
                    raise RecsError(
                        f'Project switch failed; previous project restored: {error}'
                    ) from None
            self.running = False
            with suppress(OSError):
                instances.release_settings(new_claim)
            if old_claim is not None:
                with suppress(OSError):
                    instances.release_settings(old_claim)
            self.settings_claim = None
            raise RecsError(
                f'Project switch failed and recording stopped: {error}'
            ) from None
        return gui_protocol.ProjectSwitched(
            type='project_switched',
            project_name=project_name,
            created=created,
            settings_path=new_path,
        )

    def _load_project_workspace(
        self, project_name: str | None
    ) -> tuple[settings.LoadedSettings, bool]:
        from recs.cfg import projects

        control = self._control
        if project_name is None:
            path = settings.settings_path()
            if not path.exists():
                settings.save(
                    control.cfg,
                    control.track_names,
                    control.saved_tracks,
                    musicians=control.musicians,
                    channel_musicians=control.channel_musicians,
                )
            return settings.load(control.cfg), False

        path = projects.project_path(project_name)
        if not path.exists():
            projects.save(
                projects.RecordingProject(
                    name=project_name,
                    cfg=control.cfg,
                    track_names=control.track_names,
                    tracks=control.saved_tracks,
                ),
            )
            settings.save(
                control.cfg,
                control.track_names,
                control.saved_tracks,
                project_name=project_name,
                musicians=control.musicians,
                channel_musicians=control.channel_musicians,
            )
            return settings.load(
                control.cfg,
                project_name=project_name,
                track_names=control.track_names,
                tracks=control.saved_tracks,
                musicians=control.musicians,
                channel_musicians=control.channel_musicians,
            ), True

        project = projects.load(project_name)
        cfg = control.cfg
        for address in cfg.mutable_attributes:
            cfg = cfg.set_attr(address, project.cfg.get_attr(address, authored=True))
        return settings.load(
            cfg,
            project_name=project_name,
            track_names=project.track_names,
            tracks=project.tracks,
        ), False

    def _apply_project_workspace(self, loaded: settings.LoadedSettings) -> None:
        control = self._control
        control.cfg = loaded.cfg
        control.cfg_revision += 1
        control.devices.set_cfg(loaded.cfg, revision=control.cfg_revision)
        control.cfg_changed(loaded.cfg)
        control.track_names = {
            source: dict(names) for source, names in loaded.track_names.items()
        }
        control.devices.set_track_names(control.track_names)
        control.state.set_track_names(control.track_names)
        control.saved_tracks.clear()
        control.saved_tracks.update(
            {name: list(tracks) for name, tracks in loaded.tracks.items()}
        )
        restored = dict(
            device_lifecycle.DeviceLifecycle.initial_tracks(
                loaded.cfg, control.saved_tracks
            )
        )
        for source in control.devices.sources.values():
            if tracks := restored.get(source.source):
                source.set_tracks(list(tracks), control.track_names)
        control.musicians.clear()
        control.musicians.update(loaded.musicians)
        control.channel_musicians.clear()
        control.channel_musicians.update(loaded.channel_musicians)

    def _publish_instance(self) -> None:
        instances.publish(
            instances.InstanceDescriptor(
                identity=self.instance,
                control_endpoint=str(self.external.control_endpoint),
                event_endpoint=str(self.external.event_endpoint),
                protocol_version=gui_protocol.VERSION,
                sources=self._instance_sources,
                settings_path=self.settings_path,
            )
        )

    def _set_session_directory(self, session_directory: Path) -> None:
        self.session_directory = session_directory
        self._devices.set_session_directory(session_directory)
        self._midi.session_directory = recording_paths.media_session_directory(
            session_directory, 'midi'
        )
        self._osc.session_directory = recording_paths.media_session_directory(
            session_directory, 'osc'
        )

    def _record_warning(self, warning: str) -> None:
        timestamp = session_record.timestamp_to_json(times.timestamp())
        if (index := self._warning_indexes.get(warning)) is not None:
            previous = self.warnings[index]
            self.warnings[index] = previous.model_copy(
                update={
                    'timestamp': timestamp,
                    'first_timestamp': previous.first_timestamp or previous.timestamp,
                    'count': (previous.count or 1) + 1,
                }
            )
            return
        LOGGER.error('%s', warning)
        if len(self.warnings) == MAX_DISPLAY_WARNINGS:
            oldest = self.warnings[0]
            count = oldest.count or 1
            if not self._output_unmounted and count > self._recorded_warning_counts.get(
                oldest.message, 0
            ):
                self.session.write(
                    session_record.WarningRecord(
                        timestamp=oldest.timestamp,
                        message=oldest.message,
                        first_timestamp=oldest.first_timestamp,
                        count=count,
                    )
                )
            self.warnings.pop(0)
            self._warning_indexes.pop(oldest.message)
            self._recorded_warning_counts.pop(oldest.message, None)
            self._warning_indexes = {
                record.message: index for index, record in enumerate(self.warnings)
            }
        self._warning_indexes[warning] = len(self.warnings)
        self.warnings.append(ErrorRecord(timestamp=timestamp, message=warning))
        self._recorded_warning_counts[warning] = 1
        if not self._output_unmounted:
            self.session.write(
                session_record.WarningRecord(
                    timestamp=timestamp,
                    message=warning,
                )
            )

    def _flush_warning_summaries(self) -> None:
        if self._output_unmounted:
            return
        for warning in self.warnings:
            count = warning.count or 1
            if count <= self._recorded_warning_counts.get(warning.message, 0):
                continue
            self.session.write(
                session_record.WarningRecord(
                    timestamp=warning.timestamp,
                    message=warning.message,
                    first_timestamp=warning.first_timestamp,
                    count=count,
                )
            )
            self._recorded_warning_counts[warning.message] = count

    def _set_awaiting_card(self, value: bool) -> None:
        self.awaiting_card = ErrorRecord(
            timestamp=session_record.timestamp_to_json(times.timestamp()),
            message='awaiting card',
            value=value,
        )

    def _write_record_entry(
        self,
        record: session_record.Record,
    ) -> None:
        if self._output_unmounted:
            return
        self.session.write(record)

    def _silence_preview_report(self) -> dict[str, object]:
        measurements = self.state.db_ranges()
        profiles = {}
        for source_name, source_state in self.state.state.items():
            source_measurements = [state.db_range for state in source_state.values()]
            noise_floor = max(source_measurements, default=0.0)
            profiles[source_name] = {
                'noise_floor': round(
                    noise_floor + self.cfg.recording.preview_headroom, 1
                )
            }
        return {
            'measurements': measurements,
            'profiles': profiles,
        }

    def _record_path(self) -> Path:
        return self.session_directory / 'session-record.jsonl'

    def _output_folder(self) -> Path:
        paths = sorted(path for path in self.session.files_written if path.exists())
        if paths:
            return Path(os.path.commonpath([path.parent for path in paths]))
        return recording_paths.existing_parent(self._record_path()).resolve()


def _relative_record_path(path: Path, record_path: Path) -> str:
    return Path(os.path.relpath(path, record_path.parent)).as_posix()
