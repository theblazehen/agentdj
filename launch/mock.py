#!/usr/bin/env python3
"""Stdlib development server for the agentdj local web screen.

Matches the real src/agentdj/web/__init__.py HTTP contract and CSP header:
  Content-Security-Policy: default-src 'self'; img-src 'self' data:; frame-ancestors 'none'
  GET  /api/status
  POST /api/<method>  (feedback, skip, pause, queue, requests, volume)
  HTTP 503 when daemon unreachable; HTTP 400 on refused/invalid actions.

Supports `?state=` query param (or `--state` CLI flag) for inspecting states:
  playing (default), breathe, paused, idle, unreachable, no_pick, camera_off, long_titles
"""

from __future__ import annotations

import argparse
import copy
import json
import mimetypes
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent
WEB_DIR = ROOT.parent / "src" / "agentdj" / "web"
FIXTURE_PATH = ROOT / "fixture.json"
CSP = "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'"

CATALOG = [
    {"videoId": "fJ9rUzIMcZQ", "title": "Bohemian Rhapsody", "artist": "Queen", "length": 354.0},
    {"videoId": "L-kyRh7N-kE", "title": "Kiara", "artist": "Bonobo", "length": 230.0},
    {"videoId": "8fGLiIvKKys", "title": "Dayvan Cowboy", "artist": "Boards of Canada", "length": 300.0},
    {"videoId": "rVeMiVU77wo", "title": "Breezeblocks", "artist": "alt-J", "length": 227.0},
    {"videoId": "Q0oIoR9mLwc", "title": "Dark Necessities", "artist": "Red Hot Chili Peppers", "length": 302.0},
    {"videoId": "pXRviuL6vMY", "title": "Stressed Out", "artist": "Twenty One Pilots", "length": 202.0},
    {"videoId": "y6Sxv-sUYtM", "title": "Happy", "artist": "Pharrell Williams", "length": 233.0},
    {"videoId": "n_GFN3a0yj0", "title": "Intro", "artist": "The xx", "length": 127.0},
]


def load_base() -> dict[str, Any]:
    return json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))


