# Capture qualification

Run a four-hour qualification on the Pi with the X18 and FLOW 8, the actual
storage, native MIDI and OSC traffic, and representative monitoring load. Include
both the show-like silent-channel mix and all selected tracks active. Compare
WAV and FLAC. Run a separate synthetic stress test with irregular callbacks and
competing disk I/O. Keep the revision, settings, journal diagnostics, and frame
accounting for each run.

Capture should preserve continuous performances and uncertain delivered audio
while suppressing confidently silent tracks. Let the device choose its callback
size unless the user specifies one. Require queue age to recover after bursts,
zero application drops and PortAudio overflows under the declared workload,
and a complete shutdown drain. Account for delivered frames as retained or
suppressed and report unavailable frames separately.

If the Pi falls short, measure the bottleneck before changing buffer and flush
settings or proposing stronger capture isolation. The
[October 16 investigation](session-analysis.md) and
[profiling follow-up](profile-findings.md) describe the remaining questions.
