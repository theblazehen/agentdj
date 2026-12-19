# agentdj

A local daemon that plays music one track ahead, senses what the listener is doing (keyboard and
mouse activity, focused window, webcam, room sound, typing topic), and wakes an agent to pick the
next song. The agent can be any MCP client or a person at the command line. Skips, likes and focus
feed a per-track reward and a bandit over music lanes.

Linux only. The player is mpv, the catalog is YouTube Music, the window sensor reads Hyprland.
Design notes: [docs/design.md](docs/design.md).

## Install

Needs Python 3.12 or newer and `mpv` on the PATH. From a checkout:

```sh
uv tool install .                          # core: player, catalog, CLI, MCP server
uv tool install '.[face,audio,typing]'     # with sensor extras
```

For development, `uv sync` (add `--extra face` etc. for the sensors you want).

| extra | for | also needs |
|---|---|---|
| (none) | daemon, `input` and `window` sensors, CLI, MCP server | read access to `/dev/input/event*` (the `input` group), Hyprland |
| `face` | `face` sensor (and contrib `gaze`, `heartrate`) | a webcam, `ffmpeg` |
| `audio` | `mic` and `playback` sensors | PipeWire (`pw-record`) |
| `typing` | `typing` sensor | the `input` sensor |
| `analyze` | track analysis with Essentia (Python 3.12) | `ffmpeg`, the Essentia model files |
| `mcp` | nothing extra; kept so `agentdj[mcp]` installs | |

Sensor models (mediapipe, YAMNet, HSEmotion, gaze) are downloaded on first use into
`~/.local/share/agentdj/models`, or the `models` directory set for that sensor. The Essentia
analyzer expects the MTG model files (`discogs-effnet-bs64-1.pb`, the heads listed in
`agentdj/analyzers/essentia.py`, `msd-musicnn-1.pb`, `emomusic-msd-musicnn-2.pb`) in
`[analyzer.essentia] models`; without them analysis is off.

## Configure

`~/.config/agentdj/config.toml` (or `$AGENTDJ_CONFIG`). Every key has a default; see
`agentdj/config.py`. A fuller setup:

```toml
[sensors]
enabled = ["input", "window", "face", "mic", "playback", "typing"]

[sensors.face]
device = "/dev/video0"

[player.mpv]
volume = 70
spawn = "systemd-run"   # mpv as its own user unit, so restarting the daemon keeps the music going
args = []                # extra mpv arguments, e.g. an MPRIS script

[catalog.ytmusic]
cookies_from_browser = "firefox"   # yt-dlp reads cookies to get past YouTube's bot check
ytdlp_command = "yt-dlp"           # optional: run this yt-dlp binary (e.g. a distro build with the JS challenge solver) instead of the library
auth = ""                          # optional ytmusicapi browser.json

[analyzer.essentia]
models = "~/.local/share/agentdj/models/essentia"

[daemon]
notes = "~/.local/share/agentdj/notes.md"   # served to agents as a resource

[retention]
aggregated_days = 2
sensor_text_h = 6   # sensor text in wakes (room transcript lines): delivered, then removed

[wakes]
early_tags = ["probe", "explore"]   # tags whose early read (1 min in) wakes the agent
```

Contrib plugins (`gaze`, `room`, `phone`, `heartrate`) are enabled the same way, by name in
`[sensors] enabled`, and configured in `[sensors.<name>]` (`room` needs `host` and `path`, `phone`
needs `model`).

Any executable can be a sensor too: give it a `[sensors.<name>]` table with a `command` and enable
`<name>`. It prints JSON lines (a hello declaring its fields and their retention, then readings and
optional wakes), either as a long-running process (`mode = "stream"`) or run every `interval_s`
(`mode = "poll"`). See [docs/exec-sensors.md](docs/exec-sensors.md) and the example
`examples/sensors/loadavg.sh`.

