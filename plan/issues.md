# Open code review findings

## 30. Extract the project switch transaction from Recorder

Project switching acquires a settings claim, snapshots the workspace, changes
the output destination, and rolls back on failure. Keep those steps under one
owner so rollback restores both the claim and workspace state. Preserve the
ordering of capture and session transitions.

## Further review

- Consider one command specification for the public RPC schemas, dispatch, and
  CLI. Keep command semantics in recs and extract shared execution machinery
  only when a second project needs it.
- Audit malformed or deeply nested OSC bundles, MIDI disconnects during rotation,
  interrupted export, cleanup failures that mask encoding errors, event subscriber
  fairness, nonfinite audio, journal close during unmount, and diagnostics after
  repeated source restarts. These are review targets, not confirmed defects.
