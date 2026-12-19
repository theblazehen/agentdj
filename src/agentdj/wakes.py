"""Wake engine: every wake rule in one place, as a pure function of (previous state, new tick).

The daemon builds a Tick each second from the player, the current play, sensor polls and the
commands it just applied; `step` returns the next state and the wakes to store and deliver.
Thresholds come from the `[wakes]` config table.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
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


@dataclass(frozen=True)
class Presence:
    camera_ok: bool
    present: bool
    absent_since: float | None


@dataclass(frozen=True)
class Feedback:
    kind: str  # like | dislike | say
    text: str = ""
    skip: bool = False


@dataclass(frozen=True)
class Tick:
    now: float
    player_ok: bool = True
    player_error: str = ""
    status: Status | None = None
    pos: float = 0.0
    play: PlayView | None = None
    new_play: NewPlay | None = None
    has_next: bool = False
    presence: Presence | None = None
    feedback: tuple[Feedback, ...] = ()
    load_failures: tuple[tuple[str, str], ...] = ()  # (track key, error)
    candidates: tuple[Candidate, ...] = ()
    early: Callable[[], EarlyRead] | None = None  # called only when the early read fires


@dataclass(frozen=True)
class WakeState:
    play_id: int | None = None
    flags: frozenset[str] = frozenset()
    paused_since: float | None = None
    candidate_at: Mapping[str, float] = field(default_factory=dict)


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

    where = f"{p.key} at {mmss(tick.pos)}" if p else "nothing playing"
    for f in tick.feedback:
        if f.kind == "say":
            out.append(Wake("feedback", f'you said: "{f.text}" (during {where})'))
        elif f.kind in ("like", "dislike") and p:
            how = "dislike + skip" if f.kind == "dislike" and f.skip else f.kind
            out.append(Wake("feedback", f"you: {how} on {p.key} at {mmss(tick.pos)}"))

    if not tick.player_ok:
        once(NO_PLAYER, NO_PLAYER, f"player unavailable: {tick.player_error}")
        return replace(state, flags=frozenset(flags)), out
    flags.discard(NO_PLAYER)

    playing = tick.status == "playing"
    for c in tick.candidates:
        gap = cfg.candidate_gap_s.get(c.kind, c.gap_s)
        if playing and now - candidate_at.get(c.kind, float("-inf")) > gap:
            candidate_at[c.kind] = now
            out.append(Wake(c.kind, c.text))
        else:  # paused music: nothing to react to
            out.append(Wake(c.kind, c.text, notify=False))

    play_id = p.id if p else None
    if play_id != state.play_id:
        flags = {f for f in flags if not f.startswith("track:")}
        paused_since = None
    if tick.new_play:
        if tick.new_play.resumed:
            flags.add(EARLY)  # resumed mid-track: no early read
        else:
            out.append(Wake("track", tick.new_play.text))

    if p is None:
        if tick.status == "stopped" and not tick.has_next:
            once(STOPPED, STOPPED, "nothing playing and nothing queued.")
    elif playing:
        paused_since = None
        flags -= {STOPPED, PAUSED}
        early_at = min(cfg.early_s, p.length / 3 or cfg.early_s)
        if tick.pos >= early_at and p.buckets and EARLY not in flags and tick.early:
            flags.add(EARLY)
            read = tick.early()
            notify = p.tag.startswith(cfg.early_tags) and read.at_desk
            out.append(Wake("early", f"{mmss(tick.pos)} into the track: {read.text}", notify=notify))
        left = p.length - tick.pos if p.length else None
        if left is not None and left < cfg.queue_empty_s and not tick.has_next:
            once(QUEUE_EMPTY, "queue_empty", f"{mmss(left)} left of {p.key} and nothing queued!")
    elif tick.status == "stopped":
        if not tick.has_next:
            once(STOPPED, STOPPED, f"playback stopped after {p.key}; nothing queued.")
    else:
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
