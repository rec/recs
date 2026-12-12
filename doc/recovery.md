# Recover an interrupted recording

Stop the recorder first. Keep the original session and its media together.
Search your recording root for unfinished sessions, then inspect one.

```sh
recs session recover-scan takes
recs session recover SESSION
```

Replace `SESSION` with the directory you want to inspect. Review the
files marked for inclusion, omission or recovery without a timeline position.

## Save a separate copy

Choose a new directory outside the original session.

```sh
recs session recover SESSION --destination recovered
recs record check recovered
```

Read `recovered/recovery-report.json` before deleting or moving any evidence.
A successful check verifies the recovered files. It cannot tell you whether
the entire performance survived.

Recovery works on one segment at a time. Inspect any continuation separately.
If the copy fails, keep the reported staging directory and the original files.
