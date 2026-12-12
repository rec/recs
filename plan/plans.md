# Open work for recs

## Qualify capture on the Raspberry Pi

- Run four-hour captures with the X18 and FLOW 8, production storage, native
  MIDI and OSC traffic, and normal monitoring. Compare WAV and FLAC with the
  usual mix of silent and active tracks and with every selected track active.
- Repeat the synthetic baseline on the Pi. Stress irregular callbacks and
  competing disk writes separately. For hardware runs use the device's default
  callback size. Include transitions into and out of silence.
- Save the revision, effective settings, journal and frame totals for each run.
  Measure callback variation, oldest queued audio and peak processing latency.
  Require zero application drops and PortAudio overflows, queue recovery after
  bursts and complete draining at shutdown. Verify continuous performances
  and uncertain audio survive. Account for all delivered frames as retained
  or suppressed. Report unavailable frames separately.
- If a run fails, locate the bottleneck before changing buffering, flush
  intervals or write batching. Check that synthetic device discovery and
  signal generation do not dominate the profile.

## Investigate the October 16 recording

On `t.local`, inspect `/mnt/recordings/recs/-default-/2026/10/16/22-29-23`.

- Recover the recorder revision, effective settings and callback sizes if available.
- Explain the 202 files on X18 channels 7–8 during a reportedly continuous performance.
- Reconcile the 42 surviving files on channels 17–18 with the journal and
  recovery report. Investigate 18 missing starts and one duplicate start.
  Classify the roughly 238 seconds between files using evidence of silence
  suppression, capture loss, rotation or device changes.
- Deduplicate queue overflow reports before estimating loss. Check adjacent
  sessions and backups for the missing intervals.

## Qualify forwarding to streamO

- Test on the X18 and supported target systems. Verify microphone mute,
  control socket permissions, independent recording and forwarding health,
  and bounded shutdown.
- Measure callback CPU, memory, idle overhead and latency. Target 100 ms of
  application buffering and less than 250 ms to the consumer, excluding
  encoding and broadcast delivery.
- Exercise slow consumers, encoder restart, unplug and reconnect, pause,
  mute and card replacement. Compare recorded and transmitted frame ranges
  for gaps or duplicates, including recovery overlap.
- Confirm streamO sends silence on input loss, retries for 30 seconds and
  then stops with an error.

## Additional work beyond the prompt

None.
