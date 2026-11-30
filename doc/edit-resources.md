# Edit resource planning

```sh
recs edit clip /path/to/session/recording.toml --dry-run
recs edit compose composition.toml /path/to/session/recording.toml --dry-run
```

A clip preview prints the score and estimates. A composition preview reports
each stage, including nested arrangements. Previewing a session uses score
metadata. Raw audio inputs still need header inspection and hashing.

Scratch estimates use four bytes per frame per channel, including silent gaps.
Composition totals count stages together and can overestimate shared storage.
The RAM figure covers renderer audio buffers. Compressed output sizes and
stages at or after calibration may be unknown.

Use `--scratch-directory PATH` to choose an existing directory for the entire
invocation. The default is the system temporary directory. recs checks known
requirements before allocating and adds scratch and output requirements when
they share a filesystem. The checks reserve no space.
