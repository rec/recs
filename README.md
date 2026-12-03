# 🎙 `recs`: The Universal Recorder 🎙

See [plans and ownership](plan/README.md) for implemented contracts, remaining
proposals, and the boundaries between recs, uFor, and enge.

recs continuously records audio, MIDI, OSC, and key events into sessions
grouped by local calendar day. Audio can be recorded continuously or split
around quiet passages.
Finalizing a session produces a `recording.toml` indexing its media and native
timelines. Its `session-record.jsonl` preserves capture lifecycle, source,
configuration, disk, and control events.

The recorder is designed to run unattended. It discovers selected audio and
MIDI devices after startup, resumes when devices return, monitors free space,
and can continue a session on another removable disk.

## Tests

`uv run pytest` uses four workers and keeps each test file in one worker. Run
`uv run pytest -n 0` to reproduce a failure serially.

## Requirements And Installation

recs requires Python 3.13 or newer and the system libraries required by
PortAudio and libsndfile.

```console
uv tool install recs
```

Use `pip install recs` if you manage Python environments with pip.

List available audio devices without starting a recording:

```console
recs --info
```

## Recording

Run recs with no arguments to record available audio inputs in the current
directory, except any possible room mic that it mutes:

```console
recs
```

On a machine without a saved mic-mute choice, recs checks the audio devices
available at startup. Devices with one or two input channels and no output
channels are mic candidates. If exactly one candidate's name contains the word
“Microphone,” recs excludes it from recording and prints a warning. If there
are candidates but no unique name match, recs records them normally and warns
that no room mic was muted. With no candidates, it records normally without a
warning. This is a name-based heuristic, not a guarantee that a room microphone
is excluded.

Run `recs mute` to choose a mic candidate or deliberately choose no mute. The
choice is saved for the machine in `~/.config/recs/mic-mute.json` (or
`%APPDATA%\recs\mic-mute.json` on Windows), and suppresses later startup
warnings. `recs mute --clear` removes the choice silently, restoring the
startup heuristic. Other differently named inputs continue recording. A saved
name mutes every device reported under that name. If the saved name is absent
at startup, recs warns because a renamed microphone would no longer be muted.

By default, recs records audio as FLAC, records MIDI inputs, and omits quiet
audio between files. A day directory contains one or more time-named session
directories:

```text
2026/09/07/
  20-15-15/
    recording.toml
    session-record.jsonl
    audio/
      1-2 + 20260907-201515.flac
    midi/
      Launchkey-20260907-201515.jsonl
    osc/
      X18.jsonl
```

Select inputs and an output root with ordinary recording options:

```console
recs --include xr18 --output-directory /mnt/openloop/recs
```

The output directory is the root for sessions. recs computes each session
directory below it; that computed path is not configuration and is not saved.
An output-directory pattern may include time and source placeholders.

Use `--record-everything` to keep audio files open through quiet passages.
MIDI silence costs no storage and does not segment MIDI files. Configure OSC
nodes with `--osc-nodes /path/to/nodes.toml`.

Configuration values accept explicit units, for example
`--quiet-before-start 250ms`, `--longest-file-time '2 h'`, and
`--minimum-free-space 1GiB`. See
[Configuration Units](doc/configuration-units.md).

## Recording Projects

Inspect a project or an ad hoc configuration without starting capture or
requiring a daemon:

```console
recs readiness --project-name x18-show
recs readiness --json-output -- --include xr18 --output-directory /mnt/recordings
```

Missing devices produce warnings; invalid settings, channels, and unusable output
paths produce failures (exit status 1). Inspection uses the same settings overlay
and explicit-option precedence as capture. `--save-settings` enables reading the
saved overlay when it would otherwise be disabled; readiness never writes it.
The report includes tracks, effective settings, free space, and an input-PCM
duration estimate. This is not a compression forecast or a reserved storage
guarantee. MIDI/OSC endpoint availability is not probed. Output permission checks
are read-only and do not prove a future write will succeed. Input streams are
never opened; use the separate `recs test-input` only to make an actual test
recording. `recs preflight` remains the check for an already-running daemon.

A project stores its name, recording configuration, track names, mono/stereo
layouts, links, and HTML templates in `~/.config/recs/projects/NAME.json`. Options for
`save` and `use` follow `--`:

```console
recs project save x18-show -- --include xr18 --formats flac
recs project use x18-show -- --output-directory /mnt/openloop/recs
recs project list
recs project show x18-show
recs project delete x18-show
recs project switch x18-show
recs project switch  # switch the running recorder to the default workspace
```

