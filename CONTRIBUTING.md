# Working on recs

Run `uv run --locked --no-editable python -m pytest` from the repository root.
The suite uses four workers and keeps each test file in one worker. Add
`-n 0` to reproduce a failure serially.

## Where to look in the source

| Area | Package |
| --- | --- |
| Parent, source children, capture buffering, disk policy | `recs/runtime` |
| Journal, media references, finalization, recovery, export | `recs/recording` |
| Track writing, audio processing, playback | `recs/audio` |
| Configuration and device options | `recs/cfg` |
| Public RPC and private GUI transport | `recs/daemon` |
| Presentation and keyboard input | `recs/ui` |
| Offline arrangement preparation and rendering | `recs/edit` |

See [runtime architecture](doc/runtime-architecture.md) for process ownership
and [profiling](doc/profiling.md) for capture performance measurements.
