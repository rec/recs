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

See the [contributor guide](../CONTRIBUTING.md) for tests and source locations.
For OSC setup, see [OSC capture](../README.md#osc-capture).