What is stored: every 10 s each sensor's numbers go into a SQLite database
(`~/.local/share/agentdj/agentdj.db`). Each sensor declares per field whether it is kept (`raw`),
kept for `aggregated_days` and then only as per-track aggregates (`aggregated`), or never written
(`discarded`); a field's retention can be tightened later, never loosened. No camera frames or
audio are stored. Typed text is never stored: once a minute it becomes an embedding, topic words,
concept scores and counts, and the text is dropped. Text a sensor adds to a wake (such as a line
overheard by the room recorder) is kept for `sensor_text_h` hours.

## Run the daemon

```sh
agentdj daemon          # or: mise run daemon
```

It prints `WAKE kind | text` lines on stdout and logs on stderr. To keep it running, a user unit:

```ini
# ~/.config/systemd/user/agentdj.service
[Service]
ExecStart=%h/.local/bin/agentdj daemon
Restart=on-failure

[Install]
WantedBy=default.target
```

History from the `~/Projects/dj` prototype, its blocked artists included, can be imported once
(its files are only read):

```sh
agentdj import ~/Projects/dj/data
```

The prototype counted keys/min wrongly until 2026-12-15 14:04 (local time). For its rewards on
imported plays, leave those values out of the learner's keys/min:

```toml
[learner.bandit]
kpm_valid_after = 1797336240  # date -d '2026-12-15 14:04' +%s, in the prototype's time zone
```

## Use the CLI

```sh
agentdj status                          # what plays, what's next, recent track summaries
agentdj queue "voodoo people prodigy"   # search; refuses a hit whose artist isn't in the query
agentdj queue "dQw4w9WgXcQ"             # an 11-character videoId: queued without search
agentdj queue "opus prydz" --pick 1 --tag probe --why "long build"
agentdj search "teardrop"               # marks songs played in the last 16 h
agentdj similar "teardrop massive attack"
agentdj analyze "teardrop massive attack"
agentdj history -n 10
agentdj like | dislike [--skip] | skip | say "too screechy"
agentdj pause | vol -5 | now            # now: the agent skips to its pick, once that has loaded
agentdj mark "coffee"
agentdj block "The Glitch Mob"          # never auto-pick this artist as a fallback (--remove
                                        # unblocks; no artist lists the blocked ones)
agentdj lanes | reward -n 15 | ntest probe-a 'probe-b*' --metric kpm
agentdj wait --timeout 3500             # block until the next wakes; the cursor persists and
                                        # moves only once the wakes are printed
```

## Hook up an agent

The MCP server runs on stdio and talks to the daemon over its socket:

```sh
agentdj mcp                    # or: mise run mcp
agentdj mcp --claude-channel   # also push wakes as Claude Code channel events
```

Tools: `status`, `queue`, `search`, `analyze`, `similar`, `history`, `feedback`, `skip`, `pause`,
`volume`, `wait`, `block`. Resources: `agentdj://plays/recent`, `agentdj://notes`.

Wakes reach the agent in one of three ways:

- **Any MCP client**: call the `wait` tool in a loop. It returns the new wakes, or "nothing yet"
  after at most about five minutes, so tool deadlines never hit. Clients that handle custom
  notifications also get `notifications/agentdj/wake` with `{id, t, kind, text}`.
- **Claude Code**: register the server with the channel flag, e.g. in `.mcp.json`:

  ```json
  {"mcpServers": {"agentdj": {"command": "agentdj", "args": ["mcp", "--claude-channel"]}}}
  ```

  and start a session with `claude --dangerously-load-development-channels server:agentdj` while
  channels are in research preview. Wakes arrive as `<channel source="agentdj" kind="...">` events.
- **omp**: mount it for a session with `o2ctl mcp mount agentdj -- agentdj mcp`, then loop on the
  `wait` tool. A shell-driven agent can loop on `agentdj wait` instead.

## Develop

```sh
uv sync
mise run lint
mise run test
```

The tests use fake sensors, a fake player, a fake catalog and a fake mpv IPC server; one test
starts a private `mpv --ao=null` on a generated tone when mpv is installed. No network, no devices.
