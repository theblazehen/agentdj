"""Plugin contracts and the shared value types they exchange with the daemon.

Plugins are found through entry points, one group per kind (see GROUPS), and constructed with their
TOML table: ``cls(config)``.
"""

from __future__ import annotations

import re
import threading
import time
from collections import defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from importlib.metadata import entry_points
from typing import Any, Literal, Protocol, runtime_checkable

Retention = Literal["raw", "aggregated", "discarded"]
EndReason = Literal["natural", "skip", "error"]
Reliability = Literal["exact", "heuristic"]
Status = Literal["playing", "paused", "stopped"]

GROUPS = {
    "sensor": "agentdj.sensors",
    "player": "agentdj.players",
    "catalog": "agentdj.catalogs",
    "analyzer": "agentdj.analyzers",
    "learner": "agentdj.learners",
}

# a sensor field's name: also how the store addresses it inside a bucket's JSON
FIELD_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")


def load_plugin(kind: str, name: str) -> type:
    """The class registered as `name` in the entry point group for `kind`."""
    eps = entry_points(group=GROUPS[kind])
    for ep in eps:
        if ep.name == name:
            return ep.load()
    raise LookupError(f"no {kind} plugin named {name!r} (known: {sorted(ep.name for ep in eps)})")


def plugin_names(kind: str) -> list[str]:
    return sorted(ep.name for ep in entry_points(group=GROUPS[kind]))


# ---------------------------------------------------------------- tracks


@dataclass(frozen=True)
class Track:
    video_id: str
    title: str
    artists: tuple[str, ...]
    length: float | None = None  # seconds

    @property
    def artist(self) -> str:
        return ", ".join(self.artists)

    @property
    def key(self) -> str:
        return track_key(self.title, self.artist)


def track_key(title: str, artist: str) -> str:
    return f"{title} — {artist}"


def artist_keys(artist: str) -> set[str]:
    """The artists of a comma-joined artist string as blocked artists are compared: each name
    stripped and case-folded."""
    return {k for a in artist.split(",") if (k := a.strip().casefold())}


# ---------------------------------------------------------------- sensors


@dataclass(frozen=True)
class Candidate:
    """A wake a sensor wants to raise. Delivered only while music plays, at most once per gap_s per
    kind; otherwise it is stored without notifying. `text` is kept with the wake; `detail` (for
    example what was overheard) is delivered too but kept only for [retention] sensor_text_h."""

    kind: str
    text: str
    gap_s: float = 600.0
    detail: str = ""


@dataclass
class Poll:
    live: dict[str, Any] = field(default_factory=dict)  # memory only
    candidates: list[Candidate] = field(default_factory=list)
    context: str | None = None  # one line for the track wake; kept like Candidate.detail


class Bus:
    """In-process publish/subscribe between sensors (keys, clicks, camera frames). Nothing that
    goes over the bus is stored. A subscriber that raises is logged (once per subscriber and
    error type) and does not stop the publisher or the other subscribers."""

    def __init__(self, log: Callable[[str], None] = lambda m: None) -> None:
        self._subs: dict[str, list[Callable[..., None]]] = defaultdict(list)
        self._lock = threading.Lock()
        self._log = log
        self._failed: set[tuple[int, type]] = set()

    def subscribe(self, topic: str, fn: Callable[..., None]) -> None:
        with self._lock:
            self._subs[topic].append(fn)

    def publish(self, topic: str, *args: Any) -> None:
        with self._lock:
            subs = list(self._subs.get(topic, ()))
        for fn in subs:
            try:
                fn(*args)
            except Exception as e:
                if (id(fn), type(e)) not in self._failed:
                    self._failed.add((id(fn), type(e)))
                    self._log(f"bus {topic}: subscriber {getattr(fn, '__qualname__', fn)}: {type(e).__name__}: {e}")


class TypingTap:
    """Characters typed, held in memory only until the typing sensor takes them (once a minute).
    It keeps nothing until a consumer opens it and nothing once it is closed again; whatever the
    consumer does, characters older than max_age_s since the last take are dropped, and it holds
    at most LIMIT characters."""

    LIMIT = 20000

    def __init__(self) -> None:
        self._chars: list[str] = []
        self._lock = threading.Lock()
        self._since = time.monotonic()
        self.max_age_s = 90.0
        self.active = False

    def open(self, max_age_s: float = 90.0) -> None:
        with self._lock:
            self._chars, self._since, self.max_age_s, self.active = [], time.monotonic(), max_age_s, True

    def close(self) -> None:
        with self._lock:
            self._chars, self.active = [], False

    def _expire(self, now: float) -> None:
        if now - self._since > self.max_age_s:
            self._chars, self._since = [], now

    def put(self, ch: str) -> None:
        with self._lock:
            if not self.active:
                return
            self._expire(time.monotonic())
            if len(self._chars) < self.LIMIT:
                self._chars.append(ch)

    def backspace(self) -> None:
        with self._lock:
            if self._chars:
                self._chars.pop()

    def take(self) -> str:
        with self._lock:
            now = time.monotonic()
            self._expire(now)
            text, self._chars, self._since = "".join(self._chars), [], now
        return text


