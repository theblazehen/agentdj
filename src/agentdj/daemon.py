"""The daemon: owns the player, sensors, store and wake engine, and serves the local API.

Every tick (1 s): apply queued commands, poll sensors, read the player, close or open plays, keep
one track ahead, step the wake engine. Every bucket (10 s): take each sensor's contribution and
store it under the declared retention. Resolving URLs and analysing tracks run off the loop.
"""

from __future__ import annotations

import contextlib
import json
import os
import queue as stdqueue
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agentdj import config as cfgmod
from agentdj import summary as summ
from agentdj.api import ApiServer
from agentdj.plugins import (
    Analyzer,
    Bus,
    Candidate,
    Catalog,
    Ended,
    Learner,
    Player,
    PlayerState,
    Sensor,
    SensorContext,
    Track,
    TypingTap,
    load_plugin,
)
from agentdj.queue import Adopt, Load, NeedFallback, Pick, Reresolve, artist_ok, fallback, is_video_id, plan_ahead
from agentdj.store import Store
from agentdj.wakes import (
    EarlyRead,
    Feedback,
    NewPlay,
    PlayView,
    Presence,
    Tick,
    Wake,
    WakeConfig,
    WakeState,
    mmss,
    step,
)

SKIP_ENDS = {"skip": "user_skip", "dislike": "dislike_skip", "now": "agent_skip"}
PLAYER_ENDS = {"natural": "natural", "skip": "skipped_via_player_controls", "error": "error"}
NATURAL_TAIL_S = 15  # heuristic: an end within this many seconds of the track's end was natural
WAIT_MAX_S = 290.0


def _stderr(msg: str) -> None:
    print(f"{time.strftime('%H:%M:%S')} {msg}", file=sys.stderr, flush=True)


@dataclass
class _Cmd:
    name: str
    params: dict[str, Any]
    done: threading.Event = field(default_factory=threading.Event)
    result: Any = None
    error: str | None = None


