"""Wake engine: every wake rule in one place, as a pure function of (previous state, new tick).

The daemon builds a Tick each second from the player, the current play, sensor polls and the
commands it just applied; `step` returns the next state and the wakes to store and deliver.
Thresholds come from the `[wakes]` config table. The one input that costs a query, the early
read, is computed by the daemon only when `early_due` says so, and passed in.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Any

from agentdj.plugins import Candidate, Status

# per-play flags start with "track:" and reset when the play changes
EARLY, QUEUE_EMPTY, PAUSED = "track:early", "track:queue_empty", "track:paused"
STOPPED, NO_PLAYER, AWAY = "stopped", "no_player", "away"


def mmss(s: float | None) -> str:
    return "?" if not s else f"{int(s // 60)}:{int(s % 60):02d}"


@dataclass(frozen=True)
class WakeConfig:
    early_s: float = 60.0
    early_tags: tuple[str, ...] = ("probe", "explore")
    queue_empty_s: float = 40.0
    paused_s: float = 90.0
    away_s: float = 180.0
    candidate_gap_s: Mapping[str, float] = field(default_factory=dict)

    @classmethod
    def from_config(cls, c: Mapping[str, Any]) -> WakeConfig:
        return cls(
            early_s=float(c.get("early_s", 60)),
            early_tags=tuple(c.get("early_tags", ("probe", "explore"))),
            queue_empty_s=float(c.get("queue_empty_s", 40)),
            paused_s=float(c.get("paused_s", 90)),
            away_s=float(c.get("away_s", 180)),
            candidate_gap_s=dict(c.get("candidate_gap_s", {})),
        )


@dataclass(frozen=True)
class Wake:
    kind: str
    text: str
    notify: bool = True
    extra: str = ""  # sensor text appended on delivery; stored only for [retention] sensor_text_h
    play_id: int | None = None  # the play it is about, when that is not the current one


@dataclass(frozen=True)
class EarlyRead:
    text: str  # the summary so far
    at_desk: bool  # face seen, or keys / clicks during the play


@dataclass(frozen=True)
class PlayView:
    id: int
    key: str
    length: float
    heard: float
    tag: str
    buckets: int  # buckets recorded during this play


@dataclass(frozen=True)
class NewPlay:
    """Set on the tick a play starts."""

    resumed: bool  # first play seen since the daemon started: nothing new for the agent
    text: str = ""  # the rendered track wake ("now: ... || prev: ...")
    extra: str = ""  # sensor context lines (" || room ...")


@dataclass(frozen=True)
class Presence:
    camera_ok: bool
    present: bool
    absent_since: float | None


@dataclass(frozen=True)
class Feedback:
    """Feedback as the command ran: the track and position it was given on, which a skip in the
    same command must not change."""

    kind: str  # like | dislike | say
    text: str = ""
    skip: bool = False
    key: str | None = None
    pos: float | None = None
    play_id: int | None = None


@dataclass(frozen=True)
class Tick:
    now: float
    player_ok: bool = True
    player_error: str = ""
    status: Status | None = None
    pos: float = 0.0
    play: PlayView | None = None
    new_play: NewPlay | None = None
    last_key: str | None = None  # the play that ended last, for the stopped wake
    has_next: bool = False
    presence: Presence | None = None
    feedback: tuple[Feedback, ...] = ()
    load_failures: tuple[tuple[str, str], ...] = ()  # (track key, error)
    candidates: tuple[Candidate, ...] = ()
    early: EarlyRead | None = None  # set by the daemon when early_due() holds


@dataclass(frozen=True)
class WakeState:
    play_id: int | None = None
    flags: frozenset[str] = frozenset()
    paused_since: float | None = None
    candidate_at: Mapping[str, float] = field(default_factory=dict)


def early_due(state: WakeState, tick: Tick, cfg: WakeConfig) -> bool:
    """Whether this tick fires the early read (once per play, a minute or a third of the track in,
    once the play has a bucket; never for a play resumed after a daemon restart)."""
    p = tick.play
    if not tick.player_ok or p is None or tick.status != "playing" or not p.buckets:
        return False
    if tick.new_play is not None and tick.new_play.resumed:
        return False
    if p.id == state.play_id and EARLY in state.flags:
        return False
    return tick.pos >= min(cfg.early_s, p.length / 3 or cfg.early_s)


def step(state: WakeState, tick: Tick, cfg: WakeConfig) -> tuple[WakeState, list[Wake]]:
    out: list[Wake] = []
    flags = set(state.flags)
    paused_since = state.paused_since
    candidate_at = dict(state.candidate_at)
    now, p = tick.now, tick.play

    def once(flag: str, kind: str, text: str) -> None:
        if flag not in flags:
            flags.add(flag)
            out.append(Wake(kind, text))

    for k, err in tick.load_failures:
        out.append(Wake("load_failed", f"couldn't load {k}: {err}. Queue something else."))

    for f in tick.feedback:
        where = f"{f.key} at {mmss(f.pos)}" if f.key else "nothing playing"
        if f.kind == "say":
            out.append(Wake("feedback", f'you said: "{f.text}" (during {where})', play_id=f.play_id))
        elif f.kind in ("like", "dislike") and f.key:
            how = "dislike + skip" if f.kind == "dislike" and f.skip else f.kind
            out.append(Wake("feedback", f"you: {how} on {where}", play_id=f.play_id))

    playing = tick.player_ok and tick.status == "playing"
    for c in tick.candidates:
        gap = cfg.candidate_gap_s.get(c.kind, c.gap_s)
        notify = playing and now - candidate_at.get(c.kind, float("-inf")) > gap
        if notify:
            candidate_at[c.kind] = now
        # paused music or no player: nothing to react to, only noted
        out.append(Wake(c.kind, c.text, notify, extra=f": {c.detail}" if c.detail else ""))

    if not tick.player_ok:
        once(NO_PLAYER, NO_PLAYER, f"player unavailable: {tick.player_error}")
        return replace(state, flags=frozenset(flags), candidate_at=candidate_at), out
    flags.discard(NO_PLAYER)

    early = tick.early if tick.early is not None and early_due(state, tick, cfg) else None
    play_id = p.id if p else None
    if play_id != state.play_id:
        flags = {f for f in flags if not f.startswith("track:")}
        paused_since = None
    if tick.new_play:
        if tick.new_play.resumed:
            flags.add(EARLY)  # resumed mid-track: no early read
        else:
            out.append(Wake("track", tick.new_play.text, extra=tick.new_play.extra))

    if tick.status == "stopped":
        if not tick.has_next:
            last = p.key if p else tick.last_key
            text = f"playback stopped after {last}; nothing queued." if last else "nothing playing and nothing queued."
            once(STOPPED, STOPPED, text)
    elif playing:
        paused_since = None
        flags -= {STOPPED, PAUSED}
        if p:
            if early:
                flags.add(EARLY)
                notify = p.tag.startswith(cfg.early_tags) and early.at_desk
                out.append(Wake("early", f"{mmss(tick.pos)} into the track: {early.text}", notify=notify))
            left = p.length - tick.pos if p.length else None
            if left is not None and left < cfg.queue_empty_s and not tick.has_next:
                once(QUEUE_EMPTY, "queue_empty", f"{mmss(left)} left of {p.key} and nothing queued!")
    elif p:  # paused
        paused_since = now if paused_since is None else paused_since
        if now - paused_since > cfg.paused_s:
            once(PAUSED, "paused", f"paused for {mmss(now - paused_since)}, {mmss(p.heard)} into {p.key}.")

    pr = tick.presence
    if pr and pr.camera_ok:
        if pr.absent_since is not None and not pr.present and now - pr.absent_since > cfg.away_s:
            if not playing:  # paused music: away/back changes no pick
                flags.add(AWAY)
            else:
                once(AWAY, "away", f"no face for {int(now - pr.absent_since)}s; music is {tick.status}.")
        elif pr.present and AWAY in flags:
            flags.discard(AWAY)
            if playing:
                out.append(Wake("back", "you're back at the desk."))

    return WakeState(play_id, frozenset(flags), paused_since, candidate_at), out
