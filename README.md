# agentdj

An AI agent as your DJ. It picks one song ahead, tells you why, and learns from your skips, your likes
and what you're doing.

![The now-playing page: Teardrop by Massive Attack, the DJ's reason for picking it, the next songs, recent plays with their feedback, and what the sensors report](launch/pictures/readme-hero.png)

Tell it "too harsh right now" and the next song is softer. Skip twice and it changes direction. Turn on
the sensors and it can also tell that you've been typing in the same window for twenty minutes, and
leave a good run alone.

agentdj runs on your machine and plays the music. The DJ is an agent you already use: Claude Code, or
anything else that can call MCP tools or run shell commands.

**[Get started](#get-started)** · **[How it works](#how-it-works)** · **[Your data](#your-data)** ·
**[Reference](docs/reference.md)**

## Get started

Ask your agent:

```text
Install and set up https://github.com/theblazehen/agentdj for me
```

Or do it yourself. You need Linux, Python 3.12 or newer, [uv](https://docs.astral.sh/uv/) and
[mpv](https://mpv.io/). Songs come from YouTube Music, and you don't need an account.

**1. Install it and check your setup.** `doctor` says how to fix anything that's missing.

```sh
uv tool install git+https://github.com/theblazehen/agentdj
agentdj doctor
```

**2. Play something.**

```sh
agentdj daemon                             # keeps running, so leave it open
agentdj queue "teardrop massive attack"    # in a second terminal
agentdj web                                # the page above, at http://127.0.0.1:8765
```

To start the daemon in the background whenever you log in, use
[this systemd unit](docs/reference.md#run-it-in-the-background).

**3. Hand over to your agent.** In Claude Code, add the tools and the skill that teaches it to DJ:

```sh
claude mcp add --scope user agentdj -- agentdj mcp
mkdir -p ~/.claude/skills/agentdj
curl -fsSL https://raw.githubusercontent.com/theblazehen/agentdj/main/skills/agentdj/SKILL.md \
  -o ~/.claude/skills/agentdj/SKILL.md
```

Start a new session and say "be my DJ". For another agent, see [Connect an agent](#connect-an-agent).

If a song won't load, YouTube probably wants to know you're not a bot. Set
[`cookies_from_browser`](docs/reference.md#configure) to the browser you use for YouTube.

## How it works

The daemon keeps one song queued behind the one that's playing. When a new song starts, it wakes the
agent with a line about what's on now and how the last one went:

```text
WAKE track | now: Empty — Letdown. (3:33). Queue the next one.
|| now's music: relaxed 0.72 sad 0.65 acoustic 0.64 … | 142bpm E minor … | vocals 87% from 12s …
|| prev: Hell As Well — We Three [agent pick] heard 3:12/3:11 ended=natural | keys/min 1.0 …
```

The agent answers with the next pick and its reason, which you see on the page:

```sh
agentdj queue "kiara bonobo" --why "Steady and wordless while the typing keeps up"
```

It's also woken when you comment, pause, leave or come back, and when a song fails to load. If it hasn't
picked in time, agentdj replays something you've listened to before, so the music keeps going.

### Sensors

Every sensor is off until you turn it on. (Agents: ask which ones your user wants before you enable any.)
Start with the two that come with the install, in `~/.config/agentdj/config.toml`:

```toml
[sensors]
enabled = ["input", "window"]
```

| sensor | tells the DJ | needs |
|---|---|---|
| `input` | how much you type and use the mouse | the `input` group |
| `window` | which app has focus | Hyprland |
| `face` | whether you're there, your expression and posture | the `face` extra, a webcam, `ffmpeg` |
| `mic` | speech, laughter and singing in the room, and how loud it is | the `audio` extra, PipeWire |
| `playback` | the loudness and tempo of what your speakers play | the `audio` extra, PipeWire |
| `typing` | the topic of what you type | the `typing` extra, the `input` sensor |

Extras are part of the install:

```sh
uv tool install 'agentdj[face,audio,typing] @ git+https://github.com/theblazehen/agentdj'
```

You can also [add your own](docs/exec-sensors.md): any program that prints JSON lines works, such as
[this one for system load](examples/sensors/loadavg.sh).

## Your data

The sensors can read your keyboard, camera and microphone, so here is what happens to what they see.

- **Stored on your machine**, in `~/.local/share/agentdj/agentdj.db`: what played, your feedback and
  comments, and each sensor's readings, every 10 seconds. A reading is either kept, or kept for two days
  and then only as averages per song.
- **Never stored**: camera frames, audio and typed text. Once a minute, typed text is turned into an
  embedding, a few topic words, scores and counts, and the text is dropped.
- **Kept for six hours**: text a sensor adds to a wake, such as a line overheard by the contrib `room`
  sensor.
- **Sent to your agent**: every wake. If your agent runs on a hosted model, its provider gets the song
  summaries, app names, topic words and overheard lines. Window titles are included only if you set
  `include_titles`.
- **Sent elsewhere**: searches and stream requests to YouTube Music, and model downloads when a sensor
  first needs one.

## Connect an agent

Give your agent [the DJ skill](skills/agentdj/SKILL.md), as a skill or pasted into its prompt. It covers
the loop, how to pick, and what to learn from. Then connect it in one of these ways:

- **MCP**: run `agentdj mcp` as a stdio server. The agent calls the `wait` tool in a loop, and it returns
  when there's a wake.
- **Shell commands**: the agent loops on `agentdj wait` and uses the same commands you do.
- **Claude Code channels**: wakes arrive as events, so nothing has to wait in a loop. Put this in
  `.mcp.json`:

  ```json
  {"mcpServers": {"agentdj": {"command": "agentdj", "args": ["mcp", "--claude-channel"]}}}
  ```

  While channels are in research preview, start the session with
  `claude --dangerously-load-development-channels server:agentdj`.

The agent keeps what it learns about your taste in `~/.local/share/agentdj/notes.md`. Read it, and
correct it when it's wrong about you.

## Other ways to use it

- **From your phone**: `agentdj web --host 0.0.0.0` prints a link with a token in it. Open it on a phone
  in the same network, and you have a remote.
- **From a hotkey**: [examples/dj-menu](examples/dj-menu) is a rofi menu for like, dislike, skip, pause
  and comments. [How to set it up](docs/reference.md#menu-on-a-hotkey).
- **From the terminal**: `agentdj like`, `agentdj skip`, `agentdj say "too screechy"` and
  [the rest](docs/reference.md#use-the-cli).

## Status

This is v0.1, an alpha. It runs on Linux only, and the `window` sensor supports only Hyprland. Players,
song catalogs, sensors, analyzers and learners are [plugins](docs/design.md#plugin-contracts), so
support for something else can be added without changing the daemon.

## Develop

```sh
uv sync
mise run lint
mise run test
```

[docs/design.md](docs/design.md) explains how it's built, and [CONTRIBUTING.md](CONTRIBUTING.md) what a
change needs.

## License

[AGPL-3.0-or-later](LICENSE). The models agentdj uses have [their own licenses](docs/reference.md#models);
the ones for track analysis are non-commercial.