Start with a saved project using `recs --project-name x18-show`. Install the
daemon with the same project using
`recs daemon install --project-name x18-show`.

When a project is started with saving enabled, mutable changes made through the
protocol are stored in `~/.config/recs/project-settings/NAME.json`. This overlay
does not alter the project definition or the daemon's global
`~/.config/recs/settings.json` file.

`recs project switch NAME` changes the running recorder to that project's
workspace, creating it from the current workspace when necessary. Omitting
`NAME` switches back to the independent default workspace. The same operation
is available as `switch_project` in the protocol and as
`recs control project-switch [NAME]`.

Per-device JSON profiles are separate from recording projects. Pass them
with `--profiles` to override settings such as the noise floor for a matching
device:

```json
{
  "MacBook Pro Microphone": {
    "noise_floor": 60
  },
  "FLOW 8 (Recording)": {
    "recording": {
      "noise_floor": 75
    }
  }
}
```

## Daemon And Control

recs can install and manage a per-user background service:

```console
recs daemon install --output-directory /mnt/openloop/recs
recs daemon status
recs daemon restart
recs daemon stop
recs daemon uninstall
```

Inspect and control the newest foreground recorder, or the daemon when no
foreground recorder is running:

```console
recs watch
recs control status
recs control disk
recs control mark "solo starts"
recs control pause
recs control resume
recs control card-replace
recs control instances
recs control --daemon status
recs control --instance -1 pause
```

For remote backup coordination, `recs watch --listening` streams JSON lines with
the combined `listening` state of all live instances. It subscribes to
`listening_state` events, detects newly started instances, and reports `null`
when the state cannot be determined. Silent hardware capture counts as listening;
file playback inputs do not. Keep stdin open while consuming the stream: stdin
EOF shuts down the bridge. The stream includes periodic state heartbeats.

The complete local RPC and event interface, including live waveforms and the
`new_session` command, is documented in [recs Protocol](doc/recs_protocol.md).

## Sessions And Editing

By default, shutdown finishes the capture journal and closes the files without
writing `recording.toml`, hashing files, or inspecting their headers and sizes.
The setting `finalize_on_shutdown` defaults to false. Use
`--finalize-on-shutdown` to perform full finalization automatically instead.
Necessary capture writes, flushes, and closes still take place.

Finalize a stopped session whenever convenient:

```console
recs session finalize /path/to/session
```

Browsing, playback, and editing work directly from a capture journal without
finalization. When an index exists, its saved description is used instead.
Browsing reads metadata; playback and editing read selected audio without a
whole-file hashing pass. Saving an edit writes an index with unmeasured hashes.

Finalization hashes files, measures sizes, checks audio headers and event
contents, and writes or updates `recording.toml`. Explicit checking and export
perform their own verification. A cleanly closed journal without an index is a
completed recording. Repeating finalization refreshes measured facts in an
existing index while preserving its stream description.

The bare `recs` command starts capture. `recs sessions ROOT` lists recordings;
`recs session COMMAND` operates on one session. `recs record check PATH` validates
a recording document and its media; it does not start recording. The old implicit
`recs session PATH` listing shorthand is not supported.

`control pause` closes the current recording so you can unmount its disk.
After mounting the replacement, `control resume` starts a new session.
`control stop`, `control pause-playback`, and `control continue` affect playback.
Resuming capture stops playback first; stopping playback restores capture only
when playback acquired the pause.

`recs project` manages saved recording projects. The `--profiles` option
instead reads a JSON file containing defaults for individual devices.

Inspect, validate, explain, and export recordings without starting the
recorder:

```console
recs sessions /path/to/recordings
recs session show /path/to/session
recs session quality /path/to/session
recs session quality /path/to/session --analyze-audio --json
recs record check /path/to/session/recording.toml
recs explain /path/to/session/session-record.jsonl
recs session export /path/to/session/recording.toml /path/to/export
recs session export-midi /path/to/session/recording.toml midi:Launchkey take.mid
```

To correct a recorder clock that was wrong, stop recording and add a signed
offset in seconds to every session recursively under a directory:

```console
recs offset /path/to/recordings 3600
recs offset /path/to/recordings -3600
```

