# Command-line profiling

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
