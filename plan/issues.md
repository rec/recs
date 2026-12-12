# recs review, 2026-12-12

## Resolution record

All 32 findings from the review of `c21c2848` are addressed. The original
findings below describe that revision. Use the table for current behavior.

| Item | Resolution |
| --- | --- |
| 1 | Windows PID checks open a synchronization handle. Redirected stdin uses a reader thread so instance heartbeats continue. |
| 2 | Exclusions apply to emitted channels. Explicit pairs can split and overlapping selections fail. |
| 3 | Later writers retain their pending blocks after a mid-batch failure. The three-track replacement test compares every WAV with its source. |
| 4 | Reserve the directory and open the new journal before linking. Capture can resume on the old journal if opening fails. A failed handoff after linking explicitly stops recording. |
| 5 | MIDI writers created solely for disconnected ports during replay finish before status or reconnect. |
| 6 | Saved and requested tracks use the same mono and adjacent-pair bounds with device coverage checks. |
| 7 | Journal sync errors retain one message and a count. The retry interval starts with each attempt. Live and final reports include failures. |
| 8 | Claim the destination settings before loading. Release the claim on load failure. |
| 9 | Reject malformed bundle headers, missing padding and excessive nesting. Retain the datagram and keep polling. |
| 10 | Playback owns its output until worker exit. A timed-out stop blocks replacement and capture resumption. Each runner has its own completion queue. |
| 11 | Snapshot output drains queued events before handing delivery to the reader. |
| 12 | GUI shutdown closes late clients and gives the terminal message a bounded send. |
| 13 | Poll deadlines precede discovery. Reuse the chosen disk from one snapshot. Volume utilities time out after one second per probe. Windows uses volume IDs. |
| 14 | A broken control sender stops accepting commands, clears pending work and reports failure to its owner. |
| 15 | MIDI storage errors notify disk handling and warn about the affected event. The rest of the batch continues. |
| 16 | Marker checks compare recorded identity fields. Tests cover a journal without hashes and a changed sealed journal. |
| 17 | Clearing labels restores aliases and defaults. Unassigning a musician clears matching generated labels. |
| 18 | A failed required save reports a live, unsaved change and journals a warning. A restart can restore the old settings. |
| 19 | Playback validates channel count, sample rate and fragment extent before reading audio. |
| 20 | Jumps use the selected session list. A newly discovered session cannot shift a jump. Source ties have a stable ordering. |
| 21 | Zero nonfinite samples and warn with frame bounds. Preserve the rest of the window and weight the meter by frames. |
| 22 | MP3 conversion replaces only the sample array, retaining driver status on silent input. |
| 23 | Cache all active encodings together. Account for final sizes on close and report the track stop. |
| 24 | Text alone limits findings. HTML and JSON retain all groups and individual lane onsets. |
| 25 | Sweep sorted endpoints with active counts and include trailing loss. The overlap regression covers two encodings, short captures, silence and overflow. |
| 26 | Hover and zoom binary-search each lane and traverse only visible intervals. |
| 27 | Reuse validated staged assets, track remaining paths by key and cap periodic checkpoints at 100. Verify the final package independently. |
| 28 | Recovery uses reccy's exclusive directory publication. A racing empty destination survives with staging intact. |
| 29 | Use instance, sender, receiver and meter names. Separate arrangement generation from recipe lookup. Remove the unused time parser and Poetry lockfile. Round durations before splitting minutes. |
| 30 | The README covers fresh journal discovery, recorded hashes and four quality report choices. |
| 31 | The terminal refreshes session and disk data every five seconds. The protocol distinguishes JSON startup data and lists playback updates. |
| 32 | Installation and a first recording lead the README. OSC setup is under capture, Windows volume requirements are beside card replacement and contributor details are in CONTRIBUTING.md. |

### Verification scope

Local macOS tests use fixtures and fault injection. The fragmented timeline
tests took 0.97 s for 5,000 clips and 1.14 s for 10,000 clips, including
fixture setup and assertions. Looking up the final interval of 15,000 in
the HTML helper took 14 endpoint comparisons. This measures lookup work,
not browser rendering time.

