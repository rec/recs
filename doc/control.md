# Control a running recorder

Open a second terminal. These commands target the newest foreground recorder,
or the daemon if no foreground recorder is running.

```sh
recs control status
recs control mark "solo starts"
recs watch
```

If several recorders are running, list them and select one by process ID.

```sh
recs control instances
recs control --instance 1234 status
```

## Pause or listen back

`recs control pause` closes the current recording. Use `recs control resume`
to start a new session.

```sh
recs control play
recs control jump -10
recs control stop
```

This plays the latest completed session, jumps back ten seconds and stops
playback. Playback pauses capture. Stopping playback resumes capture only
if it was running before playback.

## Card replacement

```sh
recs control card-replace
```

Wait for confirmation before ejecting the old card through your operating
system. Insert the replacement before the reported deadline. Another eligible
mounted disk can be selected immediately. Check `recs control disk` to confirm
the destination. On Windows, use a drive letter distinct from the home drive
and a volume with a readable ID.

## Watch from another program

```sh
recs watch --json --events recording_tracks_count shutdown stopped
```

Read one JSON object per line. The first is a status snapshot. Subsequent
lines contain only the selected events. Omit `--events` for all events.

For all instances combined, use `recs watch --recording-tracks-count` to count
audio tracks writing files or `recs watch --listening` to detect hardware
capture even during silence. Keep stdin open. Treat `null` or a lost stream
as unknown when deciding whether to start a backup.

## Interpreting audio input status

The GUI status snapshot includes every configured hardware selector in
`configured_audio_inputs`. An unresolved selector starts with a null value.
After discovery, its last known device, source key and channel selection
remain available even if an open input disappears from the device list.

Use `missing_audio_inputs` as evidence of absence only when
`discovery_complete` is true. Fresh samples can still arrive on an open
input during a discovery failure. Check the channel rows for sample age
and write progress separately.
