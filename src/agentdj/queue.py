"""Keeping exactly one track ahead: what to load next, the fallback pool, and the queue guards.

Everything here is pure; the daemon executes the returned actions.
"""

from __future__ import annotations

import random
import re
import time
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any

from agentdj.plugins import PlayerState, Track, artist_keys, track_key

VIDEO_ID = re.compile(r"[\w-]{11}")


def is_video_id(s: str) -> bool:
    return bool(VIDEO_ID.fullmatch(s))


# words too common to identify an artist by
STOPWORDS = {
    "the",
    "and",
    "feat",
    "ft",
    "of",
    "in",
    "on",
    "to",
    "a",
    "an",
    "my",
    "me",
    "it",
    "is",
    "be",
    "by",
    "we",
    "no",
}


def _words(s: str) -> set[str]:
    s = re.sub(r"(?<=\w)[.'’](?=\w)", "", s.lower())  # dotted or apostrophe'd names: F.O.O.L -> fool, Guns N' -> guns
    return {w for w in re.findall(r"\w{2,}", s) if w not in STOPWORDS}


def artist_ok(query: str, track: Track) -> bool:
    """Artist guard: a search hit is only queued when the query names one of its artists (a word of
    two or more letters or digits in common, any script, stopwords aside), so a vague query can't
    queue a random cover."""
    return bool(_words(query) & _words(" ".join(track.artists)))


@dataclass(frozen=True)
class Pick:
    video_id: str
    title: str
    artist: str
    length: float | None = None
    tag: str = ""
    why: str = ""
    queued_at: float = 0.0
    rev: int = 0  # the queue write that made it the pick (0: never queued, e.g. a fallback)

    @property
    def key(self) -> str:
        return track_key(self.title, self.artist)

    def as_dict(self) -> dict[str, Any]:
        return {
            "videoId": self.video_id,
            "title": self.title,
            "artist": self.artist,
            "length": self.length,
            "tag": self.tag,
            "why": self.why,
            "queued_at": self.queued_at,
            "rev": self.rev,
        }

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> Pick:
        return cls(
            d["videoId"],
            d["title"],
            d["artist"],
            d.get("length"),
            d.get("tag") or "",
            d.get("why") or "",
            d.get("queued_at") or 0.0,
            d.get("rev") or 0,
        )

    @classmethod
    def from_track(cls, t: Track, tag: str = "", why: str = "", now: float | None = None) -> Pick:
        return cls(t.video_id, t.title, t.artist, t.length, tag, why, round(now or time.time()))


# -------------------------------------------------------------- actions


@dataclass(frozen=True)
class Load:
    pick: Pick


@dataclass(frozen=True)
class Reresolve:
    pick: Pick  # the entry ahead, whose stream URL is about to expire


@dataclass(frozen=True)
class Adopt:
    url: str  # the entry ahead already is the agent's pick, loaded under other metadata: relabel it
    pick: Pick


@dataclass(frozen=True)
class NeedFallback:
    pass


Action = Load | Reresolve | Adopt | NeedFallback


def plan_ahead(
    st: PlayerState,
    pick: Pick | None,
    loaded: Mapping[str, Mapping[str, Any]],
    failed: Collection[str],
    current: str | None,
    now: float,
    stale_s: float = 4 * 3600,
) -> Action | None:
    """Exactly one track after the current one: the agent's latest pick or, while there is none, a
    fallback, so a skip never lands on silence.

    Tracks are told apart by videoId (two recordings may share title and artist). `loaded` maps
    player URLs to the pick they were loaded for (plus "loaded_at"); `failed` holds videoIds that
    could not be loaded; `current` is the videoId of the play under way. The pick comes first:
    loading it replaces whatever is ahead. A stream URL older than stale_s is resolved once more;
    when that fails (its videoId joins `failed`), the entry counts as nothing ahead."""
    ahead = st.ahead if st.current else ()  # an idle player keeps finished entries; nothing is ahead
    nxt = loaded.get(ahead[0]) if ahead else None
    stale = nxt is not None and now - nxt.get("loaded_at", 0) > stale_s
    if stale and nxt.get("videoId") in failed:
        ahead, nxt, stale = (), None, False
    upcoming = [loaded.get(u, {}).get("videoId") for u in ahead]
    v = pick.video_id if pick else None
    if pick and v not in failed and v != current:
        if upcoming != [v]:
            return Load(pick)
        if stale:
            return Reresolve(pick)
        if nxt and any(nxt.get(k) != val for k, val in pick.as_dict().items()):
            return Adopt(ahead[0], pick)  # a fallback, or the pick queued again with another tag or reason
        return None
    if stale:
        return Reresolve(Pick.from_dict(nxt))
    if not upcoming:
        return NeedFallback()
    return None


def fallback(
    plays: list[Mapping[str, Any]],
    now: float,
    exclude: Collection[str] = (),
    failed: Collection[str] = (),  # videoIds
    avoid_recent_h: float = 6.0,
    hour_window: int = 3,
    rng: random.Random | None = None,
    blocked: Collection[str] = (),  # case-folded artist names (Store.blocked)
) -> Pick | None:
    """A track that went well before: liked, called a banger, or heard through at the desk with
    good focus or a smile. Never one ever skipped or disliked, nothing by a blocked artist (alone
    or with others), nothing from the last avoid_recent_h, preferably one first played within
    hour_window hours of this time of day."""
    rng = rng or random.Random()
    blocked = set(blocked)
    bad = {
        t["videoId"]
        for t in plays
        if "dislike" in (t.get("feedback") or [])
        or t.get("ended") in ("user_skip", "dislike_skip")
        or (blocked and artist_keys(t.get("artist") or "") & blocked)
    }
    recent = {t["videoId"] for t in plays if t["start"] > now - avoid_recent_h * 3600}
    skip = bad | recent | set(exclude)

    def good(t: Mapping[str, Any]) -> bool:
        fb = t.get("feedback") or []
        focused = (t.get("kpm") or 0) >= 60 or (t.get("smile") or 0) >= 0.04
        through = (t.get("heard_frac") or 0) >= 0.85 and t.get("ended") == "natural" and (t.get("face") or 0) >= 0.5
        return "like" in fb or any("banger" in f for f in fb) or (through and focused)

    pool = {
        t["videoId"]: t
        for t in plays
        if t.get("videoId") and t["videoId"] not in skip and t["videoId"] not in failed and good(t)
    }
    if not pool:
        return None
    hour = time.localtime(now).tm_hour
    near = [t for t in pool.values() if abs((time.localtime(t["start"]).tm_hour - hour + 12) % 24 - 12) <= hour_window]
    t = rng.choice(near or list(pool.values()))
    return Pick(
        t["videoId"],
        t["title"],
        t["artist"],
        t.get("length"),
        "fallback",
        "nothing queued ahead: auto-picked from tracks that went well",
        round(now),
    )
