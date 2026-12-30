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
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from agentdj import config as cfgmod
from agentdj import sessions as sessmod
from agentdj import slate as slatemod
from agentdj import summary as summ
from agentdj.analyzers.essentia import fmt_features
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
    early_due,
    mmss,
    step,
)

SKIP_ENDS = {"skip": "user_skip", "dislike": "dislike_skip", "now": "agent_skip"}
PLAYER_ENDS = {"natural": "natural", "skip": "skipped_via_player_controls", "error": "error"}
NATURAL_TAIL_S = 15  # heuristic: an end within this many seconds of the track's end was natural
WAIT_MAX_S = 290.0
NOW_WAIT_S = 40.0  # `now` waits this long for the agent's pick to load before giving up
PLAYED_URLS = 200  # player entries remembered as having become a play
UNSEEN_MAX = 30  # unseen ended entries kept for recording (as many as loaded entries are kept)
STALE_REREADS = 2  # extra reads of a player whose read is older than its end reports
ANALYZE_TIMEOUT_S = 900


def _stderr(msg: str) -> None:
    print(f"{time.strftime('%H:%M:%S')} {msg}", file=sys.stderr, flush=True)


def sensor_from_config(cfg: Mapping[str, Any], name: str) -> Sensor:
    """The sensor enabled as `name`: an exec sensor when its `[sensors.<name>]` table has a
    `command`, otherwise the sensor plugin registered under that name."""
    section = cfgmod.section(cfg, "sensors", name)  # type: ignore[arg-type]
    if "command" in section:
        from agentdj.sensors.exec import ExecSensor

        return ExecSensor(name, section)
    return load_plugin("sensor", name)(section)


