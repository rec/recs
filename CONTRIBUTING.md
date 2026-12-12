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

## Command-line profiling

Use Python 3.15 to run Tachyon on real devices or on synthetic inputs.

```sh
uv run --python 3.15 recs --profile
uv run --python 3.15 recs --profile-fake=18:10 --total-run-time 60
```

`18:10` simulates two devices with 18 and 10 channels. Each channel generates
a continuous sine wave at 48 kHz. Fake recordings default to the run's
`recordings/` directory. Use `--output-directory` to choose another location or
`--dry-run` to omit file writes.

Stop normally or set `--total-run-time` to save the reports. Each invocation
prints a `recs-profile-*` directory containing the parent and child HTML flame
graphs. Sampling covers all threads at 1 kHz wall time, including time spent
waiting. Use child reports for detection and encoding costs and the parent
report for orchestration. Test real hardware separately for callback variation,
overruns, and device loss.

Tachyon needs permission to read child-process memory. See the
[Python profiling documentation](https://docs.python.org/3.15/library/profiling.sampling.html).

## Synthetic capture soak on macOS

Run these in sequence with fresh output directories on the same volume.

```sh
uv run --locked --no-editable python scripts/capture-soak.py /private/tmp/recs-baseline
uv run --locked --no-editable python scripts/capture-soak.py /private/tmp/recs-loaded --disk-load
```

Each run lasts 900 seconds by default. It records a continuous stereo mix and
three intermittent stereo pairs. Ten other channels stay silent. The second run
adds bursts of writes to the recording volume. Compare `summary.json` for frame
counts, queue depth, and shutdown time. The RSS log samples the source process's
peak memory. The script checks the journal and decodes each FLAC to verify its
samples. Recordings and reports stay in the supplied directories.
