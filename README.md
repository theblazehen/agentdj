# agentdj

An AI agent as your DJ. It picks one song ahead, tells you why, and learns from your skips, your likes
and how you're doing.

![The now-playing page: Teardrop by Massive Attack, the agent's reason for picking it, the next songs, recent plays with their feedback, and what the sensors report](launch/pictures/readme-hero.png)

agentdj is a daemon on your own machine. It plays the music, and it can watch keyboard and mouse
activity, the focused window, your face and posture on the webcam, and the sound in the room. When a
pick is due, it wakes your agent with a summary of how the last song went. The agent queues the next
one over MCP or the command line.

Bring any agent that can call MCP tools or run shell commands. **[Install](#install)** ·
**[Connect an agent](#connect-an-agent)** · **[What happens to your data](#privacy)**

Status: v0.1, alpha. Linux only. It plays through mpv, finds songs on YouTube Music, and reads the
focused window on Hyprland.

## What the agent sees

Each wake is one line. A `track` wake, trimmed:

```text
WAKE track | now: Empty — Letdown. (3:33). Queue the next one.
|| now's music: relaxed 0.72 sad 0.65 acoustic 0.64 … | valence 4.4 arousal 5.1 (1-9) | 142bpm E minor …
   | vocals 87% from 12s | Alternative Rock 0.1, Pop Rock 0.09 | themes love, sad, ballad | lyrics 95/min
|| prev: Hell As Well — We Three [agent pick] heard 3:12/3:11 ended=natural
   | keys/min 1.0 clicks/min 3.0 idle 0.47 | firefox 100%
   | face 67% smile 0.017 frown 0.038 … | body 0.91 neck 0.37 (vs today: neck height p87, closeness p17)
   | room speech 0.06 laugh 0.0 sing 0.0 mic -38.6dB | looking at {'HDMI-A-1': 0.76, 'DP-6': 0.18} …
```

Other wakes cover a track starting, the first minute of a probe, the queue running dry, a pause,
you leaving or coming back, explicit feedback ("too screechy"), a failed load, and anything a
sensor raises, such as music talk overheard in the room.

## Privacy

Every sensor is off until you turn it on. They can read your keyboard, camera and microphone, so here
is exactly what happens to that data.

- **Stored** in a SQLite file (`~/.local/share/agentdj/agentdj.db`): every 10 s, the numbers each
  sensor reports. Each sensor declares per field whether it is kept, kept for two days and then only
  as per-track averages, or never written. A field's retention can be tightened later, never
  loosened.
- **Never stored**: camera frames, audio, and typed text. Once a minute, typed text becomes an
  embedding, a few topic words, concept scores and counts, and the text is dropped. The database has
  no column that can hold it, and it never appears in logs or wakes.
- **Kept for six hours**: text a sensor adds to a wake, such as a line overheard by the room
  recorder.
- **Sent off the machine**: searches and stream requests to YouTube Music, model downloads on first
  use, and every wake to your agent. If your agent runs on a hosted model, the wake text (track
  summaries, app names, overheard lines) goes to that provider. Window titles are left out unless you
  set `include_titles`.

## Install

Needs Python 3.12 or newer and `mpv` on the PATH.

```sh
uv tool install git+https://github.com/theblazehen/agentdj
agentdj doctor     # checks mpv, YouTube Music and your sensors, and says how to fix what's missing
```

That runs the player, the now-playing page, the CLI and the MCP server. Sensors that need more come as
extras, e.g. `uv tool install 'agentdj[face,audio,typing] @ git+https://github.com/theblazehen/agentdj'`:

| extra | for | also needs |
|---|---|---|
| (none) | daemon, `input` and `window` sensors, CLI, MCP server | read access to `/dev/input/event*` (the `input` group), Hyprland |
| `face` | `face` sensor (and contrib `gaze`, `heartrate`) | a webcam, `ffmpeg` |
| `audio` | `mic` and `playback` sensors | PipeWire (`pw-record`) |
| `typing` | `typing` sensor | the `input` sensor |
| `analyze` | track analysis with Essentia (Python 3.12 only) | `ffmpeg`, the Essentia model files |

Sensor models are downloaded on first use into `~/.local/share/agentdj/models`. The Essentia
analyzer expects the MTG model files (`discogs-effnet-bs64-1.pb`, the heads listed in
`agentdj/analyzers/essentia.py`, `msd-musicnn-1.pb`, `emomusic-msd-musicnn-2.pb`) in
`[analyzer.essentia] models`; without them, analysis is off.

## Quick start

```sh
agentdj daemon &                           # starts mpv
agentdj queue "teardrop massive attack"    # the first pick
agentdj web                                # the now-playing page, at http://127.0.0.1:8765
```

Then [connect an agent](#connect-an-agent) and ask it to be your DJ.

If a song won't load, YouTube probably wants to know you're not a bot. Set `cookies_from_browser`
[below](#configure).

### On your phone

`agentdj web --host 0.0.0.0` prints a link with a token in it. Open that link on a phone or tablet in
the same network, and it becomes a remote.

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

To keep the daemon running, a user unit:

```ini
# ~/.config/systemd/user/agentdj.service
[Service]
ExecStart=%h/.local/bin/agentdj daemon
Restart=on-failure

[Install]
WantedBy=default.target
```

The daemon prints `WAKE kind | text` lines on stdout and logs on stderr.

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

[examples/dj-menu](examples/dj-menu) is a [rofi](https://github.com/davatorium/rofi) menu with like,
dislike, skip and pause; anything else you type goes to the agent as a comment. Copy it to
`~/.local/bin` and bind it to a key, e.g. in `hyprland.conf`:

```ini
bind = SUPER, bracketright, exec, ~/.local/bin/dj-menu
```

## Connect an agent

Give your agent [the DJ skill](skills/agentdj/SKILL.md). It explains the loop, how to pick, and what to
learn from. For agents that read skills from a folder, copy `skills/agentdj` there. For others, paste it
into the prompt.

The MCP server runs on stdio and talks to the daemon over its socket:

```sh
agentdj mcp                    # any MCP client
agentdj mcp --claude-channel   # also push wakes as Claude Code channel events
```

Tools: `status`, `queue`, `search`, `analyze`, `similar`, `history`, `feedback`, `skip`, `pause`,
`volume`, `wait`, `block`, `slate`, `requests`. Resources: `agentdj://plays/recent`, `agentdj://notes`.

Wakes reach the agent in one of three ways:

- **Any MCP client**: call the `wait` tool in a loop. It returns the new wakes, or "nothing yet"
  after at most about five minutes, so client tool deadlines never hit. Clients that handle custom
  notifications also get `notifications/agentdj/wake` with `{id, t, kind, text}`.
- **Claude Code**: register the server with the channel flag, e.g. in `.mcp.json`:

  ```json
  {"mcpServers": {"agentdj": {"command": "agentdj", "args": ["mcp", "--claude-channel"]}}}
  ```

  and start a session with `claude --dangerously-load-development-channels server:agentdj` while
  channels are in research preview. Wakes arrive as `<channel source="agentdj" kind="...">` events.
- **Agents that run shell commands**: loop on `agentdj wait`.

The notes file (`[daemon] notes`) is where the agent keeps what it has learned about your taste;
it is served as the `agentdj://notes` resource.

## Add a sensor

Any executable can be a sensor. Give it a `[sensors.<name>]` table with a `command` and add
`<name>` to `[sensors] enabled`. It prints JSON lines: a hello declaring its fields and their
retention, then readings and optional wakes, either as a long-running process (`mode = "stream"`)
or run every `interval_s` (`mode = "poll"`). See [docs/exec-sensors.md](docs/exec-sensors.md) and
[examples/sensors/loadavg.sh](examples/sensors/loadavg.sh).

Python plugins (sensors, players, catalogs, analyzers, learners) register through entry points;
the contracts are in [docs/design.md](docs/design.md#plugin-contracts). The contrib sensors
(`gaze`, `room`, `phone`, `heartrate`) are enabled by name like the built-in ones and configured in
`[sensors.<name>]`: `room` needs `host` and `path`, `phone` needs `model`.

## Models

agentdj downloads or uses these models. Their licenses are separate from agentdj's.

| model | used by | license |
|---|---|---|
| [MediaPipe](https://ai.google.dev/edge/mediapipe) face landmarker, pose landmarker, YAMNet | `face`, `mic` | Apache-2.0 |
| [HSEmotion](https://github.com/av-savchenko/face-emotion-recognition) `enet_b0_8_va_mtl` | `face` | Apache-2.0 |
| [MobileOne-S0 gaze](https://github.com/yakhyo/gaze-estimation) | contrib `gaze` | MIT code; trained on Gaze360, check its terms |
| [Model2Vec](https://github.com/MinishLab/model2vec) `potion-base-8M` | `typing` | MIT |
| [Essentia](https://essentia.upf.edu/models.html) MTG models | `analyze` | CC BY-NC-ND 4.0 (non-commercial) |

## Develop

```sh
uv sync
mise run lint
mise run test
```

The tests use fake sensors, a fake player, a fake catalog and a fake mpv IPC server, with no
network or devices; one test starts a muted `mpv` when it is installed. The design and its
invariants are in [docs/design.md](docs/design.md). See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

[AGPL-3.0-or-later](LICENSE).