@dataclass
class SensorContext:
    bus: Bus
    typing: TypingTap
    record: Callable[[str, dict], None]  # derived rows: "typed", "calib.<name>"
    calib: Callable[[str, int], list[dict]]  # stored calibration samples, newest last
    log: Callable[[str], None]
    # register (sensor, {field: retention}) with the store, for sensors that learn their fields
    # after start (exec sensors, from their hello); raises ValueError for a field another owns
    declare: Callable[[str, Mapping[str, Retention]], None]


@runtime_checkable
class Sensor(Protocol):
    name: str
    retention: Mapping[str, Retention]

    def start(self, ctx: SensorContext) -> None: ...
    def stop(self) -> None: ...
    def take(self) -> dict[str, Any]: ...
    def poll(self, now: float) -> Poll: ...


class BaseSensor:
    """Defaults for sensors that run one background thread and need no per-tick poll."""

    name = "base"
    retention: Mapping[str, Retention] = {}

    def __init__(self, config: Mapping[str, Any] | None = None) -> None:
        self.config = dict(config or {})
        self.lock = threading.Lock()
        self.stopping = threading.Event()
        self.ctx: SensorContext | None = None
        self._thread: threading.Thread | None = None

    def start(self, ctx: SensorContext) -> None:
        self.ctx = ctx
        self._thread = threading.Thread(target=self._run_guarded, name=f"sensor-{self.name}", daemon=True)
        self._thread.start()

    def _run_guarded(self) -> None:
        try:
            self.run()
        except Exception as e:
            self.log(f"stopped: {type(e).__name__}: {e}")

    def run(self) -> None:
        """Thread body; return when self.stopping is set."""

    def stop(self) -> None:
        self.stopping.set()

    def log(self, msg: str) -> None:
        if self.ctx:
            self.ctx.log(f"{self.name}: {msg}")

    def take(self) -> dict[str, Any]:
        return {}

    def poll(self, now: float) -> Poll:
        return Poll()


# ---------------------------------------------------------------- player


@dataclass(frozen=True)
class PlayerState:
    status: Status
    title: str | None  # what the player shows for the current entry (we set it to the track key)
    pos: float
    length: float
    current: str | None  # current entry's URL
    ahead: tuple[str, ...]  # URLs queued after the current entry; empty when idle


@dataclass(frozen=True)
class Ended:
    url: str
    reason: EndReason
    detail: str = ""


@runtime_checkable
class Player(Protocol):
    end_reliability: Mapping[EndReason, Reliability]

    def start(self) -> None: ...
    def stop(self) -> None: ...
    def state(self) -> PlayerState: ...
    def load_next(self, url: str, title: str) -> None: ...
    def take_ended(self) -> list[Ended]: ...
    def skip(self) -> None: ...
    def toggle_pause(self) -> None: ...
    def add_volume(self, delta: int) -> None: ...
    def get_volume(self) -> float | None: ...


# ---------------------------------------------------------------- catalog, analyzer, learner


@runtime_checkable
class Catalog(Protocol):
    def search(self, query: str, limit: int = 5) -> list[Track]: ...
    def radio(self, video_id: str, limit: int = 25) -> list[Track]: ...
    def lookup(self, video_id: str) -> Track | None: ...
    def resolve(self, video_id: str) -> str: ...


@runtime_checkable
class Analyzer(Protocol):
    name: str

    def available(self) -> bool: ...
    def argv(self, video_id: str, url: str) -> list[str]: ...
    def describe(self, features: dict | None) -> str: ...


@runtime_checkable
class Learner(Protocol):
    def scored(self, plays: list[dict], features: dict[str, dict]) -> list[tuple[dict, float | None, str | None]]: ...
    def lanes(self, plays: list[dict], features: dict[str, dict], context: tuple[str, bool], now: float) -> dict: ...
    def ntest(self, plays: list[dict], features: dict[str, dict], tag_a: str, tag_b: str, metric: str) -> dict: ...
