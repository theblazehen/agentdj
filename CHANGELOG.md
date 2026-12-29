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
- `agentdj web`: a now-playing page with the agent's reason for each pick, feedback, requests and what
  the sensors report. It also works as a phone remote, with a token.
- `agentdj doctor` checks the setup, and a skill teaches agents to DJ.
- CLI and an MCP server (stdio) with a `wait` tool, wake notifications and Claude Code channel
  events.
- Example rofi menu (`examples/dj-menu`) for feedback, skip and pause from a hotkey.
- Learner `at_desk` detection now counts keyboard/mouse activity alongside webcam face coverage, so
  high-focus typing plays are no longer dropped as away when the camera misses the listener's face.
- Essentia analyzer now saves the mean-pooled, unit-normalised 1280-d Discogs-EffNet audio
  embedding (`effnet_b64`) alongside scalar features at no extra inference cost.
- Smarter fallback selection: enforces daily per-artist caps, prefers texture-clean tracks
  (`max_hf` / `max_flat`), and down-weights tracks played repeatedly over the last 7 days.
- Anti-collapse candidate slate (`agentdj slate`, MCP `slate`, optional `[wakes] include_slate`)
  combining liked-track audio neighbours, normalized history deep cuts, under-sampled lane probes
  and RNG pacing.
- Explicit multi-song request queue (`agentdj queue --after` and `agentdj requests [--clear]`, also
  over MCP) that drains into the next-track slot in order.
- Bayesian linear contextual bandit (`agentdj.learners.contextual.ContextualBandit`, LinTS over
  continuous texture, mood, familiarity and 7-day fatigue features) and PPMI session co-listening
  graph (`agentdj.sessions.SessionGraph`) powering candidate slate scoring and session neighbours.
- Import of history from the `dj` prototype.
