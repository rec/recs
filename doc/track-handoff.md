# Send aligned WAVs to an editor

Use a stopped, single-segment recording. Choose tracks from one capture clock.
List markers to find the clock ID and frame positions.

```sh
recs session markers SESSION
```

Replace `CLOCK` with the reported ID. Preview the first ten seconds of a
48 kHz recording. The end frame is excluded.

```sh
recs session handoff SESSION --clock CLOCK --start-frame 0 --end-frame 480000
```

Check that the interval fits every selected track. To limit the selection,
add `--tracks` followed by the stream IDs from the preview.

## Render and import

Repeat the preview command with a new destination.

```sh
recs session handoff SESSION --clock CLOCK --start-frame 0 --end-frame 480000 --destination stems
```

Import all the 32-bit float WAVs at the same position in your editor. Each
starts at the requested frame and retains its channel order and level.

Keep `handoff.json` with the WAVs. It records marker positions and explains
which silent intervals were suppressed during capture and which indicate
missing audio.
