# Session directory

A recording run creates a session directory when recs starts writing capture
evidence. If file writing is disabled, no session directory is created. The
directory is the portable unit containing the capture journal and recorded
media, plus a recording description after finalization.

recs groups sessions by the active project and the local date on which they
begin. Its default-workspace session path is
`-default-/YYYY/MM/DD/HH-MM-SS`, for example
`-default-/2026/09/07/20-15-15`; a named project replaces `-default-` with its
project name. The project and `YYYY/MM/DD` directories are containers that may
have several sessions; the time-named leaf is the session directory. recs
first expands date/time substitutions in the configured output directory, then
adds this project/day/session path beneath that location. When the time leaf
already exists, recs uses `_1`, `_2`, and so on rather than reusing or
overwriting it. `-default-` is reserved for the default workspace. With no
explicit output directory, a foreground run creates the session below its
working directory; a daemon uses its configured recording location.

The `new_session` control command closes the current directory,
then creates a newly timestamped directory with a new session ID while capture
continues. Moving to a replacement recording volume also creates a new
timestamped directory, but retains the same session ID and links the two
segments through their records. Automatic finalization requires
`finalize_on_shutdown = True`. These continuation links may therefore cross
volume roots.

## Directory contents

A typical captured session looks like this:

```text
session/
  session-record.jsonl
  recording.toml  (after finalization)
  audio/take.wav
  midi/keys-20260907-120000.jsonl
  osc/desk.jsonl
  key/keyboard.jsonl
```

`session-record.jsonl` exists while capture is in progress and is the source
evidence for finalization. Finalization adds `recording.toml`, a saved content
index. Browsing, playback, and editing use it when present and otherwise build
their recording model from the journal without hashing media. Successful edits
also write an index with hashes left unmeasured. Its `body.project_name` records
the active project independently of the
directory path. The default workspace is recorded as `-default-`. Media
subdirectories exist only for enabled media that recs writes:

- `audio/` contains WAV, FLAC, or other configured audio files.
- `midi/`, `osc/`, and `key/` contain native event JSONL files.
- `recs-recovery-report.toml` may appear beside an unfinished journal after
  an explicit `recs session recover-scan ROOT`.

Media paths in both `session-record.jsonl` and `recording.toml` are relative to
the session directory. The whole directory can therefore be moved as a unit.

## Capture journal format

`session-record.jsonl` is the append-only evidence used to finalize
[`recording.toml`](recording-format.md). Current captures use **version 5**.
Historical version 3 journals are read only by the explicit migration code and
by the browser when a recording references preserved version 3 evidence.

## Encoding and lifecycle

Each nonempty UTF-8 JSONL line is one complete record. Writers flush each line
and periodically fsync. Line order is observation order, not a cross-device
clock mapping. The first line is a header; clean shutdown ends with a footer.

```json
{"type":"header","version":5,"session_id":"take-1","project_name":"x18-show","started_at":"2026-09-07T12:00:00.000Z"}
```

Current capture headers include `type`, `version`, `started_at`, and `project_name`,
with optional `session_id`, `continued_from`, `application`, `metadata`, and
`channel_musicians`. `channel_musicians` maps each source to its musician short
name and one-based channels, for example
`{"Ext":{"musician":"mike","channels":[1,2]}}`. It snapshots the
assignment at session start and contains no musician identity details. A footer
has `type = "footer"`, `ended_at`, and observed `duration_seconds`.

The parser retains valid lines and reports malformed ones. Finalization accepts
one torn JSON line only at the physical end, retaining an explicitly open
recording. Invalid complete records and corrupt interior lines fail. A missing
footer or unfinished file also leaves the recording open. Completed files can
still be verified and exposed; an unfinished file is evidence, not a sealed
asset. No missing samples or packets are synthesized during recovery.

## Typed file records

