"""A fail-closed, all-instance state stream for remote consumers."""

import json
import os
import sys
import threading
import time
from functools import partial

from reccy.protocol import rpc

from . import instances


class InstanceWatcher:
    def __init__(self, *, recording_tracks: bool = False) -> None:
        self.recording_tracks = recording_tracks
        self.clients: dict[str, rpc.EventClient] = {}
        self.descriptors: dict[str, instances.InstanceDescriptor] = {}
        self.counts: dict[str, int] = {}
        self.lock = threading.Lock()
        self.generation = 0
        self.dirty = True
        self.state: bool | int | None = None
        self.last_snapshot = 0.0

    def receive(self, event: rpc.Event, *, key: str = '') -> None:
        state_event = (
            'recording_tracks_count' if self.recording_tracks else 'listening_state'
        )
        if event.name not in {state_event, 'shutdown', 'stopped'}:
            return
        with self.lock:
            if self.recording_tracks and key not in self.descriptors:
                return
            self.generation += 1
            self.dirty = True
            if self.recording_tracks and event.name == state_event:
                count = event.data.get('count')
                if type(count) is int and count >= 0:
                    if key in self.counts and count > self.counts[key]:
                        # Act on increases immediately. Confirm decreases with a
                        # snapshot in case this event predates the last snapshot.
                        self.counts[key] = count
                        self.state = sum(self.counts.values())
                        self.emit(self.state)
                    return
            self.counts.clear()
            self.state = None
            self.emit(None)

    def refresh(self) -> None:
        with self.lock:
            generation = self.generation
        descriptors: dict[str, instances.InstanceDescriptor] = {}
        try:
            for path in instances.instances_directory().glob('*.json'):
                descriptor = instances.InstanceDescriptor.model_validate_json(
                    path.read_text()
                )
                if not instances.process_exists(descriptor.identity.pid):
                    continue
                descriptors[descriptor.identity.start_token] = descriptor
            with self.lock:
                changed = descriptors != self.descriptors
                self.descriptors = descriptors
                if changed and self.recording_tracks:
                    self.counts.clear()
                    if self.state is not None:
                        self.state = None
                        self.emit(None)
            for key in list(self.clients):
                if key not in descriptors:
                    self.clients.pop(key).close()
            for key, descriptor in descriptors.items():
                if key not in self.clients:
                    client = rpc.EventClient(
                        descriptor.event_endpoint,
                        partial(self.receive, key=key),
                        role='recs-listening',
                        events=(
                            ['recording_tracks_count', 'shutdown', 'stopped']
                            if self.recording_tracks
                            else ['listening_state', 'shutdown', 'stopped']
                        ),
                    )
                    self.clients[key] = client
                    client.start()
                if self.clients[key].wait_closed(0):
                    self.clients.pop(key).close()
                    raise ConnectionError('Recs event stream closed')
            if (
                not changed
                and not self.dirty
                and time.monotonic() - self.last_snapshot < 60
            ):
                with self.lock:
                    self.emit(self.state)
                return
            listening = False
            counts: dict[str, int] = {}
            for key, descriptor in descriptors.items():
                snapshot = rpc.Client(
                    descriptor.control_endpoint, role='recs-listening', timeout=1
                ).call('status_snapshot')
                if not isinstance(snapshot, dict):
                    raise ConnectionError('Invalid recs snapshot')
                if snapshot.get('instance') != descriptor.identity.model_dump():
                    raise ValueError('Recs instance identity changed')
                if self.recording_tracks:
                    count = snapshot.get('recording_tracks_count')
                    if type(count) is not int or count < 0:
                        raise ValueError('Recs does not report an active track count')
                    counts[key] = count
                    continue
                recording = snapshot.get('recording')
                if (
                    not isinstance(recording, dict)
                    or type(recording.get('listening')) is not bool
                ):
                    raise ValueError('Recs does not report listening state')
                listening |= recording['listening']
            with self.lock:
                if self.generation == generation:
                    self.dirty = False
                    self.counts = counts
                    self.state = (
                        sum(counts.values()) if self.recording_tracks else listening
                    )
                    self.last_snapshot = time.monotonic()
                    self.emit(self.state)
        except (rpc.RemoteError, OSError, ValueError) as error:
            with self.lock:
                self.dirty = True
                self.counts.clear()
                self.state = None
                self.emit(None)
            print(str(error), file=sys.stderr, flush=True)

    def emit(self, state: bool | int | None) -> None:
        key = 'recording_tracks_count' if self.recording_tracks else 'listening'
        print(json.dumps({key: state}, separators=(',', ':')), flush=True)

    def close(self) -> None:
        for client in self.clients.values():
            client.close()
        self.clients.clear()


def watch_listening(*, recording_tracks: bool = False) -> int:
    watcher = InstanceWatcher(recording_tracks=recording_tracks)
    eof = threading.Event()

    def read_stdin() -> None:
        try:
            while os.read(sys.stdin.fileno(), 4096):
                pass
        finally:
            eof.set()

    threading.Thread(target=read_stdin, daemon=True, name='WatchStdin').start()
    try:
        while True:
            watcher.refresh()
            if eof.wait(1):
                return 0
    finally:
        watcher.close()