Export eliminates one full staged payload read per new asset and two per
resumed asset compared with the reviewed code. These are counts from the
code paths, not measured physical disk traffic. Large exports checkpoint in
batches. A crash can require recopying files since the last checkpoint.
Interruption, corrupt resume data and corruption before final verification
are covered by tests.

No native Windows run, physical card swap or live device hotplug was performed.
The audit established no native pointer lifetime fault or circular lock wait.

## Original findings

Paths start under `recs/` unless otherwise indicated.

## Recording and data integrity

### 1. Critical. Checking a PID can terminate a Windows recorder

`daemon/listening.py:63` calls `os.kill(pid, 0)` on each instance before
checking its identity. `daemon/instances.py:412` does the same for legacy
settings claims. On Windows, zero takes the termination path in
[Python's os.kill](https://docs.python.org/3.13/library/os.html#os.kill).
A stale descriptor can even name a different process after PID reuse.

Remove both Windows probes. Use a read-only process query for existence and
the existing instance identity exchange for ownership. Keep an unreachable
instance of uncertain status unknown in the backup bridge. Test with a
simulated Windows process API and assert neither path sends a signal.
Also replace the stdin wait in `watch_listening` on Windows, where
[select accepts sockets only](https://docs.python.org/3.13/library/select.html#select.select).
Check heartbeat delivery and EOF with redirected stdin.

### 2. High. Explicit selection can put an excluded microphone back on disk

`cfg/track.py:76-119` subtracts excluded channels, then yields the original
included tracks, even the leftovers at the end. Include device channels 1-2
and exclude 2. The remaining set contains 1, but the writer still gets 1-2.
Including and excluding the same mono channel also yields it.

Apply exclusions to the emitted layout. Preserve explicit mono boundaries,
split a partially excluded pair and reject overlapping explicit selections.
Assert the resulting writer channels in both readiness and capture, including
aliases that resolve to the same channel.

### 3. High. A failed write loses the current window on later tracks

In `runtime/source_recorder.py:582-650`, the source pops a window before
iterating over writers. An exception in writer A stops every writer and
returns before B sees the window. During failover, `audio/channel_writer.py:214-238`
can replay only blocks each writer actually received. B loses that interval
even if the replacement disk is ready immediately.

Keep the in-flight window and per-writer progress until every track has
accepted it or recorded a loss. Inject a write failure on the middle of
three active tracks. Check original frame ranges across the replacement
and ensure retry does not duplicate the first track in the new session.

### 4. High. New-session failure can strand capture or break the chain

`runtime/recorder.py:530-573` writes the forward link and finishes the old
journal before opening the next one. If another process claims the proposed
directory, `_start_record` at 772-793 selects a suffix after the link has
been written. The old session can point to someone else's recording. If
opening fails, the command can return an error while audio remains suspended.

Reserve the actual directory before writing the link. Define a recoverable
failure path before closing the old journal and an explicit stopped state
afterwards. Test a directory collision and a failed journal open separately.
Check both directions with `read_recording_chain` and check writer state.

### 5. High. MIDI disconnect during a card swap leaves an orphan writer

`midi/recorder.py:111-181,306-335` removes the port and its selector on
disconnect. Replaying a buffered message then creates a writer for that
absent port. Status indexes `port_selectors[name]` for every writer and can
raise `KeyError`. Stop iterates only live ports. Reconnection can overwrite
the writer before its finish record is written.

Finish backlog-only writers during replay. Test this exact sequence by
suspending, buffering a note, unplugging, opening the replacement session,
reading status, reconnecting and stopping. Verify exactly one copy of the
note and a finish record for every start.

### 6. High. Bad saved layouts bypass the channel bounds used by readiness

`cfg/settings.py:18` accepts arbitrary integer lists. In
`runtime/device_lifecycle.py:575-592`, saved tracks [1,3] and [2] pass
coverage and duplicate checks for a three-channel device. The tuple branch
in `cfg/track.py:14-29` skips validation. The first track slices three columns
and opens a two-channel file. A reversed pair can yield an empty block.

Share one mono or adjacent-pair validator across loading, readiness and
live edits. Validate the device limit before starting a source. Include
empty, reversed, nonadjacent and overlapping definitions in the checks.

### 7. High. Persistent journal sync failures accumulate silently

`recording/session_record.py:253-282` advances the sync timer only on
success. After a persistent fsync error every write retries and appends
another string. `recording/recording_session.py:70-119` drains these errors
only on finish. A long-running recorder can spend increasing resources on
an error the operator cannot yet see.

Report the first failure immediately, count repeats in bounded space and
schedule retries from the last attempt. Preserve the final sync result.
Simulate many failed writes followed by a successful sync and check that
the earlier loss of durability remains visible.

### 8. High. Project settings are read or created before claiming ownership

`runtime/recorder.py:882-900,992-1046` loads the target workspace before
acquiring its settings claim. Two switchers can initialize the same project.
An existing owner can also save and release between the read and acquisition,
leaving the new owner with stale data it can later save over the fresh copy.

Acquire the target claim before loading or creating it. Keep the old claim
until the switch commits and release the new claim on load failure. Use a
barrier between two switchers to verify the losing process never writes
target settings. This is a useful boundary to extract from the 1,201-line
Recorder module, including the rollback paths now split across two handlers.

### 9. High. A malformed OSC packet can interrupt the recorder loop

`osc/codec.py:25-56` recurses twice per nested bundle and copies the
remaining payload at each level. Only ValueError becomes a decode error.
A deeply nested datagram can raise RecursionError through
`osc/recorder.py:349` into `runtime/recorder.py:420`. Separately, a bundle
shorter than its 16-byte header decodes as empty, and a final blob can
omit required padding.

Bound nesting, check header and padded lengths and preserve undecodable
raw packets with one error. Follow each bad packet with a valid message
and verify the next poll still processes it.

## Concurrency and liveness

### 10. A late playback error can stop the next session

`audio/playback.py:108-115,170-195` permits a timed-out worker to report a
late close error. `runtime/playback_control.py:65-113,180-188` drops the
runner, resumes capture and reuses a single result queue. If runner A
fails after B starts, polling A's result stops B and may resume recording
during playback. Keep ownership of A until closure, identify completions
by runner and reject overlapping output. Block a fake close past the
deadline and release it after a second play request.

### 11. Live events can overtake the initial watch snapshot

`daemon/watch.py:61-96` sets pending to None and releases the lock before
printing the snapshot or replaying buffered events. A reader callback can
print first. Older queued rows can then overwrite newer rows. Serialize
snapshot emission and queue draining through one consumer. Pause snapshot
output while delivering two numbered updates and check JSON order and the
last displayed row. See the ordering promised in `doc/recs_protocol.md:833`.

### 12. The GUI shutdown message shares a disposable row slot

`daemon/gui_ipc.py:291-309,418-467` queues shutdown and immediately closes
the listener, clearing its pending message. Delivery depends on thread
scheduling. The accept loop can also append a listener after shutdown has
copied the client list. Check shutdown under the registration lock and
close late connections. Give the terminal message a bounded send before
closing. Exercise both a delayed writer and an accept racing shutdown.

### 13. Disk discovery can stall all recorder controls

`runtime/recorder.py:583-614` builds the replacement UUID set before
`runtime/card_replacement.py:destination` checks the next poll time.
It can enumerate disks again inside that method.
`recording/recording_paths.py:112-136` runs diskutil or findmnt synchronously
without a timeout. A blocked probe holds up MIDI, OSC, source draining
and stop requests. Gate discovery first, reuse one mount snapshot and
bound the probe. Verify calls per interval and a stalled utility. Windows
enumerates drive letters but has no UUID implementation, so card replacement
cannot identify the current disk there.

### 14. A failed source control sender keeps accepting commands

`runtime/source_process.py:52-135` exits the sender thread on a broken
connection without recording the failure. Publishers keep merging state or
queueing commands while the child can still appear alive. Propagate failure
to the owner, fail outstanding commands and stop accepting new ones. Test
a closed control pipe with the update pipe still delivering audio status.

### 15. A write error can discard the rest of a MIDI batch

`midi/recorder.py:poll, _drain, CallbackPort.iter_pending` removes a whole
queue snapshot into a list. A writer exception loses the remaining list
and removes the input as though it had failed. Unlike the finish path,
poll does not call the disk write error callback for that write. Separate
port failures from storage failures. Fail the second write of three and
verify the last event is retained or counted as lost.

## Measurements, identity and user-visible behavior

### 16. Default quality and marker reports can fail on a healthy journal

`recording/read.py:15-22` calls prepare_recording with verification disabled.
`recording/finalize.py:134-142` therefore leaves the journal hash and length
unset. `recording/markers.py:31-39` hashes the journal and compares whole
identities for equality. Even a journal with no markers fails that test.
The timeline catches the error and `recording/session_quality.py:326`
returns failure. Finalization is off by default.

Use `recording/files.py:content_matches` to check the evidence actually
present. Compare markers and exit status before and after finalization,
then change a hashed journal and confirm the mismatch still fails.
The current timeline fixture supplies a sealed journal identity.

### 17. Removing names leaves stale performer labels

`runtime/full_state.py:64-71` only overwrites matching labels. Sending
an empty name map leaves the previous performer in rows even though
`cfg/track_names.py:track_name` now returns an empty name. In
`runtime/recording_track_config.py:322-365`, removing all assignments
also skips the instrument label cleanup done for a specific source.
Rebuild labels from aliases and channel defaults on each replacement.
Check a clear, a project switch and both forms of musician removal.

### 18. A required save can fail after a musician edit is visible

`runtime/recording_track_config.py:158-190,218-267,540-559` changes the
roster, assignments and potentially writer labels, then rethrows a required
save error. A caller retrying a failed rename may find the old key gone.
Prepare the proposed settings first and publish the change only once saved,
or explicitly report that the change is live but unsaved. Simulate a full
disk and compare the RPC result, current roster, journal and restart state.

### 19. Playback can silently duplicate mono into stereo

`audio/playback.py:38-66` checks frame count only. NumPy broadcasts a
one-column read across a two-column target. A sample-rate mismatch changes
pitch and duration. An incompatible wider array raises ValueError outside
the worker's handled failures. Check channels, rate and extent on asset
open, as in `edit/record.py:196-207`. Require a named failure and capture
resumption for each mismatch.

### 20. Session jumps use an index from a different library snapshot

`runtime/playback_control.py:135-150` converts a target to a negative index
using cached paths. Play scans again. With A and B, jumping back from B
computes -2 for A. If C appeared, -2 now selects B. Resolve the intended
path once and report if it disappeared. Also give tied default sources
in `audio/playback.py:217-233` a stable tie-breaker instead of set order.

### 21. Live measurements can stay invalid after one bad sample

`audio/block.py:extrema` propagates NaN. A nonfinite stereo volume can
suppress a loud valid channel in `audio/channel_writer.py:190`.
`misc/counter.py:MovingBlock` adds it to a running sum that stays NaN after
eviction. Its duration also depends on the first block length, although
`runtime/capture_windows.py` emits partial windows. Define a visible bad
sample policy, use frame-weighted metering and verify recovery after one
bad window followed by clean audio. The offline reader already checks
finiteness in `recording/audio_quality.py:100`.

### 22. Converting MP3 input samples drops capture status

`runtime/source_recorder.py:586-593` constructs a new Update with only the
array and timestamp. The later status warning and forced write condition
see an empty status. Replace only the array field. Test a quiet float32
window carrying a nonempty driver status with MP3 output enabled.

### 23. Simultaneous encodings undercount disk usage

`audio/channel_writer.py:299-307,398-403` appends all output formats at
once. `misc/file_list.py:20-49` freezes every size except the last, often
before the first sample is written. Closing a file need not refresh even
the last cached size. Track the full active set and finalize sizes at close.
Compare the displayed total against both files after writing WAV and FLAC.

### 24. A text limit removes graphical findings

`recording/stereo_timeline.py:194-204` spends the shared finding budget on
markers first. At 97 marker positions the HTML detected-change toggle has
nothing left to show, even for a long left-only interval. One marker can
consume multiple rows on separate clocks. The overflow fixture in
`test/recording/test_stereo_timeline.py:149` already contains three omitted
findings. Apply the line budget in the text renderer and retain the changes
for HTML and JSON. Label the grouped time separately from each lane's exact
onset when nearby changes are merged.

## Cost, reuse and clarity

### 25. Closing a fragmented recording does quadratic work

`recording/capture_events.py:139-166` scans all captured, observed and
discarded spans for each adjacent boundary. Thousands of short clips can
delay final updates during shutdown. Sweep sorted endpoints with active
counts, preserving captured precedence and merging equal adjacent gaps.
Compare with the current output on overlapping encoding variants, discarded
clips and overflow, then measure scaling when the clip count doubles.

### 26. Long reports rescan every window on each interaction

`recording/stereo_timeline.html` searches a lane from the beginning on
each pointer move and traverses all windows on each zoom or pan. At 48 kHz,
250 minutes across eight pairs produces about 120,000 full windows before
fragment splits. Binary-search the sorted bounds, draw only visible windows
and measure hover near the end. Keep every window available for inspection.
The Python playback reader already uses this indexing pattern.

### 27. Export repeatedly hashes the same bytes and rewrites full progress

`recording/session_export.py:106-125,175-216,253-308` hashes local sources,
checks staged bytes after copying, checks them again after all copies and
then verifies the package. Resumed files get another initial check.
Removing paths from a list and serializing all paths after each asset also
costs quadratic work in asset count. Measure both bytes read and checkpoint
bytes written. Reuse reccy's stream identities and retain a final independent
verification plus source-change detection. Test interrupted resume and a
staged file modified after its initial verification.

### 28. Recovery publication duplicates a stronger existing primitive

`recording/session_recovery.py:305-309` checks the destination and renames
separately. On POSIX a newly created empty directory can be replaced in
between. Use `reccy.runtime.asset_sets.publish_directory` as session export
already does. Verify the competing directory survives and staging remains
available. Avoid applying this change to intentional replacements.

### 29. Several names hide different operations

- `daemon/listening.py:ListeningWatcher` also aggregates integer writer
  counts. Name the shared watcher for instance aggregation. Keep the
  distinct listening and writing terms in public output.
- `runtime/source_process.py` owns SourceControlTransport while
  `runtime/source_transport.py` owns SourceControlHandler and
  SourceUpdateTransport. Group the pipe endpoints by direction and use
  sender and receiver names so ownership and error propagation are obvious.
- `edit/commands.py` spans 722 lines of recipe lookup, track selection,
  generation and automation. Keep lookup there and move generation with
  its crossfade logic when that code next changes. `misc/counter.py`
  contains only a volume meter and belongs alongside the audio blocks.
- `base/times.py:to_time` has no in-tree production caller. Its test misses
  fractional seconds above 59 and `to_str` can round to 60.000 without
  carrying the minute. Check external use before removal. Also confirm
  whether the tracked poetry.lock has any consumer alongside uv.lock.

## User documentation

### 30. Correct the session discovery and verification instructions

The root README at lines 372-373 excludes journal-only sessions, but
`recording/read.py:find_recordings` and `recording/session_browser.py:scan`
include them. Give one example using a freshly stopped session. Explain
that checking can only compare hashes that were recorded. Group the four
quality invocations together so users can choose full scan, metadata,
fragment analysis or redirected HTML before reading about thresholds.

### 31. Distinguish current watcher data from startup values

`doc/recs_protocol.md:822-836` describes a live disk countdown and card
state. `daemon/watch.py:86-110,191-210` updates rows and errors only.
The countdown starts from the original estimate, and pause, session and
free space can stay stale across a disk change. Label snapshot values and
refresh on relevant changes. The playback event table at line 845 also
omits pause, resume and jump publications in `runtime/playback_control.py`.

### 32. Keep reference internals out of the first recording workflow

The root README puts test worker scheduling before installation and
combines capture, recovery, editing and asset policy in one long walkthrough.
Lead with installation, input selection, output location and how to confirm
a recording. Move test commands and the source directory table in
`doc/runtime-architecture.md` to contributor material. Keep the OSC example
with capture setup. Link to the protocol for field definitions and document
the Windows card limitation beside the card replacement command.

## Additional work beyond the prompt

None.