class Daemon:
    def __init__(
        self,
        cfg: Mapping[str, Any],
        store: Store,
        player: Player,
        catalog: Catalog,
        sensors: list[Sensor] = (),  # type: ignore[assignment]
        analyzer: Analyzer | None = None,
        learner: Learner | None = None,
        log: Callable[[str], None] = _stderr,
        echo: Callable[[str], None] = lambda line: print(line, flush=True),
    ) -> None:
        self.cfg = cfg
        self.store, self.player, self.catalog = store, player, catalog
        self.sensors, self.analyzer, self.learner = list(sensors), analyzer, learner
        self.log, self.echo = log, echo
        self.wcfg = WakeConfig.from_config(cfg.get("wakes", {}))
        self.wstate = WakeState()
        self.tick_s = float(cfg["daemon"]["tick_s"])
        self.bucket_s = float(cfg["daemon"]["bucket_s"])
        self.stale_s = float(cfg["queue"]["stale_url_h"]) * 3600
        self.lock = threading.RLock()
        self.cmds: stdqueue.Queue[_Cmd] = stdqueue.Queue()
        self.wake_cond = threading.Condition()
        self.stopping = threading.Event()
        self.bus, self.tap = Bus(), TypingTap()
        self.cur: dict[str, Any] | None = None  # the current play
        self.ended_by: tuple[int, str] | None = None  # (play id, end reason) from our own skip
        self.ends: dict[str, Ended] = {}  # player-reported ends by URL
        self.failed: set[str] = set()
        self.resolving = threading.Event()
        self.pending_failures: list[tuple[str, str]] = []
        self.pending_feedback: list[Feedback] = []
        self.first_read = True
        self.st: PlayerState | None = None
        self.player_ok = True
        self.player_error = ""
        self.player_retry_at = 0.0
        self.fallback_retry_at = 0.0
        self.live: dict[str, Any] = {}
        self.contexts: dict[str, str] = {}
        self.last_bucket_at = time.time()
        self.last_prune_at = 0.0
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="analyze")
        self.loop_thread: threading.Thread | None = None
        self.api: ApiServer | None = None

    # ------------------------------------------------------------ construction

    @classmethod
    def from_config(cls, cfg: Mapping[str, Any]) -> Daemon:
        store = Store(cfg["daemon"]["db"], cfg["retention"]["aggregated_days"], log=_stderr)

        def make(kind: str, table: str, name: str) -> Any:
            return load_plugin(kind, name)(cfgmod.section(cfg, table, name))

        player = make("player", "player", cfg["player"]["use"])
        catalog = make("catalog", "catalog", cfg["catalog"]["use"])
        sensors = [make("sensor", "sensors", n) for n in cfg["sensors"]["enabled"]]
        analyzer = make("analyzer", "analyzer", cfg["analyzer"]["use"]) if cfg["analyzer"]["use"] else None
        if analyzer is not None and not analyzer.available():
            _stderr(f"analyzer {cfg['analyzer']['use']}: not available (missing extra or models); analysis off")
            analyzer = None
        learner = make("learner", "learner", cfg["learner"]["use"]) if cfg["learner"]["use"] else None
        return cls(cfg, store, player, catalog, sensors, analyzer, learner)

    # ------------------------------------------------------------ lifecycle

    def start(self, serve: bool = True) -> None:
        for s in self.sensors:
            self.store.declare(s.name, s.retention)
        ctx = SensorContext(self.bus, self.tap, self._record, self.store.calib, self.log)
        for s in self.sensors:
            try:
                s.start(ctx)
            except Exception as e:
                self.log(f"sensor {s.name}: cannot start: {type(e).__name__}: {e}")
        try:
            self.player.start()
        except Exception as e:
            self.player_ok, self.player_error = False, str(e)
        if serve:
            self.api = ApiServer(self.cfg["daemon"]["socket"], self.methods())
            self.api.start()
        self.loop_thread = threading.Thread(target=self.loop, name="tick", daemon=True)
        self.loop_thread.start()
        self.log("READY")

    def stop(self) -> None:
        self.stopping.set()
        if self.loop_thread:
            self.loop_thread.join(5)
        if self.api:
            self.api.stop()
        for s in self.sensors:
            with contextlib.suppress(Exception):
                s.stop()
        self.pool.shutdown(wait=False, cancel_futures=True)
        if self.cur:
            self._save_progress()
        self.player.stop()

    def loop(self) -> None:
        while not self.stopping.wait(self.tick_s):
            now = time.time()
            try:
                self.tick(now)
                if now - self.last_bucket_at >= self.bucket_s:
                    self.bucket(now)
                if now - self.last_prune_at >= 3600:
                    self.last_prune_at = now
                    self.store.prune(now)
            except Exception as e:
                self.log(f"tick: {type(e).__name__}: {e}")

    def _record(self, kind: str, row: dict) -> None:
        if kind == "typed":
            self.store.add_typed(row)
        elif kind.startswith("calib."):
            self.store.add_calib(kind.removeprefix("calib."), row["t"], {k: v for k, v in row.items() if k != "t"})
        else:
            raise ValueError(f"unknown record kind {kind!r}")

    # ------------------------------------------------------------ the tick

    def tick(self, now: float) -> list[Wake]:
        last = getattr(self, "_last_tick", now)
        self._last_tick = now
        dt = now - last
        while True:
            try:
                c = self.cmds.get_nowait()
            except stdqueue.Empty:
                break
            try:
                c.result = self._apply(c, now)
            except Exception as e:
                c.error = f"{type(e).__name__}: {e}"
            c.done.set()

        candidates: list[Candidate] = []
        for s in self.sensors:
            try:
                p = s.poll(now)
            except Exception as e:
                self.log(f"sensor {s.name}: poll: {e}")
                continue
            self.live.update(p.live)
            candidates += p.candidates
            if p.context:
                self.contexts[s.name] = p.context

        with self.lock:
            feedback, self.pending_feedback = self.pending_feedback, []
            failures, self.pending_failures = self.pending_failures, []
        base = {
            "now": now,
            "feedback": tuple(feedback),
            "load_failures": tuple(failures),
            "candidates": tuple(candidates),
            "presence": self._presence(),
        }

        if not self.player_ok and now >= self.player_retry_at:
            try:
                self.player.start()
                self.player_ok = True
            except Exception as e:
                self.player_error, self.player_retry_at = str(e), now + 10
        st = None
        if self.player_ok:
            try:
                st = self.player.state()
                for e in self.player.take_ended():
                    self.ends[e.url] = e
            except Exception as e:
                self.player_ok, self.player_error, self.player_retry_at = False, str(e), now + 1
                self.log(f"player: {e}")
        if st is None:
            return self._step(Tick(player_ok=False, player_error=self.player_error, **base))
        self.st = st

        new_play = None
        if st.current and st.title and (self.cur is None or st.current != self.cur["url"]):
            new_play = self._new_play(st, now)
        self.first_read = False

        pick_d = self.store.pick()
        pick = Pick.from_dict(pick_d) if pick_d else None
        self._keep_ahead(st, pick, now)

        cur = self.cur
        if cur and st.status == "playing" and st.current == cur["url"]:
            cur["heard"] += dt
            cur["length"] = cur["length"] or st.length
            cur["last_pos"] = st.pos
        has_next = bool(pick) and pick.key != (cur and cur["key"]) and pick.key not in self.failed
        view = (
            PlayView(cur["id"], cur["key"], cur["length"] or 0.0, cur["heard"], cur["tag"], cur["buckets"])
            if cur
            else None
        )
        early = (lambda: self._early_read(now)) if cur else None
        return self._step(
            Tick(status=st.status, pos=st.pos, play=view, new_play=new_play, has_next=has_next, early=early, **base)
        )

    def _step(self, tick: Tick) -> list[Wake]:
        self.wstate, wakes = step(self.wstate, tick, self.wcfg)
        play_id = self.cur["id"] if self.cur else None
        for w in wakes:
            self.store.add_wake(tick.now, w.kind, w.text, w.notify, play_id)
            self.echo(f"{'WAKE' if w.notify else 'note'} {w.kind} | {w.text}")
        if any(w.notify for w in wakes):
            with self.wake_cond:
                self.wake_cond.notify_all()
        return wakes

    def _presence(self) -> Presence | None:
        if "camera_ok" not in self.live:
            return None
        return Presence(bool(self.live["camera_ok"]), bool(self.live.get("present")), self.live.get("absent_since"))

    def _early_read(self, now: float) -> EarlyRead:
        assert self.cur is not None
        self._save_progress()
        s = self._summarize(self.store.play(self.cur["id"]) or {}, now, "playing")
        return EarlyRead(summ.fmt_summary(s, self._describe), bool(s["face"] or s["kpm"] or s["cpm"]))

    # ------------------------------------------------------------ plays

    def _describe(self, f: dict | None) -> str:
        return self.analyzer.describe(f) if self.analyzer else ("music: not analysed" if not f else f"music: {f}")

    def _decode(self) -> Callable[[list[float], int], list[str]] | None:
        for s in self.sensors:
            if callable(dec := getattr(s, "decode_topic", None)):
                return dec
        return None

    def _summarize(self, play: dict, end: float, ended: str) -> dict:
        return summ.summarize(
            self.store, play, end, ended, music=self.store.features(play.get("video_id")), decode=self._decode()
        )

    def _end_reason(self, cur: dict) -> tuple[str, str]:
        if self.ended_by and self.ended_by[0] == cur["id"]:
            return self.ended_by[1], "exact"
        if e := self.ends.pop(cur["url"], None):
            return PLAYER_ENDS[e.reason], self.player.end_reliability.get(e.reason, "heuristic")
        natural = bool(cur["length"]) and cur["length"] - cur["last_pos"] <= NATURAL_TAIL_S
        return ("natural" if natural else "skipped_via_player_controls"), "heuristic"

    def _save_progress(self) -> None:
        c = self.cur
        if c:
            self.store.update_play(c["id"], heard=c["heard"], last_pos=c["last_pos"], length=c["length"])

    def _finish(self, cur: dict, now: float, ended: str, reliability: str) -> dict:
        self._save_progress()
        self.store.update_play(cur["id"], end=now, ended=ended, end_reliability=reliability)
        s = self._summarize(self.store.play(cur["id"]) or {}, now, ended)
        self.store.update_play(cur["id"], summary=s)
        return s

    def _new_play(self, st: PlayerState, now: float) -> NewPlay:
        loaded = self.store.loaded()
        meta = loaded.get(st.current or "") or next(
            (v for v in reversed(loaded.values()) if v.get("key") == st.title), None
        )
        prev = None
        resumed = self.first_read
        if self.cur:
            prev = self._finish(self.cur, now, *self._end_reason(self.cur))
        elif (op := self.store.open_play()) is not None:
            if resumed and op["key"] == st.title:  # the daemon restarted during this play: carry on with it
                self.cur = {
                    **op,
                    "url": st.current,
                    "buckets": self.store.q("SELECT COUNT(*) AS n FROM buckets WHERE play_id = ?", (op["id"],))[0]["n"],
                }
                self.log(f"resumed: {st.title}")
                return NewPlay(resumed=True)
            self.cur = {**op, "url": None, "buckets": 0}
            prev = self._finish(self.cur, now, *self._end_reason(self.cur))
        title, _, artist = (st.title or "").partition(" — ")
        cur = {
            "key": st.title,
            "title": meta["title"] if meta else title,
            "artist": meta["artist"] if meta else artist,
            "video_id": meta.get("videoId") if meta else None,
            "length": st.length or (meta or {}).get("length") or 0.0,
            "start": now,
            "heard": 0.0,
            "last_pos": st.pos,
            "queued": meta is not None and meta.get("tag") != "fallback",
            "tag": (meta or {}).get("tag") or "",
            "why": (meta or {}).get("why") or "",
        }
        cur["id"] = self.store.start_play(**cur)
        self.cur = {**cur, "url": st.current, "buckets": 0}
        self.ended_by = None
        self.store.add_event(now, "play", {"key": cur["key"]}, cur["id"])
        # the agent's pick is consumed once it starts; left queued it would be loaded again after
        # every later track
        if (q := self.store.pick()) and Pick.from_dict(q).key == st.title:
            self.store.set_pick(None)
        if resumed:
            self.log(f"resumed: {st.title}")
            return NewPlay(resumed=True)
        text = (
            f"now: {st.title} ({mmss(cur['length'])}). Queue the next one. || now's "
            f"{self._describe(self.store.features(cur['video_id']))}"
        )
        if prev:
            text += f" || prev: {summ.fmt_summary(prev, self._describe)}"
        for ctx in self.contexts.values():
            text += f" || {ctx}"
        return NewPlay(resumed=False, text=text)

    # ------------------------------------------------------------ one track ahead

    def _keep_ahead(self, st: PlayerState, pick: Pick | None, now: float) -> None:
        if self.resolving.is_set():
            return
        loaded = self.store.loaded()
        cur_key = self.cur["key"] if self.cur else None
        action = plan_ahead(st, pick, loaded, self.failed, cur_key, now, self.stale_s)
        if isinstance(action, Load | Reresolve):
            self._start_load(action.pick)
        elif isinstance(action, Adopt):
            old = loaded[action.url]
            self.store.set_loaded(action.url, {**action.pick.as_dict(), "key": action.pick.key}, old["loaded_at"])
        elif isinstance(action, NeedFallback) and now >= self.fallback_retry_at:
            fc = self.cfg["fallback"]
            exclude = {self.cur["video_id"]} if self.cur and self.cur.get("video_id") else set()
            fb = fallback(self.store.plays(), now, exclude, self.failed, fc["avoid_recent_h"], fc["hour_window"])
            if fb:
                self._start_load(fb)
            else:
                self.fallback_retry_at = now + 30

    def _start_load(self, pick: Pick) -> None:
        self.resolving.set()
        threading.Thread(target=self._load, args=(pick,), name="load", daemon=True).start()

    def _load(self, pick: Pick) -> None:
        try:
            url = self.catalog.resolve(pick.video_id)
            self.player.load_next(url, pick.key)
            now = time.time()
            self.store.set_loaded(url, {**pick.as_dict(), "key": pick.key}, now)
            self.store.add_event(now, "loaded", {"key": pick.key, "tag": pick.tag})
            if self.analyzer and self.store.features(pick.video_id) is None:
                self.pool.submit(self._analyze, pick.video_id, url)
        except Exception as e:
            self.failed.add(pick.key)
            with self.lock:
                self.pending_failures.append((pick.key, f"{type(e).__name__}: {e}"[:300]))
        finally:
            self.resolving.clear()

    def _analyze(self, video_id: str, url: str | None = None) -> dict | None:
        if (f := self.store.features(video_id)) is not None:
            return f
        if self.analyzer is None:
            return None
        url = url or self.catalog.resolve(video_id)
        t0 = time.time()
        out = subprocess.run(
            self.analyzer.argv(video_id, url),
            capture_output=True,
            text=True,
            timeout=900,
            env={**os.environ, "TF_CPP_MIN_LOG_LEVEL": "3"},
        )
        result = None
        for line in reversed(out.stdout.splitlines()):  # libraries may print before the JSON line
            with contextlib.suppress(ValueError):
                result = json.loads(line)
                break
        if not isinstance(result, dict):
            result = {"error": f"analyzer exited {out.returncode}: {out.stderr.strip()[-200:]}"}
        secs = result.pop("secs", round(time.time() - t0, 1))
        self.store.put_features(
            video_id,
            None if "error" in result else result,
            error=result.get("error"),
            analyzer=self.analyzer.name,
            secs=secs,
        )
        return self.store.features(video_id)

    # ------------------------------------------------------------ buckets

    def bucket(self, now: float) -> None:
        dur, self.last_bucket_at = now - self.last_bucket_at, now
        contributions = {}
        for s in self.sensors:
            try:
                contributions[s.name] = s.take()
            except Exception as e:
                self.log(f"sensor {s.name}: take: {e}")
        play_id = self.cur["id"] if self.cur else None
        playing = bool(self.st and self.st.status == "playing")
        self.store.add_bucket(round(now), round(dur, 1), play_id, playing, contributions)
        if self.cur:
            self.cur["buckets"] += 1
            self._save_progress()

    # ------------------------------------------------------------ commands (run on the tick thread)

    def command(self, name: str, timeout: float = 10.0, **params: Any) -> Any:
        c = _Cmd(name, params)
        self.cmds.put(c)
        if not c.done.wait(timeout):
            raise TimeoutError(f"daemon did not apply {name} within {timeout}s")
        if c.error:
            raise RuntimeError(c.error)
        return c.result

    def _apply(self, c: _Cmd, now: float) -> Any:
        name, cur = c.name, self.cur
        pos = self.st.pos if self.st else None
        self.store.add_event(now, "cmd", {"cmd": name, **c.params, "track": cur and cur["key"]}, cur and cur["id"])
        if name in ("like", "dislike", "say"):
            text = c.params.get("text", "") if name == "say" else None
            if name != "say" and not cur:
                raise ValueError("nothing playing")
            self.store.add_feedback(now, cur and cur["id"], name, text, pos)
            with self.lock:
                self.pending_feedback.append(Feedback(name, text or "", bool(c.params.get("skip"))))
        if name in ("skip", "now") or (name == "dislike" and c.params.get("skip")):
            if cur:
                self.ended_by = (cur["id"], SKIP_ENDS[name])
            self.player.skip()
        elif name == "pause":
            self.player.toggle_pause()
        elif name == "vol":
            self.player.add_volume(int(c.params.get("delta", 5)))
        elif name == "mark":
            self.store.add_event(now, "mark", {"text": c.params["text"]})
        return {"ok": True, "track": cur and cur["key"]}

    # ------------------------------------------------------------ API

    def methods(self) -> dict[str, Callable[..., Any]]:
        return {
            "status": self.api_status,
            "queue": self.api_queue,
            "search": self.api_search,
            "similar": self.api_similar,
            "analyze": self.api_analyze,
            "history": self.api_history,
            "feedback": self.api_feedback,
            "skip": self.api_skip,
            "pause": lambda: self.command("pause"),
            "volume": lambda delta: self.command("vol", delta=delta),
            "mark": lambda text: self.command("mark", text=text),
            "lanes": self.api_lanes,
            "reward": self.api_reward,
            "ntest": self.api_ntest,
            "wait": self.api_wait,
            "notes": self.api_notes,
            "import": self.api_import,
        }

    def _played(self) -> dict[str, str]:
        since = time.time() - float(self.cfg["queue"]["played_marker_h"]) * 3600
        return {v: time.strftime("%H:%M", time.localtime(t)) for v, t in self.store.played_since(since).items()}

    def _hits(self, tracks: list[Track], chosen: int | None = None) -> list[dict]:
        played = self._played()
        return [
            {
                "i": i,
                "videoId": t.video_id,
                "title": t.title,
                "artist": t.artist,
                "length": t.length,
                "played_at": played.get(t.video_id),
                "chosen": i == chosen,
            }
            for i, t in enumerate(tracks)
        ]

    def _find(self, query: str, pick: int) -> tuple[Track, list[dict]]:
        if is_video_id(query):
            t = self.catalog.lookup(query)
            if t is None:
                raise LookupError(f"no song with videoId {query}")
            return t, self._hits([t], 0)
        hits = self.catalog.search(query, 5)
        if not hits:
            raise LookupError(f"no songs found for {query!r}")
        if not 0 <= pick < len(hits):
            raise ValueError(f"pick {pick} out of range (0-{len(hits) - 1})")
        return hits[pick], self._hits(hits, pick)

    def api_search(self, query: str, limit: int = 5) -> dict:
        return {"hits": self._hits(self.catalog.search(query, limit))}

    def api_queue(self, query: str, pick: int = 0, tag: str = "", why: str = "") -> dict:
        """Make a song the next track: an 11-character videoId is looked up and queued as is; a
        search query queues hit `pick`, only when the query names one of its artists."""
        t, hits = self._find(query, pick)
        if not is_video_id(query) and not artist_ok(query, t):
            return {
                "queued": None,
                "hits": hits,
                "refused": f"not queued: pick {pick}'s artist isn't in {query!r}; put the artist in the query "
                "or choose another pick",
            }
        p = Pick.from_track(t, tag, why)
        self.failed.discard(p.key)
        self.store.set_pick(p.as_dict())
        self.store.add_event(time.time(), "queue", p.as_dict())
        return {"queued": p.as_dict(), "hits": hits}

    def api_similar(self, query: str, pick: int = 0) -> dict:
        t, hits = self._find(query, pick)
        return {
            "seed": hits[pick if not is_video_id(query) else 0],
            "radio": self._hits(self.catalog.radio(t.video_id, 25)),
        }

    def api_analyze(self, query: str, pick: int = 0) -> dict:
        if self.analyzer is None:
            raise ValueError("no analyzer configured or available")
        t, hits = self._find(query, pick)
        f = self._analyze(t.video_id)
        return {"track": hits[pick if not is_video_id(query) else 0], "features": f, "text": self._describe(f)}

    def api_history(self, n: int = 10) -> dict:
        plays = self.store.plays(limit=n)
        return {
            "plays": [{"id": s["id"], "start": s["start"], "line": summ.fmt_summary(s, self._describe)} for s in plays]
        }

    def api_feedback(self, kind: str, text: str = "", skip: bool = False) -> Any:
        if kind not in ("like", "dislike", "say"):
            raise ValueError("kind must be like, dislike or say")
        if kind == "say" and not text:
            raise ValueError("say needs text")
        return self.command(kind, **({"text": text} if kind == "say" else {"skip": skip} if kind == "dislike" else {}))

    def api_skip(self, by: str = "listener") -> Any:
        return self.command("skip" if by == "listener" else "now")

    def api_status(self, n: int = 3) -> dict:
        st, cur = self.st, self.cur
        loaded = self.store.loaded()
        last_input = self.live.get("last_input")
        lb = self.store.last_bucket()
        return {
            "t": time.time(),
            "player": st and {"status": st.status, "key": st.title, "pos": st.pos, "length": st.length},
            "player_ok": self.player_ok,
            "upcoming": [loaded.get(u, {}).get("key", "?") for u in st.ahead] if st else [],
            "pick": self.store.pick(),
            "play": cur and {k: v for k, v in cur.items() if k != "url"},
            "camera_ok": self.live.get("camera_ok"),
            "present": self.live.get("present"),
            "last_input_s_ago": round(time.time() - last_input) if last_input else None,
            "last_bucket": lb and {"t": lb["t"], "dur": lb["dur"], "playing": bool(lb["playing"]), **lb["data"]},
            "failed": sorted(self.failed),
            "recent": self.api_history(n)["plays"] if n else [],
        }

    def _learner(self) -> Learner:
        if self.learner is None:
            raise ValueError("no learner configured")
        return self.learner

    def api_lanes(self) -> dict:
        from agentdj.learners.bandit import daypart

        now = time.time()
        desk = bool(self.live.get("present", True)) if self.live.get("camera_ok") else True
        return self._learner().lanes(self.store.plays(), self.store.all_features(), (daypart(now), desk), now)

    def api_reward(self, n: int = 15) -> dict:
        rows = self._learner().scored(self.store.plays(), self.store.all_features())[-n:]
        return {
            "plays": [
                {
                    "start": t["start"],
                    "reward": r,
                    "lane": ln,
                    "ended": t.get("ended"),
                    "artist": t["artist"],
                    "title": t["title"],
                    "tag": t.get("tag", ""),
                }
                for t, r, ln in rows
            ]
        }

    def api_ntest(self, tag_a: str, tag_b: str, metric: str = "reward") -> dict:
        return self._learner().ntest(self.store.plays(), self.store.all_features(), tag_a, tag_b, metric)

    def api_wait(self, after: int | None = None, consumer: str | None = None, block_s: float = WAIT_MAX_S) -> dict:
        """Wakes after a cursor, blocking up to `block_s` (at most 290 s) for the first one. With
        `consumer`, the cursor is kept in the store under that name (first use: start now)."""
        if consumer:
            after = self.store.cursor(consumer)
        if after is None:
            after = self.store.last_wake_id()
        deadline = time.monotonic() + max(0.0, min(float(block_s), WAIT_MAX_S))
        with self.wake_cond:
            while not (wakes := self.store.wakes_after(after)):
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                self.wake_cond.wait(left)
        cursor = wakes[-1]["id"] if wakes else after
        if consumer:
            self.store.set_cursor(consumer, cursor)
        return {"wakes": wakes, "cursor": cursor}

    def api_notes(self) -> dict:
        p = Path(self.cfg["daemon"]["notes"])
        return {"path": str(p), "text": p.read_text() if p.exists() else ""}

    def api_import(self, path: str) -> dict:
        from agentdj.importer import import_dir

        return import_dir(self.store, Path(path).expanduser(), log=self.log)


def main(cfg: Mapping[str, Any] | None = None) -> None:
    d = Daemon.from_config(cfg or cfgmod.load())
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))  # supervisors stop with SIGTERM: run stop() too
    d.start()
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass
    finally:
        d.stop()
        d.store.close()