@dataclass
class _Cmd:
    name: str
    params: dict[str, Any]
    done: threading.Event = field(default_factory=threading.Event)
    lock: threading.Lock = field(default_factory=threading.Lock)
    state: str = "queued"  # then "running" on the tick thread, or "cancelled" by a caller that gave up
    result: Any = None
    error: Exception | None = None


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
        self.bus, self.tap = Bus(log=log), TypingTap()
        self.cur: dict[str, Any] | None = None  # the current play
        self.last_summary: dict | None = None  # the play that ended last, for the next track wake
        self.last_key: str | None = None
        self.last_play_id: int | None = None  # the play that ended last in this run
        self.ended_by: tuple[int, str] | None = None  # (play id, end reason) from our own skip
        # a skip asked for while nothing was ahead (the player ignores it): the play to skip once
        # an entry is loaded ahead; dropped when that play ends first
        self.pending_skip: int | None = None
        self.ends: dict[str, Ended] = {}  # player-reported ends by URL
        # player entries whose latest load became a play (ordered set, under lock); a load of a URL
        # takes it out again, so an error ending that load counts as a failed load
        self.played_urls: dict[str, None] = {}
        # loaded entries the player reported ended before their load became a play (in order, under
        # lock): recorded once no play is open, kept until then
        self.unseen: list[str] = []
        self.failed: dict[str, str] = {}  # videoId -> track key, picks that could not be loaded (under lock)
        self.resolving = threading.Event()
        self.load_gen = 0  # loads finished; a tick plans only when none finished since it read the player
        self.new_play: NewPlay | None = None  # set when this tick's reconciliation opened a play
        self.analyzing: dict[str, threading.Event] = {}  # videoId -> set when its analysis ends (under lock)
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
        self.started: list[Sensor] = []  # sensors start() has started, for stop()
        self._history_cache: tuple[str, float, list[dict[str, Any]], sessmod.SessionGraph] | None = None

    # ------------------------------------------------------------ construction

    @classmethod
    def from_config(cls, cfg: Mapping[str, Any]) -> Daemon:
        ret = cfg["retention"]
        store = Store(cfg["daemon"]["db"], ret["aggregated_days"], log=_stderr, sensor_text_h=ret["sensor_text_h"])

        def make(kind: str, table: str, name: str) -> Any:
            return load_plugin(kind, name)(cfgmod.section(cfg, table, name))

        player = make("player", "player", cfg["player"]["use"])
        catalog = make("catalog", "catalog", cfg["catalog"]["use"])
        sensors = [sensor_from_config(cfg, n) for n in cfg["sensors"]["enabled"]]
        analyzer = make("analyzer", "analyzer", cfg["analyzer"]["use"]) if cfg["analyzer"]["use"] else None
        if analyzer is not None and not analyzer.available():
            _stderr(f"analyzer {cfg['analyzer']['use']}: not available (missing extra or models); analysis off")
            analyzer = None
        learner = make("learner", "learner", cfg["learner"]["use"]) if cfg["learner"]["use"] else None
        return cls(cfg, store, player, catalog, sensors, analyzer, learner)

    # ------------------------------------------------------------ lifecycle

    def start(self, serve: bool = True) -> None:
        """Claim the API socket first, so a second daemon stops there before it starts anything;
        then the sensors, the player, the API and the tick. A failure on the way stops whatever
        had started."""
        try:
            if serve:
                self.api = ApiServer(self.cfg["daemon"]["socket"], self.methods())
            for s in self.sensors:
                self.store.declare(s.name, s.retention)
            ctx = SensorContext(self.bus, self.tap, self._record, self.store.calib, self.log, self.store.declare)
            for s in self.sensors:
                self.started.append(s)  # stopped on the way out even when its start fails halfway
                try:
                    s.start(ctx)
                except Exception as e:
                    self.log(f"sensor {s.name}: cannot start: {type(e).__name__}: {e}")
            try:
                self.player.start()
            except Exception as e:
                self.player_ok, self.player_error = False, str(e)
            if self.api:
                self.api.start()
            self.loop_thread = threading.Thread(target=self.loop, name="tick", daemon=True)
            self.loop_thread.start()
        except BaseException:
            self.stop()
            raise
        self.log("READY")

    def stop(self) -> None:
        if self.stopping.is_set():
            return
        self.stopping.set()
        if self.loop_thread:
            self.loop_thread.join(5)
        if self.api:
            self.api.stop()
        for s in self.started:
            with contextlib.suppress(Exception):
                s.stop()
        self.pool.shutdown(wait=False, cancel_futures=True)
        if self.cur:
            self._save_progress(self.cur)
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
                    self.store.prune(now)  # leaves the buckets of plays without a frozen summary alone
            except Exception as e:
                self.log(f"tick: {type(e).__name__}: {e}")

    def _record(self, kind: str, row: dict) -> None:
        if kind == "typed":
            self.store.add_typed(row)
        elif kind.startswith("calib."):
            self.store.add_calib(kind.removeprefix("calib."), row.get("t"), {k: v for k, v in row.items() if k != "t"})
        else:
            raise ValueError(f"unknown record kind {kind!r}")

    # ------------------------------------------------------------ the tick

    def tick(self, now: float) -> list[Wake]:
        last = getattr(self, "_last_tick", now)
        self._last_tick = now
        dt = now - last
        self.new_play = None
        while True:
            try:
                c = self.cmds.get_nowait()
            except stdqueue.Empty:
                break
            with c.lock:
                if c.state == "cancelled":
                    continue
                c.state = "running"
            try:
                c.result = self._apply(c, now)
            except Exception as e:
                c.error = e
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

        gen = self.load_gen  # before the player is read: a load finishing after it makes this read stale
        st = self._reconcile(now)
        presence = self._presence()
        if st is None:
            inputs = self._inputs(now, candidates, presence)
            return self._step(Tick(player_ok=False, player_error=self.player_error, **inputs))

        new_play = self.new_play
        pick_d = self.store.pick()
        pick = Pick.from_dict(pick_d) if pick_d else None
        try:
            self._keep_ahead(st, pick_d, pick, now, gen)
            if self.pending_skip is not None and self.cur and self.cur["id"] == self.pending_skip and st.ahead:
                self.pending_skip = None
                self.player.skip()
        except Exception as e:  # e.g. the player refusing a command: this tick's wakes still go out
            self.log(f"player: {type(e).__name__}: {e}")

        cur = self.cur
        if cur and st.status == "playing" and st.current == cur["url"]:
            cur["heard"] += dt
            cur["length"] = cur["length"] or st.length
            cur["last_pos"] = st.pos
        with self.lock:
            has_next = bool(pick) and not self._is_current(pick.video_id) and pick.video_id not in self.failed
        view = (
            PlayView(cur["id"], cur["key"], cur["length"] or 0.0, cur["heard"], cur["tag"], cur["buckets"])
            if cur
            else None
        )
        tick = Tick(
            status=st.status,
            pos=st.pos,
            play=view,
            new_play=new_play,
            last_key=self.last_key,
            has_next=has_next,
            **self._inputs(now, candidates, presence),
        )
        if early_due(self.wstate, tick, self.wcfg):
            tick = replace(tick, early=self._early_read(now))
        return self._step(tick)

    def _inputs(self, now: float, candidates: list[Candidate], presence: Presence | None) -> dict[str, Any]:
        """The tick's inputs besides the player. Feedback and load failures are taken off their
        lists here, right before the step that turns them into wakes."""
        with self.lock:
            feedback, self.pending_feedback = self.pending_feedback, []
            failures, self.pending_failures = self.pending_failures, []
        return {
            "now": now,
            "feedback": tuple(feedback),
            "load_failures": tuple(failures),
            "candidates": tuple(candidates),
            "presence": presence,
        }

    def _reconcile(self, now: float) -> PlayerState | None:
        """Read the player and bring the plays up to date with it: its end reports kept, the
        current play closed once the player has left it, a play opened for a new entry (kept in
        self.new_play for this tick's wakes). None while the player cannot be read. Commands that
        act on the current play run this first, so they act on the play the player is on."""
        if not self.player_ok and now >= self.player_retry_at:
            try:
                self.player.start()
                self.player_ok = True
            except Exception as e:
                self.player_error, self.player_retry_at = str(e), now + 10
        if not self.player_ok:
            return None
        try:
            st = self.player.state()
            ended = self.player.take_ended()
            for _ in range(STALE_REREADS):
                # an end reported for the entry the read shows as current came after the read
                # (the player moved on while it was read): read it again
                if not st.current or all(e.url != st.current for e in ended):
                    break
                st = self.player.state()
                ended += self.player.take_ended()
        except Exception as e:
            self.player_ok, self.player_error, self.player_retry_at = False, str(e), now + 1
            self.log(f"player: {e}")
            return None
        self._player_ends(ended)
        self.st = st
        if (np := self._sync_play(st, now)) is not None:
            self.new_play = np
        return st

    def _is_current(self, video_id: str | None) -> bool:
        return bool(video_id) and self.cur is not None and self.cur.get("video_id") == video_id

    def _player_ends(self, ended: list[Ended]) -> None:
        """Keep the player's end reports for the plays they end. An entry that ends in an error
        before its load became a play could not be played at all: its pick joins the failed set
        (once) and raises load_failed, so it is not loaded again. The other entries that ended
        before their load became a play started and ended between two reads of the player: they
        join self.unseen, in order, until _sync_play can record them."""
        loaded = None
        for e in ended:
            with self.lock:
                played = e.url in self.played_urls
            if e.reason == "error" and not played:
                loaded = self.store.loaded() if loaded is None else loaded
                if meta := loaded.get(e.url):
                    with self.lock:
                        if meta["videoId"] not in self.failed:
                            self.failed[meta["videoId"]] = meta["key"]
                            self.pending_failures.append(
                                (meta["key"], f"the player could not play it ({e.detail or 'error'})")
                            )
                    continue
            self.ends[e.url] = e
            if not played:
                with self.lock:
                    if e.url not in self.unseen:
                        self.unseen.append(e.url)
                    del self.unseen[:-UNSEEN_MAX]

    def _step(self, tick: Tick) -> list[Wake]:
        self.wstate, wakes = step(self.wstate, tick, self.wcfg)
        cur_id = self.cur["id"] if self.cur else None
        for w in wakes:
            play_id = w.play_id if w.play_id is not None else cur_id
            self.store.add_wake(tick.now, w.kind, w.text, w.notify, play_id, w.extra)
            # the log line leaves out sensor text (w.extra): it is kept only for sensor_text_h
            self.echo(f"{'WAKE' if w.notify else 'note'} {w.kind} | {w.text}{' [+ sensor text]' if w.extra else ''}")
        if any(w.notify for w in wakes):
            with self.wake_cond:
                self.wake_cond.notify_all()
        return wakes

    def _presence(self) -> Presence | None:
        if "camera_ok" not in self.live:
            return None
        return Presence(bool(self.live["camera_ok"]), bool(self.live.get("present")), self.live.get("absent_since"))

    def _early_read(self, now: float) -> EarlyRead:
        """The summary so far. A failure here becomes the read's text, so it cannot hold up the
        other wakes of this tick, and the read is not retried every second."""
        assert self.cur is not None
        try:
            self._save_progress(self.cur)
            s = self._summarize(self.store.play(self.cur["id"]) or {}, now, "playing")
            return EarlyRead(summ.fmt_summary(s, self._describe), bool(s["face"] or s["kpm"] or s["cpm"]))
        except Exception as e:
            self.log(f"early read: {type(e).__name__}: {e}")
            return EarlyRead(f"no summary ({type(e).__name__}: {e})", False)

    # ------------------------------------------------------------ plays

    def _describe(self, f: dict | None) -> str:
        """Cached features in words. Without a runnable analyzer they are still shown the way the
        Essentia analyzer (the one that made them, here or in the imported history) shows them."""
        if self.analyzer:
            return self.analyzer.describe(f)
        return fmt_features(f) if f else "music: not analysed"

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
        """The player's report first (a track that ended on its own before our skip landed ended
        naturally); a skip it reports is refined with the command that caused it."""
        mine = self.ended_by[1] if self.ended_by and self.ended_by[0] == cur["id"] else None
        if e := self.ends.pop(cur["url"], None):
            if e.reason == "skip" and mine:
                return mine, "exact"
            return PLAYER_ENDS[e.reason], self.player.end_reliability.get(e.reason, "heuristic")
        if mine:
            return mine, "exact"
        natural = bool(cur["length"]) and cur["length"] - cur["last_pos"] <= NATURAL_TAIL_S
        return ("natural" if natural else "skipped_via_player_controls"), "heuristic"

    def _save_progress(self, c: dict) -> None:
        self.store.update_play(c["id"], heard=c["heard"], last_pos=c["last_pos"], length=c["length"])

    def _close(self, cur: dict, now: float) -> None:
        """End a play: its end reason and its summary, written together into the play row (a
        play is never left ended without a summary). A summary that cannot be computed falls back
        to the play's basics; the play is left either way, so one bad value cannot hold up the
        following plays."""
        ended, reliability = self._end_reason(cur)
        try:
            self._save_progress(cur)
            end = {"end": now, "ended": ended, "end_reliability": reliability}
            play = {**(self.store.play(cur["id"]) or {}), **end}
            try:
                s = self._summarize(play, now, ended)
            except Exception as e:
                self.log(f"summary of {cur['key']}: {type(e).__name__}: {e}")
                s = summ.basics(self.store, play, now, ended)
            self.last_summary = s
            self.store.update_play(cur["id"], **end, summary=s)
        finally:
            self.last_key, self.last_play_id = cur["key"], cur["id"]
            if cur is self.cur:
                self.cur, self.ended_by, self.pending_skip = None, None, None

    def _sync_play(self, st: PlayerState, now: float) -> NewPlay | None:
        """Close the current play once the player has left it (another entry, or idle), record the
        entries that started and ended since the last read (self.unseen), and open a play for a new
        current entry, named by the player or, while it shows no title yet, by what was stored when
        the entry was loaded. On the first read after a start, a play left open by the previous run
        continues if the player is still on it, and is closed otherwise. Unseen entries wait while
        a play is open (a read that still showed it), so they are recorded after it, in order."""
        first, self.first_read = self.first_read, False
        if first and (op := self.store.open_play()) is not None:
            meta = self.store.loaded().get(st.current or "")
            vid = meta.get("videoId") if meta else None
            same = vid == op["video_id"] if vid and op["video_id"] else op["key"] == st.title
            if st.current and same:  # the daemon restarted during this play: carry on with it
                n = self.store.q("SELECT COUNT(*) AS n FROM buckets WHERE play_id = ?", (op["id"],))[0]["n"]
                self.cur = {**op, "url": st.current, "buckets": n}
                self._played(st.current)
                self.log(f"resumed: {op['key']}")
                return NewPlay(resumed=True)
            self._close({**op, "url": None, "buckets": 0}, now)
        if self.cur and st.current != self.cur["url"]:
            self._close(self.cur, now)
        if self.unseen and self.cur is None:
            loaded = self.store.loaded()
            with self.lock:
                unseen, self.unseen = self.unseen, []
            for url in unseen:
                with self.lock:
                    played = url in self.played_urls
                if url != st.current and not played and (meta := loaded.get(url)):
                    self._passed(st, url, meta, now)
        if self.cur is None and st.current:
            meta = self.store.loaded().get(st.current)
            if key := st.title or (meta or {}).get("key"):
                return self._new_play(st, key, meta, now, resumed=first)
        return None

    def _passed(self, st: PlayerState, url: str, meta: dict, now: float) -> None:
        """An entry we loaded that started and ended between two reads of the player: it becomes a
        play (the pick it was is consumed) and ends at once with the reason the player reported. No
        track wake: it is over; the next track wake shows it as prev."""
        self.log(f"passed: {meta['key']} started and ended between two reads of the player")
        length = meta.get("length") or 0.0
        self._new_play(replace(st, current=url, title=None, pos=0.0, length=length), meta["key"], meta, now, False)
        if self.cur is not None:
            self._close(self.cur, now)

    def _played(self, url: str) -> None:
        with self.lock:
            self.played_urls[url] = None
            if len(self.played_urls) > PLAYED_URLS:
                del self.played_urls[next(iter(self.played_urls))]

    def _new_play(self, st: PlayerState, key: str, meta: dict | None, now: float, resumed: bool) -> NewPlay:
        if meta is None:
            meta = next((v for v in reversed(self.store.loaded().values()) if v.get("key") == key), None)
        # the agent's pick, when it is this track, is consumed now; queued again since its entry was
        # loaded, its latest tag and reason are the ones this play goes by
        q = self.store.pick()
        if q and meta and meta.get("videoId") and q.get("videoId") == meta["videoId"]:
            meta = {**meta, **q}
        prev, self.last_summary = self.last_summary, None
        title, _, artist = key.partition(" — ")
        cur = {
            "key": key,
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
        self._played(st.current or "")
        self.ended_by = None
        self.store.add_event(now, "play", {"key": cur["key"]}, cur["id"])
        # the agent's pick is consumed once it starts; left queued it would be loaded again after
        # every later track. A pick queued meanwhile stays.
        if q and self._is_current(q["videoId"]):
            self.store.clear_pick(q)
            if nxt_req := self.store.pop_request():
                self.store.set_pick(nxt_req)
        if resumed:
            self.log(f"resumed: {key}")
            return NewPlay(resumed=True)
        text = (
            f"now: {key} ({mmss(cur['length'])}). Queue the next one. || now's "
            f"{self._describe(self.store.features(cur['video_id']))}"
        )
        if prev:
            text += f" || prev: {summ.fmt_summary(prev, self._describe)}"
        if self.cfg["wakes"].get("include_slate") and not self.store.pick():
            with contextlib.suppress(Exception):
                text += " || " + slatemod.fmt_slate_compact(self._build_slate(now=now))
        extra = "".join(f" || {ctx}" for ctx in self.contexts.values())
        return NewPlay(resumed=False, text=text, extra=extra)

    # ------------------------------------------------------------ one track ahead

    def _current_vid(self, st: PlayerState, loaded: Mapping[str, Mapping[str, Any]]) -> str | None:
        """The videoId of the entry the player is on, told by its URL: an entry can be playing
        before it has become a play (the player may show its URL before its title)."""
        if not st.current:
            return None
        if meta := loaded.get(st.current):
            return meta.get("videoId")
        cur = self.cur
        return cur.get("video_id") if cur and cur["url"] == st.current else None

    def _keep_ahead(self, st: PlayerState, pick_d: dict | None, pick: Pick | None, now: float, gen: int) -> None:
        """Plan the entry ahead from `st`, unless a load is running or finished since `st` was read
        (it would plan against a playlist that has changed)."""
        if self.resolving.is_set() or self.load_gen != gen:
            return
        loaded = self.store.loaded()
        cur_vid = self._current_vid(st, loaded)
        with self.lock:
            failed = dict(self.failed)
        action = plan_ahead(st, pick, loaded, failed, cur_vid, now, self.stale_s)
        if isinstance(action, Load):
            self._start_load(action.pick, pick_d)
        elif isinstance(action, Reresolve):
            self._start_load(action.pick, pick_d, refresh=st.ahead[0])
        elif isinstance(action, Adopt):
            old = loaded[action.url]
            self.store.set_loaded(action.url, {**action.pick.as_dict(), "key": action.pick.key}, old["loaded_at"])
        elif isinstance(action, NeedFallback) and now >= self.fallback_retry_at:
            fc = self.cfg["fallback"]
            exclude = {cur_vid} if cur_vid else set()
            fb = fallback(
                self.store.plays(),
                now,
                exclude,
                failed,
                fc["avoid_recent_h"],
                fc["hour_window"],
                blocked=self.store.blocked(),
                max_artist_per_day=fc.get("max_artist_per_day", 2),
                features=self.store.all_features(),
                max_hf=fc.get("max_hf"),
                max_flat=fc.get("max_flat"),
            )
            if fb:
                self._start_load(fb, pick_d)
            else:
                self.fallback_retry_at = now + 30

    def _start_load(self, pick: Pick, expect: dict | None, refresh: str | None = None) -> None:
        self.resolving.set()
        threading.Thread(target=self._load, args=(pick, expect, refresh), name="load", daemon=True).start()

    def _still_planned(self, pick: Pick, refresh: str | None) -> bool:
        """Whether loading `pick` ahead still holds now that its URL is resolved: the player has not
        started that track meanwhile, and the entry being refreshed (`refresh`, the URL of a stale
        entry ahead) still is the entry ahead. Otherwise the next tick plans again."""
        try:
            st = self.player.state()
        except Exception as e:
            self.log(f"load {pick.key}: dropped, the player cannot be read: {e}")
            return False
        if self._current_vid(st, self.store.loaded()) == pick.video_id:
            return False
        return refresh is None or st.ahead[:1] == (refresh,)

    def _superseded(self, expect: dict | None) -> bool:
        """Whether the agent's pick has been written since it was `expect` (queue writes are told
        apart by revision: the same track queued again is a new write)."""
        return (self.store.pick() or {}).get("rev") != (expect or {}).get("rev")

    def _load(self, pick: Pick, expect: dict | None, refresh: str | None = None) -> None:
        """Resolve and load `pick`, planned while the agent's pick was `expect`. If the agent has
        queued anything since, or the player has moved on so the plan no longer holds, the
        result is dropped and the next tick plans again. The entry's metadata is published before
        the player can start it."""
        try:
            url = self.catalog.resolve(pick.video_id)
            if self._superseded(expect) or not self._still_planned(pick, refresh):
                return
            now = time.time()
            self.store.set_loaded(url, {**pick.as_dict(), "key": pick.key}, now)
            with self.lock:  # this load has not played yet, whatever an earlier load of the URL did
                self.played_urls.pop(url, None)
                if url in self.unseen:
                    self.unseen.remove(url)
            self.player.load_next(url, pick.key)
            self.store.add_event(now, "loaded", {"key": pick.key, "tag": pick.tag})
            if self.analyzer and self.store.features(pick.video_id) is None:
                self.pool.submit(self._analyze_logged, pick.video_id, url)
        except Exception as e:
            with self.lock:  # api_queue replaces the pick under this lock: a superseded load fails quietly
                if self._superseded(expect):
                    self.log(f"load {pick.key}: dropped, the pick changed while it resolved ({type(e).__name__})")
                else:
                    self.failed[pick.video_id] = pick.key
                    self.pending_failures.append((pick.key, f"{type(e).__name__}: {e}"[:300]))
        finally:
            self.load_gen += 1
            self.resolving.clear()

    def _analyze_logged(self, video_id: str, url: str) -> None:
        """Background analysis of a loaded track; failures are logged (and cached by _analyze)."""
        with self.lock:
            if video_id in self.analyzing:
                return
        f = self._analyze(video_id, url)
        if f and "error" in f:
            self.log(f"analyze {video_id}: {f['error']}")

    def _analyze(self, video_id: str, url: str | None = None, retry_error: bool = False) -> dict | None:
        """The track's features, analysed once (a call for a track being analysed waits for that
        run). A failure is cached as {"error": ...}, so loads do not run it again; `retry_error`
        (an explicit analyze) does."""
        if self.analyzer is None:
            return self.store.features(video_id)
        with self.lock:
            f = self.store.features(video_id)
            if f is not None and not (retry_error and "error" in f):
                return f
            running = self.analyzing.get(video_id)
            if running is None:
                done = self.analyzing[video_id] = threading.Event()
        if running is not None:
            running.wait(ANALYZE_TIMEOUT_S + 10)
            return self.store.features(video_id)
        try:
            self._run_analyzer(video_id, url)
        except Exception as e:
            error = f"{type(e).__name__}: {e}"[:300]
            self.store.put_features(video_id, None, error=error, analyzer=self.analyzer.name)
        finally:
            with self.lock:
                del self.analyzing[video_id]
            done.set()
        return self.store.features(video_id)

    def _run_analyzer(self, video_id: str, url: str | None) -> None:
        assert self.analyzer is not None
        url = url or self.catalog.resolve(video_id)
        t0 = time.time()
        out = subprocess.run(
            self.analyzer.argv(video_id, url),
            capture_output=True,
            text=True,
            timeout=ANALYZE_TIMEOUT_S,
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
            self._save_progress(self.cur)

    # ------------------------------------------------------------ commands (run on the tick thread)

    def command(self, name: str, timeout: float = 10.0, **params: Any) -> Any:
        """Run a command on the tick thread. One the tick has not started within `timeout` is
        cancelled, so a caller told it failed can retry without it also running later."""
        c = _Cmd(name, params)
        self.cmds.put(c)
        if not c.done.wait(timeout):
            with c.lock:
                if c.state == "queued":
                    c.state = "cancelled"
                    raise TimeoutError(f"{name} not applied: the daemon was busy for {timeout:g}s; try again")
            if not c.done.wait(timeout):  # it started meanwhile: it is applied, let it finish
                raise TimeoutError(f"{name} was applied but has not finished after {2 * timeout:g}s")
        if c.error:
            raise c.error
        return c.result

    def _apply(self, c: _Cmd, now: float) -> Any:
        name = c.name
        st = self.st
        if name in ("like", "dislike", "say", "skip", "now"):
            # act on the play the player is on now: an entry that started since the last tick
            # becomes the current play first. Without a fresh read the current play is unknown,
            # and so it is while the player is on an entry it has not named yet that we did not
            # load: what needs it is refused (the previous play is used only when the player has
            # stopped), and `say` is kept without a track.
            st = self._reconcile(now)
            if st is None and name != "say":
                raise ValueError(f"{name} not applied: the player cannot be read ({self.player_error})")
            if st is not None and st.current and self.cur is None and name != "say":
                raise ValueError(f"{name} not applied: the player is starting an entry it has not named yet; try again")
        cur = None if name == "say" and st is None else self.cur
        on_cur = bool(cur and st and st.status != "stopped" and st.current == cur["url"])
        pos = st.pos if on_cur and st else (cur["last_pos"] if cur else None)
        self.store.add_event(now, "cmd", {"cmd": name, **c.params, "track": cur and cur["key"]}, cur and cur["id"])
        target = cur
        if name in ("like", "dislike", "say"):
            text = c.params.get("text", "") if name == "say" else None
            ended = name != "say" and not cur
            if ended:  # on the track that just ended (a natural end with nothing ahead, a stop)
                target = self.store.play(self.last_play_id) if self.last_play_id else None
                if target is None:
                    raise ValueError(f"{name}: nothing is playing, and nothing has played since the daemon started")
                pos = target["last_pos"]
            self.store.add_feedback(now, target and target["id"], name, text, pos)
            if ended:
                self._refreeze_feedback(target["id"])
            skip = bool(c.params.get("skip")) and not ended
            fb = Feedback(name, text or "", skip, target and target["key"], pos, target and target["id"])
            with self.lock:
                self.pending_feedback.append(fb)
        skipped = None
        if name == "now" and self._is_current(c.params.get("video_id")):
            skipped = False  # the pick `now` was asked for started meanwhile: nothing to skip
        elif name in ("skip", "now") or (name == "dislike" and c.params.get("skip") and target is cur):
            skipped = True
            if cur and on_cur:
                self.ended_by = (cur["id"], SKIP_ENDS[name])
            if cur and on_cur and st and not st.ahead:  # nothing to skip to yet: hold it
                self.pending_skip = cur["id"]
            else:
                self.player.skip()
        elif name == "pause":
            self.player.toggle_pause()
        elif name == "vol":
            self.player.add_volume(int(c.params.get("delta", 5)))
        elif name == "mark":
            self.store.add_event(now, "mark", {"text": c.params["text"]})
        out = {"ok": True, "track": target and target["key"]}
        if skipped is not None:
            out["skipped"] = skipped
        return out

    def _refreeze_feedback(self, play_id: int) -> None:
        """Feedback given after a play ended joins its frozen summary, and the summary waiting for
        the next track wake when it is that play's."""
        fb = self.store.feedback_for(play_id)
        if (row := self.store.play(play_id)) and row["summary"]:
            self.store.update_play(play_id, summary={**json.loads(row["summary"]), "feedback": fb})
        if self.last_summary is not None and play_id == self.last_play_id:
            self.last_summary["feedback"] = fb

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
            "ack": self.api_ack,
            "notes": self.api_notes,
            "import": self.api_import,
            "block": self.api_block,
            "slate": self.api_slate,
            "requests": self.api_requests,
        }

    def _played_at(self) -> dict[str, str]:
        since = time.time() - float(self.cfg["queue"]["played_marker_h"]) * 3600
        return {v: time.strftime("%H:%M", time.localtime(t)) for v, t in self.store.played_since(since).items()}

    def _hits(self, tracks: list[Track], chosen: int | None = None) -> list[dict]:
        played = self._played_at()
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

    def _find(self, query: str, pick: int) -> tuple[Track, list[dict], int, bool]:
        """The track a query names, all hits, the chosen hit's index, and whether the query was a
        videoId. An 11-character query is tried as a videoId first; when no song has that id (a
        one-word query such as "Soundgarden"), it is searched like any other query."""
        if is_video_id(query) and (t := self.catalog.lookup(query)) is not None:
            return t, self._hits([t], 0), 0, True
        hits = self.catalog.search(query, 5)
        if not hits:
            raise LookupError(f"no songs found for {query!r}")
        if not 0 <= pick < len(hits):
            raise ValueError(f"pick {pick} out of range (0-{len(hits) - 1})")
        return hits[pick], self._hits(hits, pick), pick, False

    def api_search(self, query: str, limit: int = 5) -> dict:
        return {"hits": self._hits(self.catalog.search(query, limit))}

    def api_queue(self, query: str, pick: int = 0, tag: str = "", why: str = "", after: bool = False) -> dict:
        """Make a song the next track (or append to the explicit request FIFO when `after` is true
        and a pick is already queued): an 11-character videoId is looked up and queued as is; a
        search query queues hit `pick`, only when the query names one of its artists."""
        t, hits, _, by_id = self._find(query, pick)
        if not by_id and not artist_ok(query, t):
            return {
                "queued": None,
                "hits": hits,
                "refused": f"not queued: pick {pick}'s artist isn't in {query!r}; put the artist in the query "
                "or choose another pick",
            }
        p = Pick.from_track(t, tag, why)
        with self.lock:  # with the failed set, so a load of the previous pick failing now cannot mark this one
            self.failed.pop(p.video_id, None)
            if after and self.store.pick() is not None:
                queued = self.store.push_request(p.as_dict())
                reqs = self.store.requests()
                queued_after = True
            else:
                queued = self.store.set_pick(p.as_dict())
                reqs = self.store.requests()
                queued_after = False
        self.store.add_event(time.time(), "request" if queued_after else "queue", queued)
        return {"queued": queued, "hits": hits, "after": queued_after, "requests": reqs}

    def api_requests(self, clear: bool = False) -> dict:
        if clear:
            removed = self.store.clear_requests()
            return {"requests": [], "cleared": removed}
        return {"requests": self.store.requests(), "cleared": 0}

    def api_similar(self, query: str, pick: int = 0) -> dict:
        t, hits, i, _ = self._find(query, pick)
        return {"seed": hits[i], "radio": self._hits(self.catalog.radio(t.video_id, 25))}

    def api_analyze(self, query: str, pick: int = 0) -> dict:
        if self.analyzer is None:
            raise ValueError("no analyzer configured or available")
        t, hits, i, _ = self._find(query, pick)
        f = self._analyze(t.video_id, retry_error=True)
        return {"track": hits[i], "features": f, "text": self._describe(f)}

    def api_history(self, n: int = 10) -> dict:
        plays = self.store.plays(limit=n)
        fields = ("id", "start", "title", "artist", "tag", "why", "length", "heard", "ended", "feedback", "kpm")
        return {"plays": [{k: s.get(k) for k in fields} | {"line": summ.fmt_summary(s, self._describe)} for s in plays]}

    def api_feedback(self, kind: str, text: str = "", skip: bool = False) -> Any:
        if kind not in ("like", "dislike", "say"):
            raise ValueError("kind must be like, dislike or say")
        if kind == "say" and not text:
            raise ValueError("say needs text")
        return self.command(kind, **({"text": text} if kind == "say" else {"skip": skip} if kind == "dislike" else {}))

    def api_skip(self, by: str = "listener") -> Any:
        """The listener's skip moves on at once. The agent's (`now`) plays the agent's latest pick:
        it waits for that pick to be loaded next, and does not skip when it fails to load, or once
        it has started playing."""
        if by == "listener":
            return self.command("skip")
        p, playing = self._await_pick()
        if playing:
            return {"ok": True, "track": self.cur and self.cur["key"], "skipped": False}
        return self.command("now", video_id=p.video_id if p else None)

    def _await_pick(self, timeout: float = NOW_WAIT_S) -> tuple[Pick | None, bool]:
        """Wait until the agent's pick is the entry ahead (pick, False) or already playing (pick,
        True); (None, False) when there is no pick."""
        deadline = time.monotonic() + timeout
        p = None
        while (q := self.store.pick()) is not None:
            p = Pick.from_dict(q)
            with self.lock:
                failed = p.video_id in self.failed
            if failed:
                raise LookupError(f"not skipping: {p.key} could not be loaded; queue something else")
            if self._is_current(p.video_id):
                return p, True
            st, loaded = self.st, self.store.loaded()
            if st and st.current and st.ahead and loaded.get(st.ahead[0], {}).get("videoId") == p.video_id:
                return p, False
            if time.monotonic() > deadline:
                raise TimeoutError(f"not skipping: {p.key} is still loading after {timeout:.0f}s")
            time.sleep(min(self.tick_s, 0.25))
        # no pick (left): there was none, or it started meanwhile (an idle player starts it at once)
        return p, p is not None and self._is_current(p.video_id)

    def api_status(self, n: int = 3) -> dict:
        st, cur = self.st, self.cur
        loaded = self.store.loaded()
        last_input = self.live.get("last_input")
        lb = self.store.last_bucket()
        with self.lock:
            failed = sorted(self.failed.values())
        volume = None
        if self.player_ok:
            with contextlib.suppress(Exception):  # it went away since the last tick
                volume = self.player.get_volume()
        return {
            "t": time.time(),
            "player": st and {"status": st.status, "key": st.title, "pos": st.pos, "length": st.length},
            "player_ok": self.player_ok,
            "upcoming": [loaded.get(u, {}).get("key", "?") for u in st.ahead] if st else [],
            "pick": self.store.pick(),
            "requests": self.store.requests(),
            "play": cur
            and {
                **{k: v for k, v in cur.items() if k != "url"},
                "features": self.store.features(cur["video_id"]),
                "feedback": self.store.feedback_for(cur["id"]),
            },
            "volume": volume,
            "last_key": self.last_key,
            "camera_ok": self.live.get("camera_ok"),
            "present": self.live.get("present"),
            "live": {k: v for k, v in self.live.items() if "." in k},  # exec sensors' discarded fields
            "last_input_s_ago": round(time.time() - last_input) if last_input else None,
            "last_bucket": lb and {"t": lb["t"], "dur": lb["dur"], "playing": bool(lb["playing"]), **lb["data"]},
            "failed": failed,
            "recent": self.api_history(n)["plays"] if n else [],
        }

    def _learner(self) -> Learner:
        if self.learner is None:
            raise ValueError("no learner configured")
        return self.learner

    def _at_desk_now(self, now: float) -> bool:
        last_input = self.live.get("last_input")
        recent_input = last_input is not None and now - float(last_input) <= 120.0
        return bool((self.live.get("camera_ok") and self.live.get("present")) or recent_input)

    def _history_data(self) -> tuple[list[dict[str, Any]], sessmod.SessionGraph | None]:
        sc = self.cfg.get("slate", {})
        path = str(sc.get("history") or "").strip()
        if not path:
            return [], None
        p = Path(path).expanduser()
        if not p.is_file():
            return [], None
        mtime = p.stat().st_mtime
        if self._history_cache and self._history_cache[0] == str(p) and self._history_cache[1] == mtime:
            return self._history_cache[2], self._history_cache[3]
        cuts = slatemod.load_history_cuts(p, min_plays=int(sc.get("min_plays", 4)))
        graph = sessmod.SessionGraph.from_jsonl(p)
        self._history_cache = (str(p), mtime, cuts, graph)
        return cuts, graph

    def _build_slate(self, n: int | None = None, strict_texture: bool = True, now: float | None = None) -> dict:
        from agentdj.learners.bandit import BanditLearner, daypart
        from agentdj.learners.contextual import ContextualBandit, history_count_map

        now = time.time() if now is None else now
        sc = self.cfg.get("slate", {})
        exclude = {self.cur["video_id"]} if self.cur and self.cur.get("video_id") else set()
        if p := self.store.pick():
            exclude.add(p["videoId"])
        for req in self.store.requests():
            exclude.add(req["videoId"])
        bandit = self.learner if isinstance(self.learner, BanditLearner) else None
        plays = self.store.plays()
        feats = self.store.all_features()
        cuts, graph = self._history_data()
        kpm_after = bandit.kpm_valid_after if bandit is not None else 0.0
        contextual = ContextualBandit.fit(
            plays,
            feats,
            now,
            kpm_valid_after=kpm_after,
            history_counts=history_count_map(cuts),
        )
        return slatemod.build_slate(
            plays,
            feats,
            self.store.all_tracks(),
            now=now,
            blocked=self.store.blocked(),
            exclude=exclude,
            history_cuts=cuts,
            session_graph=graph,
            contextual=contextual,
            learner=bandit,
            context=(daypart(now), self._at_desk_now(now)),
            n=int(n if n is not None else sc.get("n", 6)),
            avoid_recent_h=float(self.cfg["queue"]["played_marker_h"]),
            max_artist_per_day=int(sc.get("max_artist_per_day", 2)),
            max_hf=sc.get("max_hf") if strict_texture else None,
            max_flat=sc.get("max_flat") if strict_texture else None,
        )

    def api_slate(self, n: int | None = None, raw: bool = False) -> dict:
        return self._build_slate(n=n, strict_texture=not raw)

    def api_lanes(self) -> dict:
        from agentdj.learners.bandit import daypart

        now = time.time()
        return self._learner().lanes(
            self.store.plays(), self.store.all_features(), (daypart(now), self._at_desk_now(now)), now
        )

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
        `consumer`, the cursor is the one kept in the store under that name (first use: start now);
        it moves only when the consumer acks the returned cursor, after it has the wakes."""
        if consumer:
            after = self.store.cursor(consumer)
            if after is None:
                after = self.store.last_wake_id()
                self.store.set_cursor(consumer, after)
        if after is None:
            after = self.store.last_wake_id()
        deadline = time.monotonic() + max(0.0, min(float(block_s), WAIT_MAX_S))
        with self.wake_cond:
            while not (wakes := self.store.wakes_after(after)):
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                self.wake_cond.wait(left)
        return {"wakes": wakes, "cursor": wakes[-1]["id"] if wakes else after}

    def api_ack(self, consumer: str, cursor: int) -> dict:
        """The consumer has the wakes up to `cursor`; its stored cursor only moves forward."""
        self.store.set_cursor(consumer, int(cursor))
        return {"cursor": self.store.cursor(consumer)}

    def api_notes(self) -> dict:
        p = Path(self.cfg["daemon"]["notes"])
        return {"path": str(p), "text": p.read_text() if p.exists() else ""}

    def api_block(self, artist: str = "", remove: bool = False) -> dict:
        """Block an artist (or with `remove`, unblock one): a blocked artist's tracks are never a
        fallback pick, alone or with others. Without an artist, only lists the blocked ones."""
        changed = None
        if artist.strip():
            if remove:
                changed = self.store.unblock(artist)
            else:
                changed = artist.strip().casefold() not in self.store.blocked()
                self.store.block(artist, time.time())
        return {"changed": changed, "blocked": list(self.store.blocked().values())}

    def api_import(self, path: str) -> dict:
        from agentdj.importer import import_dir

        return import_dir(self.store, Path(path).expanduser(), log=self.log)


def main(cfg: Mapping[str, Any] | None = None) -> None:
    d = Daemon.from_config(cfg or cfgmod.load())
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))  # supervisors stop with SIGTERM: run stop() too
    try:
        d.start()  # stops what it started when it fails
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass
    finally:
        d.stop()
        d.store.close()