`AudioFileRecord` and `EventFileRecord` replace the old optional mixture of
audio, MIDI, and OSC metadata. Both carry `type`, `timestamp`, `stream_id`, and
`path`. Event records also carry `format`, with optional human-readable `source`.
Paths are relative to the journal directory and must remain inside it after
symlink resolution.

A file has one `file_started` record and one terminal record:

- `file_finished` records actual stored `quantity_count` after the file closes.
- `file_discarded` records an audio file intentionally removed by the minimum
  capture-length policy. It does not claim an asset or an interrupted file.

Audio records are identified by a canonical `audio:<source>:<track>[:<capture>]`
stream ID, with each component percent-escaped. They require a `clock_id` shared
by tracks from the same device capture. A reconnect starts a distinct clock. The
file extension supplies the audio encoding. Audio records carry `frame_count`,
ordered `source_channels`, optional `bit_depth`, and finished `audio_spans`.
Each span has payload `asset_start`, native `start`, and stored frame `count`.
Payload offsets consecutively cover the file, while native positions can have
gaps. `quantity_count` is the sum of stored frames. Finalization requires native
boundaries and checks them against the payload.

When an audio level starts a capture, `trigger_frame` records the first
above-threshold block's start frame in the same source clock as `frame_count`.
It is not the exact sample where the sound began. It is absent for other
starts, including record-everything, forced starts, starts caused only by
another track in band mode, and file splits.

A `source_online` event precedes any audio record for its device and records
the source name, `clock_id`, channel count, and sample rate. The device sample
rate is authoritative for that clock and must match decoded audio payloads.
`source_offline` records only the source name; warnings retain any offline error
details.

Event records use `media_type = "midi"`, `"osc"`, or `"key"`, and
`format = "recs_events"`. They require a physical `timebase`, `start_tick`,
and `timing_source`; finished records also supply `end_tick` and actual event
`quantity_count`. The half-open extent bounds stored events, not a claim that
nothing happened outside it. Empty fragments may have equal start/end ticks.
Buffered events can predate the new file's opening, so the finished extent
includes their original ticks rather than their later write time.

Unknown media families require a typed schema before journal support is added.
The current parser rejects an arbitrary media string and untyped field bag.

## Native event payloads

Every line is independently readable, with a typed `kind`, integer `tick`, and
unique `ordinal`. Native event clocks have 1,000,000,000 ticks per second.
Ordinals preserve order at equal ticks and continue across rotation and volumes.
The capture clock is not reset when a new output file is opened.

- MIDI stores raw `data` byte integers. The default `system` timing mode stamps
  the host monotonic clock in the input callback, before queueing. The optional
  `mido` mode accumulates supplied source deltas exactly, rounding the absolute
  position once to nanoseconds. It requires a source that supplies meaningful
  deltas; the installed RtMidi-backed Mido callback does not retain them.
- OSC stores raw `data_b64`, `direction`, `endpoint`, observed wall `source_time`,
  decoded messages or decode errors, and optional send `reason`. Receive ticks
  are taken before decoding. Raw bytes remain available when decoding fails.
  Rotation needs no previous-file compression state. Failed sends remain
  diagnostic events rather than successful packet captures.
- Keys store `key` and `press`/`release` action at host observation time. Their
  labelled operational events remain in the journal for diagnostics.

MIDI-file quantization happens only during explicit interchange export:

```sh
recs session export-midi session/recording.toml midi:keys take.mid
```

Export writes a type-0 SMF at 960 ticks per beat and 120 BPM. It rounds absolute
positions before deriving deltas, avoiding accumulated per-message rounding.
It verifies selected payloads and refuses an existing destination.
Real-time MIDI messages, such as MIDI clock, remain in native recordings.
SMF export reports those unsupported messages before creating a destination.

## Audio timelines and clocks