Positive values move times later; negative values move them earlier. This
updates journal and recording timestamps, wall-clock observations, continuation
links, session date/time directories, and timestamp-based media names. Paths use
their written calendar times, independent of this machine's timezone. Media
bytes, embedded media tags, durations, and native frame/event timing remain
unchanged. The command checks every session before changing files and refuses
destination collisions. An I/O failure retains staging files and reports their
location.

`session export` verifies sealed source documents and their assets, copies into
a staging directory, then publishes the destination only after verifying all
copied assets. An interrupted copy retains its staging directory and reports
the path. Resume explicitly with the same source and destination:

```console
recs session export /path/to/session/recording.toml /path/to/export --resume /path/to/.export.recs-export-EXAMPLE
```

Use `--asset-policy /path/to/assets.toml` to acquire volume, HTTPS, or Git
assets under the same policy format as `recs edit`. Export copies them into
`assets/` beside each score and rewrites their locations to relative files.
Without a policy, export accepts only session-relative assets. Resume requires
unchanged source documents and access to any asset not completed in staging.
It rechecks completed staged files before reuse and restarts partial
files from the beginning. A changed document, corrupt completed copy, or existing
destination is refused. No originals or partial directories are deleted.
`export-progress.json` lists files copied in this attempt, previously completed
files verified for reuse, remaining files, and failed files. The terminal reports
these counts on success or the failed item on interruption. If a disconnected or
full disk prevents saving progress, resume uses the last successfully saved report.
This is a local, single-worker copy; do not run concurrent resumes on one staging
directory. Moving the final directory does not depend on the original paths in
the progress report.

`session quality --no-timeline` reports source-local captured durations, explicit
gaps, unfinished files, unresolved placement, and journal diagnostics. It does
not follow continuation documents or hash media. Intentional silence suppression
and discarded short captures are informational; known loss and incomplete
evidence are warnings. Unreadable documents, journals, or analyzed audio produce
errors and exit status 1. Advisories and warnings alone do not fail the command.

The fragment-level report selected by `--analyze-audio` reads blocks of at most
48,000 frames. By default it measures the first 60 seconds of each fragment and retains up to 100
near-full-scale runs per channel. Configure these limits with
`--analysis.max-seconds` and `--analysis.max-runs`; omitted frames/runs are reported.
`--analysis.near-full-scale-dbfs` defaults to −0.1 dBFS. These advisories do not
prove clipping, and quiet channels receive measured peak/RMS levels, not a
“bad microphone” verdict. Peak/RMS use normalized linear amplitude, with 1 as
full scale. Run ranges are half-open and clipped to the analyzed range.
Unmapped audio retains asset offsets without invented source positions. The
report never changes the recording; use `record check` for full media integrity.

For each stereo fragment, the audio report includes left and right active-window
counts and the median, 10th, and 90th percentiles of signed correlation. It uses
the same blocks of up to 48,000 frames as the audio scan and skips blocks shorter
than 2,048 frames. A channel counts as active at or above −60 dBFS RMS after DC
removal. Correlation uses only windows where both channels are active. If there
are no such windows, the correlation fields are `null`.

```console
recs session quality /path/to/session --analyze-audio --analysis.coherence --json
```

The optional coherence spectrum uses overlapping 2,048-frame Hann windows from
blocks where both channels are active. Each array index multiplied by
`bin_width_hz` gives its frequency. Values range from 0 to 1, with `null` for
frequency bins more than 60 dB below either channel's peak spectral power. Low
correlation is a reason to audition a pair. It can occur with independent mono
feeds or with intentional stereo, such as a hard-panned mix.

For a long session, scan its full duration and write an interactive local report:

```console
recs session quality /path/to/session --html > timeline.html
```

By default the command scans the full stereo timeline and prints up to 100 lines
of markers, sustained stereo changes, and coverage. With `--html`, stdout holds
only the HTML report. It has one lane per stereo pair, separate panels for capture
clocks, and toggles for saved markers and detected changes. Select an entry to
zoom to it, or use the zoom and position controls and hover for RMS and
correlation. Missing audio and intentionally suppressed silence have distinct
patterns. The horizontal axis follows captured frames, so it excludes unknown
lost duration. Markers without positioning evidence appear in a separate list.

Use `--json` for the underlying window data. To include a coherence
spectrum in JSON or HTML, add `--spectrum STREAM START_FRAME END_FRAME` using a
stereo stream name and frame positions on its capture clock. The report treats
weak correlation as evidence to audition a passage. Different players can reuse
a pair without creating a detectable change.

Search the session library without decoding media:

