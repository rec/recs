# Runtime architecture

The CLI resolves configuration and starts `Recorder`. The parent owns session
journals, device lifecycle, disk decisions, and control requests. Each audio
source has a child process that owns its input stream, frame-counted buffer,
silence detection, and track writers. Track files are written by the child.
The parent records their starts, finishes, and native frame spans in the journal.

Each source has one parent-side pipe reader. It hands complete messages to the
recorder through a bounded FIFO shared by recording, calibration, card
replacement, and shutdown. The reader waits for space while the recorder
continues servicing control requests and monitoring source progress. Parent
configuration changes are queued to children. Acceptance and application are
separate events.

The parent monitors disk space on a monotonic schedule. On a disk switch it
stops or suspends writers, drains their updates, closes the old journal, and
opens the next segment. See the [session directory](session-directory.md) and
[card replacement](recs_protocol.md#card-replacement) for the persistence and
recovery behavior. On shutdown, the recorder drains capture while it makes
progress and escalates after the configured stall timeout.

## Where to look in the source

| Area | Package |
| --- | --- |
| Parent, source children, capture buffering, disk policy | `recs/runtime` |
| Journal, media references, finalization, recovery, export | `recs/recording` |
| Track writing, audio processing, playback | `recs/audio` |
| Configuration and device options | `recs/cfg` |
| Public RPC and private GUI transport | `recs/daemon` |
| Presentation and keyboard input | `recs/ui` |
| Offline arrangement preparation and rendering | `recs/edit` |

## OSC capture

Pass a TOML file with `--osc-nodes`. A node can listen for UDP telemetry or send
startup commands, periodic polls, and subscriptions. This example renews an X18
feedback subscription without recording successful keepalive sends.

```toml
[[nodes]]
name = "x18"
host = "10.43.0.18"
port = 10024

[[nodes.subscriptions]]
path = "/xremote"
resubscribe_period = "10s"
```

Received packets retain their raw bytes, decoded values or errors, direction,
endpoint, monotonic tick, and ordinal in the [session's event files](session-directory.md#native-event-payloads).
