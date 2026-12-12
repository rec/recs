# Record your first session

Use Python 3.13 or newer with PortAudio and libsndfile available.
Connect your interface and list the inputs.

```sh
uv tool install recs
recs --info
```

Replace `xr18` with the name of your input. Play a signal and press Ctrl+C
when you finish.

```sh
recs --include xr18 --output-directory takes
recs sessions takes
```

Open the listed session's `audio/` folder to hear the result.
If you omit `--output-directory`, foreground recordings go under the current directory.

## Choose what to capture

Running `recs` alone selects available inputs. Check the startup warnings.
Automatic microphone detection can miss a room mic. Use `recs mute` to choose
one explicitly. MIDI inputs are recorded by default.

To keep quiet passages in the audio files, add `--record-everything`.
To keep just a little extra sound before each entrance, set a preroll instead.

```sh
recs --include xr18 --quiet-before-start 250ms
```

Use `s`, `min` or `h` for longer times. With silence detection enabled,
`--longest-file-time 1h` limits each file to an hour.
Use `--minimum-free-space 1GiB` to set a disk reserve.

## Capture OSC

Save this as `nodes.toml`, replacing the address with your X18's address.

```toml
[[nodes]]
name = "x18"
host = "10.43.0.18"
port = 10024

[[nodes.subscriptions]]
path = "/xremote"
resubscribe_period = "10s"
```

```sh
recs --osc-nodes nodes.toml
```

Use [live controls](control.md) to add markers or check disk space.