def make_scenario(name: str) -> dict[str, Any]:
    d = load_base()
    now = time.time()
    d["t"] = now
    if d.get("last_bucket"):
        d["last_bucket"]["t"] = now - 4.0

    if name == "breathe":
        d["player"] = {
            "status": "playing",
            "key": "Breathe — The Prodigy",
            "pos": 48.0,
            "length": 335.0,
        }
        d["play"] = {
            "id": 43,
            "key": "Breathe — The Prodigy",
            "title": "Breathe",
            "artist": "The Prodigy",
            "video_id": "rmHDhAohJlQ",
            "length": 335.0,
            "start": now - 48.0,
            "heard": 48.0,
            "last_pos": 48.0,
            "queued": True,
            "tag": "probe",
            "why": "Testing whether high-arousal breakbeat lifts typing pace after an idle dip.",
            "buckets": 4,
            "feedback": [],
            "features": {
                "bpm": 130,
                "key": "F minor",
                "valence": 4.8,
                "arousal": 7.6,
                "danceability": 0.78,
                "acoustic": 0.04,
                "vocal_frac": 0.62,
                "hf": 0.054,
                "flat": 0.068,
            },
        }
        d["last_bucket"]["tempo"] = 130
        d["last_bucket"]["dbfs"] = -11.4
        return d

    if name == "paused":
        d["player"]["status"] = "paused"
        d["play"]["heard"] = 112.0  # intentionally differs >5s from pos=148s
        d["last_bucket"]["playing"] = False
        return d

    if name == "idle":
        d["player"] = {"status": "stopped", "key": None, "pos": 0.0, "length": 0.0}
        d["play"] = None
        d["upcoming"] = []
        d["pick"] = None
        d["requests"] = []
        d["last_bucket"]["playing"] = False
        d["last_bucket"]["dbfs"] = None
        d["last_bucket"]["tempo"] = None
        return d

    if name == "no_pick":
        d["pick"] = None
        d["upcoming"] = ["Intro — The xx"]
        d["requests"] = []
        d["play"]["queued"] = False
        d["play"]["tag"] = ""
        d["play"]["why"] = ""
        d["play"]["features"] = None
        return d

    if name == "camera_off":
        d["camera_ok"] = False
        d["present"] = False
        for k in (
            "face",
            "smile",
            "frown",
            "browup",
            "jaw",
            "yaw",
            "pitch",
            "near",
            "light",
            "valence",
            "arousal",
            "body",
            "neck",
            "hand_face",
        ):
            d["last_bucket"].pop(k, None)
        return d

    if name == "long_titles":
        long_title = "Music for 18 Musicians: Section IIIB (Live at the Barbican Centre, London, 2008 Remastered Extended Edition)"
        long_artist = "Steve Reich, Ensemble Modern, Synergy Vocals & Bradley Lubman"
        d["player"]["key"] = f"{long_title} — {long_artist}"
        d["play"]["key"] = d["player"]["key"]
        d["play"]["title"] = long_title
        d["play"]["artist"] = long_artist
        d["play"]["tag"] = "explore"
        d["play"]["why"] = (
            "Sustained 18-minute typing stretch in nvim with zero window switches; "
            "trying long-form acoustic minimalism with gradual pulse shifts to avoid abrupt track changes."
        )
        d["play"]["feedback"] = ["like", "said: keep long instrumentals coming"]
        d["play"]["features"] = {
            "bpm": 112,
            "key": "D major",
            "valence": 5.4,
            "arousal": 4.9,
            "acoustic": 0.89,
            "vocal_frac": 0.14,
            "hf": 0.021,
            "flat": 0.028,
        }
        d["pick"]["title"] = "A Quick One Before the Eternal Worm Devours Connecticut (Original 2008 Master)"
        d["pick"]["artist"] = "Have a Nice Life & Dan Barrett"
        d["pick"]["why"] = (
            "Follows the acoustic texture with slow harmonic decay if focus stays unbroken past 15 minutes."
        )
        d["upcoming"] = [f"{d['pick']['title']} — {d['pick']['artist']}"]
        d["requests"][0]["title"] = "The Disintegration Loops, Vol. 1: dlp 1.1 (Remastered Archival Tape Transfer)"
        d["requests"][0]["artist"] = "William Basinski"
        d["recent"][0] = {
            "id": 41,
            "start": 1767018845.0,
            "title": "Variations for Vibes, Pianos & Strings: Part IV (Quiet Movement)",
            "artist": "Steve Reich & London Sinfonietta",
            "tag": "explore",
            "why": "Testing acoustic minimalism during a long editing session.",
            "heard": 402.0,
            "length": 402.0,
            "ended": "natural",
            "feedback": ["like"],
            "kpm": 82.1,
            "line": "Variations for Vibes, Pianos & Strings: Part IV (Quiet Movement) — Steve Reich & London Sinfonietta [agent pick tag=explore] heard 6:42/6:42 ended=natural feedback=like | keys/min 82.1 | nvim 98%",
        }
        return d

    return d


