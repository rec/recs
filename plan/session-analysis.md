# October 16 capture investigation

Evidence is on `t.local` in
`/mnt/recordings/recs/-default-/2026/10/16/22-29-23`. This 22-minute session
covers part of the performance. The recording-time binary and effective
settings have not been established.

- X18 channels 7–8 were reported to be active almost continuously, yet the
  directory contains 202 files for that pair.
- Channels 17–18 have 42 surviving FLAC files with 71.2 seconds of stereo
  audio across 309.2 seconds. The roughly 238 seconds between surviving files
  are unclassified. Filename times have one-second resolution, and only FLAC
  headers were inspected.
- Eighteen of those files lack a matching start record. One has two. The
  journal also reports that the X18 input queue reached ten seconds and dropped
  frames. Some counts repeat and need deduplication before calculating loss.

Resolve which file boundaries came from silence detection, capture gaps,
rotation, or lifecycle changes. Recover the historical settings and callback
sizes if available, compare the journal and recovery report against the media,
and check whether other sessions or backups cover the missing intervals.
