# recs glossary

| Term | Meaning |
| --- | --- |
| Source | An input device or audio file that supplies timed audio. |
| Source key | The identifier used in settings and control requests. Hardware uses the host's persistent identifier when available, otherwise its name. File sources use their path. |
| Present / online / failed | Present means discovery found a compatible device. Online means its source is running. Failed means recs recorded a source failure. |
| Channel | One audio lane. Device channel numbers start at 1. |
| Track | A selected mono channel or adjacent stereo pair on one source. A track name is the label shown in status and used for files. A track layout defines all selected tracks on that source. |
| Frame | One sample position across the channels of a source or file. Source frame positions count from the capture clock's origin. |
| Session | One recording instance of a project. A session can span linked directories when recording moves to a replacement volume. |
| Session journal | The append-only `session-record.jsonl` inside a [session directory](session-directory.md). |
| Recording score | The media and timeline index represented by [`recording.toml`](recording-format.md). |
| Control client | A process that makes requests through the public [local RPC API](recs_protocol.md). |
