# Reference

Back to the [README](../README.md).

## Configure

`~/.config/agentdj/config.toml` (or `$AGENTDJ_CONFIG`). Every key has a default; see
`agentdj/config.py`. A fuller setup:

```toml
[sensors]
enabled = ["input", "window", "face", "mic", "playback", "typing"]   # none by default

[sensors.window]
include_titles = true   # also tell the agent window titles, not only which app has focus

[sensors.face]
device = "/dev/video0"

[player.mpv]
volume = 70
spawn = "auto"          # mpv as its own systemd user unit if there is one, so it outlives the daemon
args = []                # extra mpv arguments, e.g. an MPRIS script

[catalog.ytmusic]
cookies_from_browser = "firefox"   # yt-dlp reads cookies to get past YouTube's bot check
ytdlp_command = "yt-dlp"           # optional: run this yt-dlp binary instead of the library
auth = ""                          # optional ytmusicapi browser.json

[analyzer.essentia]
models = "~/.local/share/agentdj/models/essentia"

[daemon]
notes = "~/.local/share/agentdj/notes.md"   # served to agents as a resource

[retention]
aggregated_days = 2
sensor_text_h = 6

[wakes]
early_tags = ["probe", "explore"]   # tags whose early read (1 min in) wakes the agent
```

## Run it in the background

This systemd user unit starts the daemon when you log in:

```ini
# ~/.config/systemd/user/agentdj.service
[Service]
ExecStart=%h/.local/bin/agentdj daemon
Restart=on-failure

[Install]
WantedBy=default.target
```

Then run `systemctl --user enable --now agentdj`. The daemon prints `WAKE kind | text` lines on stdout and
logs on stderr.

## Use the CLI

```sh
agentdj status                          # what plays, what's next, recent track summaries (--json)
agentdj queue "voodoo people prodigy"   # search; refuses a hit whose artist isn't in the query
agentdj queue "dQw4w9WgXcQ"             # an 11-character videoId: queued without search
agentdj queue "opus prydz" --pick 1 --tag probe --why "long build"
agentdj search "teardrop"               # marks songs played in the last 16 h
agentdj similar "teardrop massive attack"
agentdj analyze "teardrop massive attack"
agentdj history -n 10
agentdj like | dislike [--skip] | skip | say "too screechy"
agentdj pause | vol -5 | now            # now: skip to the agent's pick once it has loaded
agentdj mark "coffee"
agentdj block "Some Artist"             # never pick this artist as a fallback (--remove unblocks)
agentdj lanes | reward -n 15 | ntest probe-a 'probe-b*' --metric kpm
agentdj wait --timeout 3500             # block until the next wakes
```

### Menu on a hotkey

[examples/dj-menu](../examples/dj-menu) is a [rofi](https://github.com/davatorium/rofi) menu with like,
dislike, skip and pause; anything else you type goes to the agent as a comment. Copy it to
`~/.local/bin` and bind it to a key, e.g. in `hyprland.conf`:

```ini
bind = SUPER, bracketright, exec, ~/.local/bin/dj-menu
```

## MCP

Tools: `status`, `queue`, `search`, `analyze`, `similar`, `history`, `feedback`, `skip`, `pause`,
`volume`, `wait`, `block`, `slate`, `requests`. Resources: `agentdj://plays/recent`, `agentdj://notes`.

Clients that handle custom notifications also get `notifications/agentdj/wake` with `{id, t, kind, text}`.
The `wait` tool returns "nothing yet" after at most about five minutes.

## Contrib sensors

`gaze`, `room`, `phone` and `heartrate` are enabled by name like the built-in ones and configured in
`[sensors.<name>]`: `room` needs `host` and `path`, `phone` needs `model`. `gaze` and `heartrate` need the
`face` extra.

## Track analysis

The `analyze` extra adds mood, genre, tempo, key and vocal share to what the agent sees. It needs Python
3.12, `ffmpeg` and the Essentia model files.

Sensor models are downloaded on first use into `~/.local/share/agentdj/models`. The Essentia
analyzer expects the MTG model files (`discogs-effnet-bs64-1.pb`, the heads listed in
`agentdj/analyzers/essentia.py`, `msd-musicnn-1.pb`, `emomusic-msd-musicnn-2.pb`) in
`[analyzer.essentia] models`; without them, analysis is off.

## Models

agentdj downloads or uses these models. Their licenses are separate from agentdj's.

| model | used by | license |
|---|---|---|
| [MediaPipe](https://ai.google.dev/edge/mediapipe) face landmarker, pose landmarker, YAMNet | `face`, `mic` | Apache-2.0 |
| [HSEmotion](https://github.com/av-savchenko/face-emotion-recognition) `enet_b0_8_va_mtl` | `face` | Apache-2.0 |
| [MobileOne-S0 gaze](https://github.com/yakhyo/gaze-estimation) | contrib `gaze` | MIT code; trained on Gaze360, check its terms |
| [Model2Vec](https://github.com/MinishLab/model2vec) `potion-base-8M` | `typing` | MIT |
| [Essentia](https://essentia.upf.edu/models.html) MTG models | `analyze` | CC BY-NC-ND 4.0 (non-commercial) |