`audio_timeline` records identify a capture stream, `clock_id`, source channels,
native `start`/`end`, and explicit gaps. They are written when
a writer closes or is reconfigured. Known gap reasons distinguish
`silence_suppressed`, `input_overflow` for missing known native ranges, and
`short_capture` for deliberately discarded audio. Unobserved boundaries remain
`unknown`. A PortAudio overflow with no known frame count stays diagnostic;
its duration is not invented.

Each audio source-process instance has its own capture identity and native
sample-frame clock, shared by its tracks. That identity survives output-volume changes. A reconnected
source gets a new identity, because its sample counter restarts. The audio editor
rejects selections spanning independent clocks until alignment is explicit.
File inputs retain their sample-derived timeline without pretending that their
file positions were physical wall-clock observations.

`clock_observation` records contain `timebases` and an `observation` with:

| Field | Meaning |
| --- | --- |
| `source` | Native timebase ID and integer tick |
| `session` | Reference timebase ID and integer tick |
| `timing_source` | How the relationship was observed |
| `uncertainty_ticks` | Optional bound in reference-clock ticks; absent means unknown |
| `segment` | Observation segment, default zero |

`wall` means Unix-epoch nanoseconds. `monotonic` means the host's monotonic
nanosecond counter. Capture brackets host wall-clock readings with monotonic
readings and retains that measurement interval as uncertainty. MIDI observations
relate its native tick to callback receipt. Audio file-boundary observations
retain native frame positions and callback-derived wall time with unknown
uncertainty. These are measured correspondences, not fitted drift curves or a
claim of sample-perfect synchronization between devices.

## Operational records and continuations

New explicit `mark` events may carry `positions`: one source, capture `clock_id`,
nonnegative `frame`, sample rate, and `observed_at` timestamp per active source.
`timing_source = "latest_processed_boundary"` means the most recent processed
block boundary delivered to the recorder, including known dropped-frame offsets.
It is an exact anchor on that capture clock, not the sample at the physical
button press. Processing/transport backlog can make the anchor older. Different
sources remain independent. Paused, stopped, not-yet-observed, and restarted
sources contribute no stale positions. Historical wall-clock-only marks and key
events without positions remain unpositioned; no frame mapping is inferred.

`EventRecord` retains typed diagnostic fields for source discovery/failure,
pause/resume, configuration, marks, key transitions, disk events, queue pressure,
and continuation decisions. Unknown event names remain inspectable; unknown
fields are rejected. `WarningRecord` has a message and optional repeat count
and first timestamp. None of these operational summaries replaces payload data.

Musician operations are event records: `musician_added`, `musician_edited`,
`musician_deleted`, `musician_assigned`, and
`musician_removed_from_channels`. The header remains the assignment snapshot;
these events describe changes made while the session is open. Finalization
copies the snapshot and subsequent assignment changes into ordered
`recording.toml` observations. Their wall-clock timestamps are not exact audio
frame boundaries.

Volume changes close current files and the current journal. The old journal
names the next one; the new header uses `continued_from`. Ordinary disk
continuations retain the session ID. The explicit `new_session` command creates
a new session ID with the same reciprocal linkage. Finalization translates
journal links to `recording.toml`; portable export rewrites those document links
and keeps original journal bytes unchanged.

## Finalization and checking

Recording shutdown finishes the journal without creating a content index by
default. `finalize_on_shutdown` defaults to false; `--finalize-on-shutdown`
enables automatic finalization. Successful offline edits write a metadata index
without hashing their output.
For a stopped capture, finalize whenever convenient:

```sh
recs session finalize /path/to/session
recs record check /path/to/session/recording.toml
```

Finalization creates the document or refreshes its measured file facts while
preserving an existing stream description. It hashes finished assets,
checks audio counts/layouts and event extents/order/counts, and retains incomplete
evidence as an open recording. `record check` additionally decodes all audio
and checks all assets and continuation documents. A closed journal does not
require a document to count as a completed capture. Physical capture, device
latency, and live playout require hardware validation separately.
