# Configuration units

Use bare numbers in the default units or strings with explicit units. The same
validation applies to CLI options, saved settings, profiles, and RPC `set_cfg`.

```sh
recs --quiet-before-start 250ms --longest-file-time '2 h' \
     --ui-refresh-rate 20Hz --minimum-free-space 1GiB
```

| Settings | Bare-number unit | Examples |
| --- | --- | --- |
| Recording durations, buffer duration, OSC periods | Seconds | `"10ms"`, `"2 min"`, `"1h"` |
| Waveform bucket and batch lengths | Whole milliseconds | `"20ms"`, `"0.1s"` |
| UI refresh rate | Hertz | `"20Hz"` |
| Minimum free disk space | Whole bytes | `"500MB"`, `"1GiB"` |
| Memory reserve | Whole decimal megabytes | `"500MB"`, `"1GB"` |

Seconds also accept `MM:SS` and `HH:MM:SS`. Use `min` for minutes and
case-sensitive storage symbols such as `MB` (decimal) and `MiB` (binary).
Conversions must satisfy the field's range and granularity. For example,
`0.5ms` is invalid for a whole-millisecond waveform bucket.

Disk alert, emergency, and pause lists accept capacities or durations. Duration
reserves use the measured write rate. Only these lists accept `10m` for ten
minutes. Saved settings use byte strings or second strings such as
`"1073741824"` and `"600s"`.

Quote unit strings in TOML and JSON. Ordinary settings save normalized
magnitudes, so `quiet_before_start = "250ms"` is saved as `0.25`.
