"""Fakes for the plugin contracts and an in-process daemon fixture. No devices, no network."""

from __future__ import annotations

import shutil
import tempfile
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import pytest

from agentdj import config
from agentdj.daemon import Daemon
from agentdj.learners.bandit import BanditLearner
from agentdj.plugins import BaseSensor, Ended, PlayerState, Poll, Retention, Track
from agentdj.store import Store


class FakePlayer:
    """mpv-like: a playlist with a current entry; idle when the current entry runs out."""

    end_reliability: Mapping[str, str] = {"natural": "exact", "skip": "exact", "error": "exact"}

    def __init__(self, length: float = 200.0) -> None:
        self.entries: list[tuple[str, str]] = []
        self.cur = -1
        self.pos = 0.0
        self.length = length
        self.paused = False
        self.volume = 70
        self.ended: list[Ended] = []
        self.fail = False
        self.unplayable: set[str] = set()  # entries that end in an error as soon as they start
        self.untitled: set[str] = set()  # entries whose title the player does not show yet

    def start(self) -> None:
        if self.fail:
            raise OSError("no player")

    def stop(self) -> None:
        pass

    def state(self) -> PlayerState:
        if self.fail:
            raise OSError("player went away")
        if not 0 <= self.cur < len(self.entries):
            return PlayerState("stopped", None, 0.0, 0.0, None, ())
        url, title = self.entries[self.cur]
        ahead = tuple(u for u, _ in self.entries[self.cur + 1 :])
        title = None if url in self.untitled else title
        return PlayerState("paused" if self.paused else "playing", title, self.pos, self.length, url, ahead)

    def load_next(self, url: str, title: str) -> None:
        idle = not 0 <= self.cur < len(self.entries)
        if idle:
            self.entries = []
        else:
            self.entries = [self.entries[self.cur]]
            self.cur = 0
        self.entries.append((url, title))
        if idle:
            self.cur, self.pos = len(self.entries) - 1, 0.0
            if url in self.unplayable:
                self._advance("error")

    def take_ended(self) -> list[Ended]:
        out, self.ended = self.ended, []
        return out

    def _advance(self, reason: str) -> None:
        if 0 <= self.cur < len(self.entries):
            self.ended.append(Ended(self.entries[self.cur][0], reason))  # type: ignore[arg-type]
            self.cur += 1
            self.pos = 0.0
            if self.cur >= len(self.entries):
                self.cur = -1

    def skip(self) -> None:
        self._advance("skip")

    def finish(self) -> None:
        self.pos = self.length
        self._advance("natural")

    def toggle_pause(self) -> None:
        self.paused = not self.paused

    def get_volume(self) -> float | None:
        return self.volume

    def add_volume(self, delta: int) -> None:
        self.volume += delta


class FakeCatalog:
    def __init__(self, tracks: list[Track]) -> None:
        self.tracks = {t.video_id: t for t in tracks}
        self.bad: set[str] = set()
        self.resolved: list[str] = []

    def search(self, query: str, limit: int = 5) -> list[Track]:
        words = set(query.lower().split())
        hits = [t for t in self.tracks.values() if words & set(t.title.lower().split())]
        return hits[:limit]

    def radio(self, video_id: str, limit: int = 25) -> list[Track]:
        return [t for v, t in self.tracks.items() if v != video_id][:limit]

    def lookup(self, video_id: str) -> Track | None:
        return self.tracks.get(video_id)

    def resolve(self, video_id: str) -> str:
        self.resolved.append(video_id)
        if video_id in self.bad:
            raise RuntimeError("Video unavailable")
        return f"fake://{video_id}"


class FakeSensor(BaseSensor):
    def __init__(self, name: str, retention: Mapping[str, Retention], values: dict | None = None) -> None:
        super().__init__({})
        self.name = name
        self.retention = retention
        self.values = values or {}
        self.live: dict[str, Any] = {}

    def start(self, ctx: Any) -> None:
        self.ctx = ctx

    def take(self) -> dict[str, Any]:
        return dict(self.values)

    def poll(self, now: float) -> Poll:
        return Poll(live=dict(self.live))


TRACKS = [
    Track("aaaaaaaaaa1", "Voodoo People", ("The Prodigy",), 245.0),
    Track("bbbbbbbbbb2", "Voodoo Child", ("Jimi Hendrix",), 300.0),
    Track("ccccccccc_3", "Teardrop", ("Massive Attack",), 330.0),
    Track("ddddddddd-4", "Opus", ("Eric Prydz",), 540.0),
]


def until(cond: Callable[[], Any], timeout: float = 5.0) -> Any:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if v := cond():
            return v
        time.sleep(0.01)
    raise AssertionError("condition not met in time")


@pytest.fixture
def short_dir():
    """A short directory for unix sockets (sun_path is limited to 108 bytes)."""
    d = tempfile.mkdtemp(prefix="adj-", dir="/tmp")
    yield Path(d)
    shutil.rmtree(d, ignore_errors=True)


@pytest.fixture
def make_daemon(tmp_path: Path, short_dir: Path):
    started: list[Daemon] = []

    def make(
        sensors: list | None = None,
        player: FakePlayer | None = None,
        catalog: FakeCatalog | None = None,
        serve: bool = True,
        overrides: dict | None = None,
        analyzer: Any = None,
    ) -> Daemon:
        over = {
            "daemon": {
                "socket": str(short_dir / "api.sock"),
                "db": str(tmp_path / "dj.db"),
                "notes": str(tmp_path / "notes.md"),
                "tick_s": 0.02,
                "bucket_s": 3600,
            },
        }
        cfg = config.load(tmp_path / "none.toml", config.merge(over, overrides or {}))
        store = Store(cfg["daemon"]["db"], log=lambda m: None)
        d = Daemon(
            cfg,
            store,
            player or FakePlayer(),
            catalog or FakeCatalog(TRACKS),
            sensors or [],
            learner=BanditLearner(),
            analyzer=analyzer,
            log=lambda m: None,
            echo=lambda m: None,
        )
        d.start(serve=serve)
        started.append(d)
        return d

    yield make
    for d in started:
        if not d.stopping.is_set():  # a test may have stopped it already
            d.stop()
            d.store.close()
