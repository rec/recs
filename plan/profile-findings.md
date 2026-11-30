# Profiling follow-up

- On the Pi, repeat the fake-device baseline and profile representative hardware
  with silence transitions. Measure queue age, callback variation, and peak
  processing latency across runs. The macOS follow-up processed every frame but
  had slower worst-case windows despite lower cumulative detection cost.
- Revisit write batching if the Pi shows a bottleneck. In the local 14-track
  benchmark, 100 ms writes saved 0.4–2.6% over 50 ms writes for FLAC. The current
  gain does not justify introducing pending writes across silence decisions,
  file rotation, flushes, and recovery.
- Consider removing periodic discovery process replacement for fixed fake
  inventories and precomputing repeating synthetic audio to reduce the
  profiler workload. Verify that real-device refresh and fake callback pacing
  remain representative.

See [profiling instructions](../doc/profiling.md).
