# Edit resource planning

```sh
recs edit clip /path/to/session/recording.toml --dry-run
recs edit compose composition.toml /path/to/session/recording.toml --dry-run
```

A clip preview prints the score and estimates. A composition preview reports
each stage, including nested arrangements. Previewing a session uses score
metadata. Raw audio inputs still need header inspection and hashing.

An edit needs four bytes of scratch space per channel per recorded frame.
Gaps between fragments take no scratch space. A recorded passage containing
silence still counts. The exported audio keeps its full duration, including gaps.
Calibration and composition previews can count the full timeline when coverage
is unknown. Composition totals can also count shared storage more than once.
The RAM figure covers renderer audio buffers. Compressed output sizes and
stages at or after calibration may be unknown.

Use `--scratch-directory PATH` to choose an existing directory for the entire
invocation. The default is the system temporary directory. recs checks known
requirements before allocating and adds scratch and output requirements when
they share a filesystem. The checks reserve no space.
