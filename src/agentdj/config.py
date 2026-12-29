"""Configuration: one TOML file over built-in defaults.

The file is ``$XDG_CONFIG_HOME/agentdj/config.toml`` (or ``$AGENTDJ_CONFIG``). Tables merge into
DEFAULTS key by key. String values expand ``~`` and ``$VARS``.
"""

from __future__ import annotations

import copy
import os
import tomllib
from pathlib import Path
from typing import Any


def _xdg(var: str, fallback: str) -> str:
    return os.environ.get(var) or os.path.expanduser(fallback)


def runtime_dir() -> str:
    return os.environ.get("XDG_RUNTIME_DIR") or f"/tmp/agentdj-{os.getuid()}"


def default_socket() -> str:
    return os.environ.get("AGENTDJ_SOCKET") or os.path.join(runtime_dir(), "agentdj.sock")


def config_path() -> Path:
    return Path(
        os.environ.get("AGENTDJ_CONFIG") or Path(_xdg("XDG_CONFIG_HOME", "~/.config")) / "agentdj" / "config.toml"
    )


DATA_HOME = "$XDG_DATA_HOME/agentdj"

DEFAULTS: dict[str, Any] = {
    "daemon": {
        "socket": "",  # empty: $AGENTDJ_SOCKET or $XDG_RUNTIME_DIR/agentdj.sock
        "db": f"{DATA_HOME}/agentdj.db",
        "notes": f"{DATA_HOME}/notes.md",
        "tick_s": 1.0,
        "bucket_s": 10.0,
    },
    # sensor_text_h: how long sensor text in wakes (room transcript lines, overheard quotes) is kept
    "retention": {"aggregated_days": 2.0, "sensor_text_h": 6.0},
    "sensors": {"enabled": []},  # each one is opt-in
    "player": {
        "use": "mpv",
        "mpv": {
            "socket": "$XDG_RUNTIME_DIR/agentdj-mpv.sock",
            "spawn": "auto",  # systemd-run (the music survives daemon restarts) where it works, else child | none
            "unit": "agentdj-mpv",
            "volume": 70,
            "args": [],
        },
    },
    "catalog": {
        "use": "ytmusic",
        "ytmusic": {"auth": "", "cookies_from_browser": "", "language": "en", "ytdlp_command": ""},
    },
    "analyzer": {
        "use": "essentia",  # empty string: no analysis
        "essentia": {"models": f"{DATA_HOME}/models/essentia", "nice": 15, "python": ""},
    },
    "learner": {"use": "bandit", "bandit": {"kpm_valid_after": 0.0}},
    "queue": {"stale_url_h": 4.0, "played_marker_h": 16.0},
    "fallback": {
        "avoid_recent_h": 6.0,
        "hour_window": 3,
        "max_artist_per_day": 2,
        "max_hf": 0.035,
        "max_flat": 0.06,
    },
    "slate": {
        "history": "",  # optional path to Takeout plays.jsonl for unplayed history deep cuts
        "min_plays": 4,
        "n": 6,
        "max_artist_per_day": 2,
        "max_hf": 0.030,
        "max_flat": 0.055,
    },
    "wakes": {
        "early_s": 60.0,
        "early_tags": ["probe", "explore"],
        "queue_empty_s": 40.0,
        "paused_s": 90.0,
        "away_s": 180.0,
        "candidate_gap_s": {},  # per sensor wake kind, overrides the sensor's own gap_s
        "include_slate": False,  # append compact anti-collapse candidate slate to track wakes
    },
}


def _expand(v: Any) -> Any:
    if isinstance(v, str):
        if "$XDG_DATA_HOME" in v and not os.environ.get("XDG_DATA_HOME"):
            v = v.replace("$XDG_DATA_HOME", os.path.expanduser("~/.local/share"))
        if "$XDG_RUNTIME_DIR" in v and not os.environ.get("XDG_RUNTIME_DIR"):
            v = v.replace("$XDG_RUNTIME_DIR", runtime_dir())
        return os.path.expanduser(os.path.expandvars(v))
    if isinstance(v, dict):
        return {k: _expand(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_expand(x) for x in v]
    return v


def merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in over.items():
        out[k] = merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else copy.deepcopy(v)
    return out


def load(path: Path | None = None, overrides: dict | None = None) -> dict[str, Any]:
    path = path or config_path()
    user = tomllib.loads(path.read_text()) if path.exists() else {}
    cfg = _expand(merge(merge(DEFAULTS, user), overrides or {}))
    cfg["daemon"]["socket"] = cfg["daemon"]["socket"] or default_socket()
    return cfg


def section(cfg: dict, kind: str, name: str) -> dict:
    """A plugin's own table, e.g. section(cfg, "sensors", "face") -> cfg["sensors"]["face"]."""
    v = cfg.get(kind, {}).get(name, {})
    return v if isinstance(v, dict) else {}
