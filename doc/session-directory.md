# Find and check a session

Search the directory where you recorded. A marker search matches part
of the label, ignoring case.

```sh
recs sessions takes
recs sessions takes --marker solo
```

In these guides, replace `SESSION` with a listed directory, for example
`takes/-default-/2026/09/07/20-15-15`. Quote paths containing spaces.

```sh
recs session show SESSION
recs session markers SESSION
recs record check SESSION
```

A successful check exits with status 0. It reads the media and compares
any saved hashes. Without earlier hashes, it cannot establish that the
bytes are unchanged.

## Keep the session together

Keep `session-record.jsonl` with the media folders when moving a session.
You can browse, play and edit a stopped recording directly from its journal.

To save an index and hashes for future checks, run the following command
once you have stopped recording. Keep the resulting `recording.toml` too.

```sh
recs session finalize SESSION
```

Finalizing a closed recording also writes a baccy contribution beside
the first session directory. For example, `takes/solo.contribution.json`
points to `takes/solo`. Keep the linked sessions under the same parent.
baccy follows the continuations and reports links outside that tree as
external. Later sessions in the chain do not need separate contributions.

For an older version 3 journal, run `recs session migrate SESSION` before editing.

## Make a portable copy

Use a new directory. Export includes linked sessions and checks the copy.

```sh
recs session export SESSION backup
```

If interrupted, repeat the command with `--resume` followed by the staging
path printed in the error. Keep the original media available until it finishes.

For a recording interrupted during capture, use [recovery](recovery.md).
