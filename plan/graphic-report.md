# Offline stereo timeline report

## Goal

Review a saved recording of roughly 250 minutes in which musicians enter, leave,
and may reuse the same input channels. Give the operator a chronological report
of roughly 100 lines and a zoomable graphic with vertical lines at important
moments. Both views should answer where to listen and what changed on a pair.

A 16-channel live input defaults to eight adjacent stereo pairs when no track
layout was supplied. Some of those pairs may actually contain two mono feeds.
Showco handles track labels for future captures. This plan covers retrospective
analysis of saved audio. The live recording track count is unrelated to the
relationship between the two channels.

## Existing behavior

`recs session quality --analyze-audio` already reads audio in blocks and reports
each stereo fragment's left and right RMS, active-window counts, and the median,
10th, and 90th percentiles of signed correlation. Correlation is computed on
windows with enough signal on both sides. The activity floor is −60 dBFS RMS
after DC removal. With no jointly active window, correlation is undefined.
`--analysis.coherence` optionally reports magnitude-squared coherence by
frequency. The default analysis covers the first 60 seconds of each fragment.

A value near +1 indicates closely matching waveforms. A value near −1 indicates
a close match with reversed polarity. A value near zero indicates little
same-time linear correlation. Independent mono feeds and deliberately
hard-panned stereo can both score near zero. Conversely, two different performers
can use a pair in succession without a measurable transition. These observations
guide auditioning. Performer identity and decisions to split tracks require
session context.

## Analyze the session in time

- Add an explicit offline timeline mode to session quality. Keep its existing
  fragment report available. Read the selected recording across its full
  duration, using bounded blocks and the existing audio measurements. Retain
  window statistics for the report and discard decoded samples after each block.
- Start with roughly one-second measurement windows and summarize sustained
  behavior over several windows. Tune the minimum duration and transition
  thresholds against representative recordings. Use left and right RMS plus
  signed correlation to distinguish closely matched signals, polarity inversion,
  weaker correlation, and left-only or right-only activity. Preserve the signed
  values and coverage even when assigning a coarse display category.
- Use each mapped fragment's source-frame and asset-frame offsets. Keep a pair
  on the same lane across fragments on that capture clock. Avoid counting
  alternate encodings of the same captured interval twice. Measure actual
  overlap and gaps from the document. Show captured quiet, intentional silence
  suppression, and missing audio as distinct states. Keep unplaced audio out
  of the positioned timeline and report how much was skipped.
- Use separate panels for clocks without verified alignment. Keep reconnects and
  boundaries of unknown duration visible. A marker with a matching source-frame
  position can be drawn precisely. Keep a marker without usable positions in the
  marker list, where its recorded timestamp is still available.
- Compute coherence on demand for a selected interval. A spectrum aggregated
  across the whole show can hide frequency relationships that change as people
  reuse the pair.

## Text report

Merge adjacent windows with the same sustained behavior. Report the resulting
intervals or transitions with elapsed time, the pair label, and the evidence.
Examples include a pair becoming active, one side dropping out, a polarity
change, or the two sides shifting from closely matched to weakly correlated.
Use a minimum duration and hysteresis so momentary changes near a threshold
produce fewer entries.

Use one roughly 100-line budget for the full report. Group near-simultaneous
changes across pairs, prioritize saved markers and sustained changes, and use
duration and the size of the change to rank automatic findings. Print selected
entries in time order. Include a short coverage and omission summary so a quiet
report can be distinguished from an incomplete scan. If saved markers exceed
the text budget, keep all positioned markers available in the graphic and
report how many were omitted from the text.

```text
00:18:42–00:31:10  5–6    Both active, correlation +0.94
00:31:10–00:47:03  5–6    Right side only
01:22:08–01:38:40  5–6    Both active, correlation +0.06
```

## Graphic

Generate a self-contained HTML report that opens locally. Its overview shows
one lane per recorded pair, with an elapsed-time axis shared by lanes on the
same clock. Zoom to a passage for inspection. Use a diverging color scale for
signed correlation and distinct patterns for one-sided activity and missing
audio. Hover or select an interval to see the exact times, pair label, left and
right RMS, correlation, and available coverage.

Draw solid vertical lines for saved session markers and dashed lines for
automatic findings selected for the text report. Keep the two kinds
independently toggleable. Show marker numbers and labels on selection, keeping
the overview legible when markers are close together.

## Implementation and verification

1. Reuse the block decoding and stereo measurements in
   [audio_quality.py](../recs/recording/audio_quality.py) and the fragment mapping
   and validation in [session_quality.py](../recs/recording/session_quality.py).
   Keep window measurements and report selection logic separate so text and HTML
   use the same findings.
2. Reuse [markers.py](../recs/recording/markers.py) for marker names, numbers, and
   source-frame positions. Derive time labels from the recording's timebases.
3. Test matching, inverted, unrelated, left-only, and right-only audio with
   48 kHz WAV fixtures. Include a reused pair with activity in two separate
   passages, a short fluctuation that should merge away, a true gap, and a
   marker near a fragment boundary. Verify that long input stays within the
   text budget while its full analyzed duration remains visible in HTML. Check
   that the report can be generated without changing the saved recording.

## Additional work beyond the prompt

None.