```console
recs sessions /path/to/recordings --source x18 --marker solo --media audio --limit 20
recs sessions /path/to/recordings --since 2026-09-01 --before 2026-10-01 --incomplete --json
recs sessions /path/to/recordings --warning "offline"
```

Filters combine with AND. `--source`, `--track`, `--marker`, and `--warning`
use case-insensitive substring matching. Tracks include their source prefix;
marker text includes journal labels and pressed keys. `--warning ""` matches any
warning. Dates use the capture timestamp's recorded calendar date, not the file
modification time or a conversion to another timezone. `--since` is inclusive,
`--before` exclusive; unknown dates do not match date filters. `--incomplete`
includes open documents and unresolved audio placement. Captures without a
`recording.toml` remain outside this document-based library.

Results include matching reasons and use deterministic path order. The default
limit is 100; additional matches and unreadable documents are reported to stderr,
including with JSON output. A malformed document does not hide healthy sessions.
Search reads metadata and journals afresh, so moving a library needs no reindexing.

List markers, preview an extraction, then render it into a new session:

```console
recs session markers /path/to/session
recs session extract /path/to/session --clock clock-EXAMPLE --start-marker 1 --end-marker 2
recs session extract /path/to/session --clock clock-EXAMPLE --start-marker 1 --end-marker 2 --destination /path/to/extracted
```

Use the clock ID and numbered markers shown by `session markers`; repeated labels
are deliberately not selectors. `--tracks` restricts extraction to exact stream
IDs on that clock; otherwise all its audio streams are selected. For a passage
around one marker, omit `--end-marker` and provide `--lead` and/or `--tail` in
seconds. Durations round once to source frames; lead/tail are trimmed to the
common selected-track extent. Preview JSON (`--json`) includes requested and
resolved half-open frame ranges and the original marker evidence.

New explicit marks anchor to the latest processed block boundary received from
each active source. They do not claim the sample at button-press time: backlog
can make those anchors older. Historical marks and keyboard events without frame
evidence remain listable but cannot be extracted automatically. Independent
capture clocks, including reconnects, are never aligned by this command.

Extraction requires a sealed, mapped recording with full-channel output ports.
It writes float32 WAV tracks, `edit.toml`, and the usual recording/journal files,
with marker provenance in the `edit_started` entry. Gaps render as silence under
the existing renderer's rules. Original files are not rewritten, destinations
inside the original session are refused, and existing destinations are not reused.

Export aligned tracks for another editor:

```console
recs session handoff /path/to/session --clock audio:device --start-frame 0 --end-frame 480000
recs session handoff /path/to/session --clock audio:device --start-frame 0 --end-frame 480000 --destination /path/to/handoff
```

The preview is read-only. Rendering creates equal-length 32-bit float WAVs with
a shared source-frame origin and a JSON sidecar preserving track identities,
channel order, gap reasons, and applicable markers. Only one sealed, unlinked
segment and one capture clock are supported; no cross-device alignment is inferred.
See [Aligned track handoff](doc/track-handoff.md) for the sidecar contract.

Preview recovery of a stopped, interrupted capture, then create a separate copy:

```console
recs session recover /path/to/interrupted --json
recs session recover /path/to/interrupted --destination /path/to/recovered
```

Recovery verifies journal-referenced media in one version 4 capture segment.
Completed files with valid native timing become ordinary streams. Readable audio
without completion evidence is copied as unplaced assets, listed in
`recovery-report.json` without invented ranges or output ports. Missing, invalid,
ambiguous, and unsupported unfinished event files are explicitly omitted.
Intentional discards remain discards. Continuations and unreferenced files are
not scanned. A torn final JSON line is supported; interior journal corruption
requires separate investigation.

The original journal is preserved byte-for-byte under `evidence/`; media bytes
are unchanged. A new operation journal and sealed `recording.toml` describe the
recovered subset. Sealing means the recovery completed, not that the original
capture was complete. Original timestamps remain in the preserved evidence;
the new header/footer describe the recovery operation.

Recovery writes to a staging directory beside the destination, verifies the
copy, and only then publishes it. Failures leave originals unchanged and report
the retained partial directory. Existing destinations and destinations inside
the original session are refused. Stop capture before inspection or recovery;
changed evidence causes recovery to fail rather than silently use another version.

`recs edit` reads TOML edit definitions or installed edit commands and writes a
new session directory containing generated media, the resolved `edit.toml`, and
a new `recording.toml` and capture journal. Each installed edit command provides
Tyro-generated `--help`.

