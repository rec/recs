# Review stereo pairs over time

Use the [session directory](session-directory.md) as `SESSION`.
The default report shows markers and sustained changes in about 100 lines.

```sh
recs session quality SESSION
recs session quality SESSION --html > timeline.html
```

Open `timeline.html` in a browser. Select a marker or change to zoom in.
Hover over a lane to see left and right levels and correlation. The HTML
report keeps changes that did not fit in the text report.

## What to listen for

- **Left only or right only** can mean one microphone was recorded as a pair.
- **Weak correlation** can indicate separate performers or intentional hard panning.
- **Strong negative correlation** can indicate reversed polarity. Listen in mono
  before combining the channels.

Check each interval before splitting a pair. A different performer may have
used the same input later. Compare times within one capture clock. Suppressed
silence and missing audio have different patterns.

## Other reports

```sh
recs session quality SESSION --json
recs session quality SESSION --no-timeline
recs session quality SESSION --analyze-audio --json
```

Use JSON for every timeline window. Use `--no-timeline` for gaps and
unfinished files without scanning audio. Fragment analysis checks levels
and correlation for the first 60 seconds of each fragment by default.
Add `--analysis.coherence` to the last command for a frequency breakdown.
