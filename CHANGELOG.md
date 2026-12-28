# Changelog

All notable changes are listed here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/).

## [0.1.0] - Unreleased

First release.

- Daemon that plays one track ahead through mpv, with YouTube Music search, radio and stream
  resolving, and a fallback pick when the agent has none.
- Sensors: keyboard and mouse activity, focused window (Hyprland), webcam face, posture and
  expression, room sound classes, loudness and tempo of what the speakers play, and typing topic.
  Contrib: gaze, room transcripts over SSH, phone state, heart rate from the webcam.
- Exec sensors: any executable that prints JSON lines.
- Per-field retention (`raw`, `aggregated`, `discarded`) enforced by the store; typed text is never
  stored.
- Wake engine with track, early, queue-empty, stopped, paused, away, back, feedback, load-failed
  and sensor-raised wakes.
- Per-track summaries, a reward, a Thompson-sampling bandit over music lanes, and a permutation
  test for comparing tagged picks.
- Track analysis with Essentia: moods, genres, valence and arousal, tempo, key, brightness and
  vocal share.
- CLI and an MCP server (stdio) with a `wait` tool, wake notifications and Claude Code channel
  events.
- Example rofi menu (`examples/dj-menu`) for feedback, skip and pause from a hotkey.
- Import of history from the `dj` prototype.