An offline edit can use verified volume, HTTPS, or Git recording assets with
`--asset-policy /path/to/assets.toml`. The operator-owned policy supplies an
absolute cache root, a credential scope, per-asset byte and network-time limits,
and exact approved URLs:

```toml
cache_root = "/var/cache/recs/assets"
credential_scope = "studio-edit"
maximum_bytes = 1073741824
timeout = 30
approved_https_urls = ["https://media.example.org/take.wav"]
approved_git_urls = []

[capacity]
maximum_object_bytes = 10737418240
maximum_staging_bytes = 2147483648
minimum_free_space = 1073741824

[[volumes]]
volume_id = "e44a2ec7-54d2-4b35-88e4-582d978c4e44"
root = "/Volumes/Field Recordings"
```

Each volume root must be a mount whose measured UUID matches the policy ID.
For remote Git acquisition, add `git_transport_repository` pointing to an
existing bare repository on storage with a hard quota. Without that setting,
previously cached Git bytes can still be used if the repository URL is approved.
The policy grants no URL implicitly and contains no credentials. HTTP response
headers are not configurable here. Without `--asset-policy`, edits retain the
existing session-relative file behavior. The policy applies to ordinary edit
commands; composition, calibration, and recording playback have separate paths.

Offline edits decode, mix, normalize, hash, and encode audio in blocks of at most
65,536 frames. Prepared sources and intermediate results use temporary float32
backing files, preserving the prepared snapshot without lossy intermediate
encoding. RAM use scales with graph width and block size, not recording duration.
Temporary storage can require four bytes per sample per channel for each live
source or output; sparse timeline gaps may use less physical disk space. Files
are released with their prepared audio objects, including shared channel views.
`--dry-run` plans from metadata without rendering sources or intermediates.
Ordinary edit previews remain TOML, with resource estimates in comments;
composition previews describe stages and their estimates. Calibration previews
report audio-dependent results as unknown rather than running analysis.
Use `--scratch-directory /existing/directory` on an edit invocation to place all
its temporary audio there. The default remains the system temporary directory;
capture settings are unchanged. Space checks count full logical storage without
assuming sparse-file savings and combine scratch and known output requirements
when they share a filesystem. Estimates exclude interpreter and codec overhead,
do not predict compressed sizes, and cannot reserve disk capacity.
See [Edit resource planning](doc/edit-resources.md) for the assumptions and limits.

Older sessions require explicit conversion with `recs session migrate` before
editing or export. See [Recording and Sequence Scores](doc/recording-format.md)
for conversion, verification, and historical timing limitations.

Recovery inspection is explicit. Run `recs session recover-scan ROOT` to
recursively inspect session journals under a selected root and write
`recs-recovery-report.toml` beside unfinished sessions. Recording and profiling
do not automatically inspect historical sessions or update recovery reports.
Use `recs session recover` to inspect and salvage a stopped recording.

Sample instrument definitions belong to [uFor](https://github.com/rec/ufor).
SFZ import/export and sample inspection belong to
[safaz](https://github.com/rec/safaz).

## Reference Documentation

- [Glossary](doc/glossary.md)
- [Runtime Architecture](doc/runtime-architecture.md)
- [Session Directory](doc/session-directory.md)
- [Recording and Sequence Scores](doc/recording-format.md)
- [Audio Arrangement Scores](doc/arrangement-format.md)
- [recs Protocol](doc/recs_protocol.md)
- [Configuration Units](doc/configuration-units.md)
- [Sample Instrument Scores](https://github.com/rec/ufor/blob/main/doc/instrument-format.md)

Current unfinished design work is kept under `plan/`. Historical reviews and
completed plans are deliberately not retained as product documentation.

Profile real or synthetic audio devices with Python 3.15 using `--profile` or
`--profile-fake=18:10`. See [command-line profiling](doc/profiling.md).

Finite-asset policy files may set `offline = true` to require already verified
cached bytes for every selected asset. This mode never fetches a missing URL or
Git object and still checks host authority. Identities must include both hash
and byte length; an explicitly configured volume ID can be used while its disk
is disconnected. With a resolver policy, session export preflights the complete
asset set and holds its verified streams until publication. Every export also
writes `asset-manifest.toml` and verifies its members before publishing the new
directory. Existing destinations and the interrupted-export resume protocol
retain their previous behavior.
