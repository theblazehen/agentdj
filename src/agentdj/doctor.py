"""`agentdj doctor`: whether each piece the configuration asks for works on this machine."""

from __future__ import annotations

import os
import shutil
from collections.abc import Iterator, Mapping
from importlib.util import find_spec
from pathlib import Path
from typing import Any

from agentdj.api import ApiError, Client

SONG = "teardrop massive attack"
EXTRAS = {"face": ("face", "mediapipe"), "mic": ("audio", "mediapipe"), "playback": ("audio", "numpy")}
EXTRAS |= {"typing": ("typing", "model2vec")}

Check = tuple[bool, str]


def player(cfg: Mapping[str, Any]) -> Iterator[Check]:
    if cfg["player"]["use"] == "mpv":
        path = shutil.which("mpv")
        yield bool(path), f"mpv: {path}" if path else "mpv is not on the PATH; install it with your package manager"


def catalog(cfg: Mapping[str, Any]) -> Iterator[Check]:
    if cfg["catalog"]["use"] != "ytmusic":
        return
    from agentdj.catalogs.ytmusic import YTMusicCatalog

    cat = YTMusicCatalog(cfg["catalog"]["ytmusic"])
    try:
        hits = cat.search(SONG, 1)
    except Exception as e:
        yield False, f"YouTube Music search failed: {type(e).__name__}: {e}"
        return
    if not hits:
        yield False, f"YouTube Music search found nothing for {SONG!r}"
        return
    yield True, "YouTube Music search works"
    try:
        cat.resolve(hits[0].video_id)
        yield True, "yt-dlp gets an audio stream"
    except Exception as e:
        yield False, str(e)


def sensors(cfg: Mapping[str, Any]) -> Iterator[Check]:
    enabled = cfg["sensors"]["enabled"]
    if not enabled:
        yield True, "no sensors enabled: the agent hears about plays, skips, likes and comments"
    for name in enabled:
        extra, module = EXTRAS.get(name, ("", ""))
        if module and find_spec(module) is None:
            yield False, f"{name}: needs the {extra!r} extra, e.g. uv tool install 'agentdj[{extra}] @ …'"
        elif name == "input" and not any(os.access(p, os.R_OK) for p in Path("/dev/input").glob("event*")):
            yield False, "input: cannot read /dev/input/event*, which needs the `input` group"
        elif name == "window" and not list(
            Path(os.environ.get("XDG_RUNTIME_DIR", "/tmp")).glob("hypr/*/.socket2.sock")
        ):
            yield False, "window: only Hyprland is supported, and it is not running"
        elif name == "mic" and not shutil.which("pw-record"):
            yield False, "mic: needs pw-record, from PipeWire"
        elif name == "face" and not shutil.which("ffmpeg"):
            yield False, "face: needs ffmpeg"
        else:
            yield True, f"{name}: ready"


def daemon(sock: str) -> Iterator[Check]:
    c = Client(sock)
    try:
        res = c.call("status", n=0)
        yield res["player_ok"], "the daemon is running" + ("" if res["player_ok"] else ", but its player is not")
    except ApiError as e:
        yield False, str(e)
    finally:
        c.close()


def main(cfg: Mapping[str, Any], sock: str) -> int:
    failed = False
    for checks in (player(cfg), catalog(cfg), sensors(cfg), daemon(sock)):
        for ok, text in checks:
            failed |= not ok
            print(f"{'ok  ' if ok else 'FAIL'}  {text}", flush=True)
    return int(failed)
