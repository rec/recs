# Make an edit

Replace `SESSION` with a [session directory](session-directory.md).
Preview the first 30 seconds, then write the clip into a new directory.

```sh
recs edit clip SESSION --end 30s --dry-run
recs edit clip SESSION --end 30s -o opening
```

The original stays intact. Find the new audio and the reusable `edit.toml`
in `opening/`. Add `--format wav` to make WAV files.

If the preview shows too little space, use `--scratch-directory` with an
existing directory on another disk. Gaps take no temporary audio space
and play back as silence.

## Reuse a recipe

Start with the generated `edit.toml`. For a minimal example, save the
following as `speech.toml` beside a 48 kHz mono recording index named
`take.recording.toml` with an output named `audio`.

```toml
format = "recs"
version = 4
kind = "arrangement"
name = "speech"
title = "Speech"
inputs = []
timebases = [{name = "audio", rate = {numerator = 48000, denominator = 1}}]

[body]
timebase = "audio"
parts = [{name = "take", score = {path = "take.recording.toml"}}]
tracks = [{name = "voice", stream = {timebase = "audio", channels = ["mono"]}}]

[[body.clips]]
name = "opening"
track = "voice"
source = {part = "take", output = "audio"}
source_start = 0
source_end = 48000
timeline_start = 0

[[outputs]]
name = "main"
stream = {timebase = "audio", channels = ["mono"]}
binding = {track = "voice"}

[[destinations]]
output = "main"
path = "audio/speech.wav"
format = "wav"
```

```sh
recs edit speech.toml -o speech
```

This saves the first second as `speech/audio/speech.wav`. Change
`source_end` to `96000` for two seconds.
