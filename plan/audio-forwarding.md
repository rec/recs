# Audio forwarding acceptance

recs forwarding and the [streamO consumer](https://github.com/rec/streamO/blob/main/doc/streamo.md)
are implemented. Qualify them together on the X18 and supported target systems.

- Verify microphone mute and control socket permissions, bounded shutdown, and
  separate recording and forwarding health.
- Measure callback CPU, memory, idle overhead, and capture-to-consumer latency.
  Targets are 100 ms of application buffering and under 250 ms to the consumer,
  excluding encoding and broadcast delivery.
- Exercise slow consumers, encoder restart, device unplug/replug, pause/mute,
  and card replacement. Check recording and transmitted frame ranges for gaps
  or duplicates, including recovery overlap. Confirm streamO sends silence on
  input loss, retries for 30 seconds, then stops with an error.

Fan-out, mixing, resampling, synchronized multi-device output, and remote clients
remain outside the current scope.