class MockDaemon:
    def __init__(self, default_state: str = "playing", freeze: bool = False) -> None:
        self.default_state = default_state
        self.freeze = freeze
        self.state = make_scenario(default_state)
        self.last_tick = time.time()
        self.play_seq = 44

    def _advance(self) -> None:
        now = time.time()
        dt = max(0.0, now - self.last_tick)
        self.last_tick = now
        if self.freeze:
            return
        self.state["t"] = now
        p = self.state.get("player")
        if p and p.get("status") == "playing" and p.get("length"):
            p["pos"] = min(float(p["length"]), float(p["pos"]) + dt)
            if self.state.get("play"):
                self.state["play"]["last_pos"] = p["pos"]
                self.state["play"]["heard"] = min(float(p["length"]), float(self.state["play"]["heard"]) + dt)
            if p["pos"] >= p["length"]:
                self._next_track("natural")
        if self.state.get("last_bucket"):
            self.state["last_bucket"]["t"] = now - 3.0

    def status(self, override: str | None = None) -> tuple[int, dict[str, Any]]:
        if override == "unreachable" or (override is None and self.default_state == "unreachable"):
            return HTTPStatus.SERVICE_UNAVAILABLE, {
                "error": "agentdj daemon not reachable at /run/user/1000/agentdj.sock"
            }
        if override and override != self.default_state:
            return HTTPStatus.OK, make_scenario(override)
        self._advance()
        return HTTPStatus.OK, copy.deepcopy(self.state)

    def _next_track(self, ended: str, fb: str = "") -> str | None:
        cur = self.state.get("play")
        prev_key = cur["key"] if cur else None
        if cur:
            fbs = list(cur.get("feedback") or [])
            if fb and fb not in fbs:
                fbs.append(fb)
            fb_part = f" feedback={','.join(fbs)}" if fbs else ""
            q = "agent pick" if cur.get("queued") else "NOT an agent pick"
            tag = f" tag={cur['tag']}" if cur.get("tag") else ""
            heard_m, heard_s = divmod(int(cur.get("heard") or 0), 60)
            len_m, len_s = divmod(int(cur.get("length") or 0), 60)
            line = (
                f"{cur['title']} — {cur['artist']} [{q}{tag}] heard {heard_m}:{heard_s:02d}/{len_m}:{len_s:02d} "
                f"ended={ended}{fb_part} | keys/min 61.0 | nvim 88% firefox 12% | tempo 96 -18.8dBFS"
            )
            self.state["recent"].insert(
                0,
                {
                    "id": cur["id"],
                    "start": cur["start"],
                    "title": cur["title"],
                    "artist": cur["artist"],
                    "tag": cur.get("tag") or "",
                    "why": cur.get("why") or "",
                    "heard": float(cur.get("heard") or 0.0),
                    "length": float(cur.get("length") or 0.0),
                    "ended": ended,
                    "feedback": fbs,
                    "kpm": 61.0,
                    "line": line,
                },
            )
            self.state["recent"] = self.state["recent"][:8]
            self.state["last_key"] = cur["key"]

        nxt = self.state.get("pick")
        if nxt:
            self.state["pick"] = self.state["requests"].pop(0) if self.state.get("requests") else None
            key = f"{nxt['title']} — {nxt['artist']}"
            self.play_seq += 1
            self.state["player"] = {"status": "playing", "key": key, "pos": 0.0, "length": nxt.get("length") or 240.0}
            self.state["play"] = {
                "id": self.play_seq,
                "key": key,
                "title": nxt["title"],
                "artist": nxt["artist"],
                "video_id": nxt["videoId"],
                "length": nxt.get("length") or 240.0,
                "start": time.time(),
                "heard": 0.0,
                "last_pos": 0.0,
                "queued": True,
                "tag": nxt.get("tag") or "",
                "why": nxt.get("why") or "",
                "buckets": 0,
                "feedback": [],
                "features": {"bpm": 96, "key": "C minor", "valence": 4.6, "arousal": 5.2, "vocal_frac": 0.08},
            }
            self.state["upcoming"] = (
                [f"{self.state['pick']['title']} — {self.state['pick']['artist']}"] if self.state["pick"] else []
            )
        else:
            self.state["player"] = {"status": "stopped", "key": None, "pos": 0.0, "length": 0.0}
            self.state["play"] = None
            self.state["upcoming"] = []
        return prev_key

    def call(self, method: str, params: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        self._advance()
        if method == "pause":
            p = self.state.get("player")
            if not p or p["status"] == "stopped":
                return HTTPStatus.BAD_REQUEST, {"error": "nothing playing"}
            p["status"] = "playing" if p["status"] == "paused" else "paused"
            if self.state.get("last_bucket"):
                self.state["last_bucket"]["playing"] = p["status"] == "playing"
            return HTTPStatus.OK, {"ok": True, "status": p["status"]}

        if method == "skip":
            cur = self.state.get("play")
            if not cur:
                return HTTPStatus.BAD_REQUEST, {"error": "nothing playing"}
            prev = self._next_track("user_skip")
            return HTTPStatus.OK, {"ok": True, "track": prev, "skipped": True}

        if method == "feedback":
            kind = params.get("kind")
            if kind not in ("like", "dislike", "say"):
                return HTTPStatus.BAD_REQUEST, {"error": "kind must be like, dislike or say"}
            if kind == "say":
                text = (params.get("text") or "").strip()
                if not text:
                    return HTTPStatus.BAD_REQUEST, {"error": "say needs text"}
                if self.state.get("play"):
                    self.state["play"].setdefault("feedback", []).append(f"said: {text}")
                return HTTPStatus.OK, {"ok": True, "kind": "say", "text": text}
            if not self.state.get("play"):
                return HTTPStatus.BAD_REQUEST, {"error": "nothing playing"}
            self.state["play"].setdefault("feedback", []).append(kind)
            if kind == "dislike" and params.get("skip"):
                prev = self._next_track("dislike_skip", "dislike")
                return HTTPStatus.OK, {"ok": True, "kind": "dislike", "skipped": True, "track": prev}
            return HTTPStatus.OK, {"ok": True, "kind": kind, "track": self.state["play"]["key"]}

        if method == "volume":
            delta = int(params.get("delta", 0))
            cur_vol = int(self.state.get("volume") or 70)
            self.state["volume"] = max(0, min(100, cur_vol + delta))
            return HTTPStatus.OK, {"ok": True, "volume": self.state["volume"]}

        if method == "requests":
            if params.get("clear"):
                n = len(self.state.get("requests") or [])
                self.state["requests"] = []
                return HTTPStatus.OK, {"requests": [], "cleared": n}
            return HTTPStatus.OK, {"requests": self.state.get("requests") or [], "cleared": 0}

        if method == "queue":
            query = (params.get("query") or "").strip()
            if not query:
                return HTTPStatus.BAD_REQUEST, {"error": "query is required"}
            after = bool(params.get("after", False))
            qlow = query.lower()
            hit = next((c for c in CATALOG if c["videoId"] == query), None)
            if hit is None:
                hit = next(
                    (
                        c
                        for c in CATALOG
                        if qlow in f"{c['title']} {c['artist']}".lower()
                        or any(w in c["artist"].lower() for w in qlow.split() if len(w) > 2)
                    ),
                    None,
                )
            if hit is None:
                if " " not in query:
                    hits = [{**c, "i": i, "played_at": None, "chosen": i == 0} for i, c in enumerate(CATALOG[:3])]
                    return HTTPStatus.OK, {
                        "queued": None,
                        "hits": hits,
                        "refused": f"not queued: pick 0's artist isn't in {query!r}; include the artist or choose a hit below",
                    }
                parts = [s.strip() for s in query.split(" - ", 1)]
                title = parts[0]
                artist = parts[1] if len(parts) > 1 else "Requested Artist"
                hit = {
                    "videoId": f"req{int(time.time()) % 100000000:08d}",
                    "title": title,
                    "artist": artist,
                    "length": 245.0,
                }

            pick_obj = {
                "videoId": hit["videoId"],
                "title": hit["title"],
                "artist": hit["artist"],
                "length": hit["length"],
                "tag": params.get("tag") or "",
                "why": params.get("why") or "Listener request",
                "queued_at": int(time.time()),
                "rev": int(time.time()) % 1000,
            }
            if after and self.state.get("pick") is not None:
                self.state["requests"].append(pick_obj)
                queued_after = True
            else:
                self.state["pick"] = pick_obj
                self.state["upcoming"] = [f"{pick_obj['title']} — {pick_obj['artist']}"]
                queued_after = False
            hits = [{**hit, "i": 0, "played_at": None, "chosen": True}]
            return HTTPStatus.OK, {
                "queued": pick_obj,
                "hits": hits,
                "after": queued_after,
                "requests": self.state["requests"],
            }

        return HTTPStatus.NOT_FOUND, {"error": f"unknown method {method!r}"}


def make_handler(daemon: MockDaemon) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            pass

        def _json(self, status: int, body: dict[str, Any]) -> None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Security-Policy", CSP)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path == "/api/status":
                qs = parse_qs(parsed.query)
                override = qs.get("state", [None])[0]
                code, body = daemon.status(override)
                self._json(code, body)
                return

            rel = "index.html" if parsed.path in ("/", "") else parsed.path.lstrip("/")
            target = (WEB_DIR / rel).resolve()
            if not str(target).startswith(str(WEB_DIR.resolve())) or not target.is_file():
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            ctype, _ = mimetypes.guess_type(str(target))
            if target.suffix == ".woff2":
                ctype = "font/woff2"
            data = target.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", ctype or "application/octet-stream")
            self.send_header("Content-Security-Policy", CSP)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            if not parsed.path.startswith("/api/"):
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            method = parsed.path.removeprefix("/api/")
            n = int(self.headers.get("Content-Length", "0") or "0")
            raw = self.rfile.read(n) if n > 0 else b"{}"
            try:
                params = json.loads(raw.decode("utf-8")) if raw.strip() else {}
            except ValueError:
                self._json(HTTPStatus.BAD_REQUEST, {"error": "invalid JSON body"})
                return
            code, body = daemon.call(method, params if isinstance(params, dict) else {})
            self._json(code, body)

    return Handler


def main() -> None:
    ap = argparse.ArgumentParser(description="Mock HTTP server for agentdj web UI")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--state", default="playing", help="default scenario state")
    ap.add_argument("--freeze", action="store_true", help="do not advance track progress")
    args = ap.parse_args()
    daemon = MockDaemon(default_state=args.state, freeze=args.freeze)
    srv = ThreadingHTTPServer((args.host, args.port), make_handler(daemon))
    print(f"Serving agentdj web UI at http://{args.host}:{args.port} (state={args.state})", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
