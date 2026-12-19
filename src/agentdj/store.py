"""SQLite store (WAL). Owned by the daemon process; every access goes through one connection under
a lock. See docs/design.md for the schema and the retention model."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from array import array
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from agentdj.plugins import Retention

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS tracks(video_id TEXT PRIMARY KEY, title TEXT NOT NULL, artist TEXT NOT NULL, length REAL);
CREATE TABLE IF NOT EXISTS plays(
    id INTEGER PRIMARY KEY, video_id TEXT, key TEXT NOT NULL, title TEXT, artist TEXT, length REAL,
    start REAL NOT NULL, end REAL, heard REAL NOT NULL DEFAULT 0, last_pos REAL NOT NULL DEFAULT 0,
    ended TEXT, end_reliability TEXT, queued INTEGER NOT NULL DEFAULT 0, tag TEXT NOT NULL DEFAULT '',
    why TEXT NOT NULL DEFAULT '', summary TEXT);
CREATE INDEX IF NOT EXISTS plays_start ON plays(start);
CREATE TABLE IF NOT EXISTS buckets(
    id INTEGER PRIMARY KEY, t REAL NOT NULL, dur REAL NOT NULL, play_id INTEGER, playing INTEGER NOT NULL,
    data TEXT NOT NULL, pruned INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS buckets_t ON buckets(t);
CREATE INDEX IF NOT EXISTS buckets_play ON buckets(play_id);
CREATE TABLE IF NOT EXISTS fields(name TEXT PRIMARY KEY, sensor TEXT NOT NULL, retention TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, t REAL NOT NULL, kind TEXT NOT NULL, play_id INTEGER, data TEXT);
CREATE TABLE IF NOT EXISTS wakes(
    id INTEGER PRIMARY KEY, t REAL NOT NULL, kind TEXT NOT NULL, text TEXT NOT NULL, notify INTEGER NOT NULL,
    play_id INTEGER);
CREATE TABLE IF NOT EXISTS cursors(name TEXT PRIMARY KEY, wake_id INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS feedback(
    id INTEGER PRIMARY KEY, t REAL NOT NULL, play_id INTEGER, kind TEXT NOT NULL, text TEXT, pos REAL);
CREATE TABLE IF NOT EXISTS features(
    video_id TEXT PRIMARY KEY, t REAL, secs REAL, analyzer TEXT, error TEXT, data TEXT);
CREATE TABLE IF NOT EXISTS typed(
    id INTEGER PRIMARY KEY, t REAL NOT NULL, words INTEGER NOT NULL, label TEXT, topic TEXT, topic_sim REAL,
    concepts TEXT, stats TEXT, scores TEXT, emb BLOB);
CREATE INDEX IF NOT EXISTS typed_t ON typed(t);
CREATE TABLE IF NOT EXISTS calib(id INTEGER PRIMARY KEY, t REAL NOT NULL, kind TEXT NOT NULL, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS loaded(url TEXT PRIMARY KEY, data TEXT NOT NULL, loaded_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS queue(slot TEXT PRIMARY KEY, data TEXT NOT NULL, t REAL NOT NULL);
"""

# Derived per-minute typing values; there is deliberately no column for the text itself.
TYPED_KEYS = ("t", "words", "label", "topic", "topic_sim", "concepts", "stats", "scores", "emb")
TYPED_STATS = ("chars", "word_len", "questions", "exclaims", "lines", "code_frac", "digit_frac", "caps_frac", "swears")
PLAY_COLUMNS = (
    "video_id",
    "key",
    "title",
    "artist",
    "length",
    "start",
    "end",
    "heard",
    "last_pos",
    "ended",
    "end_reliability",
    "queued",
    "tag",
    "why",
)


def _j(v: Any) -> str | None:
    return None if v is None else json.dumps(v)


class Store:
    def __init__(self, path: str | Path, aggregated_days: float = 2.0, log: Callable[[str], None] = print) -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        self.aggregated_s = aggregated_days * 86400
        self.log = log
        self._warned: set[tuple[str, str]] = set()
        with self.lock:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=NORMAL")
            self.db.executescript(SCHEMA)
            self.db.execute("INSERT OR IGNORE INTO meta VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
        self._fields = {r["name"]: (r["sensor"], r["retention"]) for r in self.q("SELECT * FROM fields")}

    def close(self) -> None:
        with self.lock:
            self.db.close()

    # -- plumbing

    def q(self, sql: str, params: tuple | Mapping = ()) -> list[sqlite3.Row]:
        with self.lock:
            return self.db.execute(sql, params).fetchall()

    def x(self, sql: str, params: tuple | Mapping = ()) -> int:
        with self.lock:
            return self.db.execute(sql, params).lastrowid or 0

    @contextmanager
    def tx(self) -> Iterator[None]:
        with self.lock:
            self.db.execute("BEGIN")
            try:
                yield
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
            self.db.execute("COMMIT")

    def meta(self, key: str) -> str | None:
        rows = self.q("SELECT value FROM meta WHERE key = ?", (key,))
        return rows[0]["value"] if rows else None

    def set_meta(self, key: str, value: str) -> None:
        self.x("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, value))

    # -- retention

    def declare(self, sensor: str, retention: Mapping[str, Retention]) -> None:
        """Register which fields a sensor contributes and how long each is kept. A field belongs to
        one sensor; declaring it again from another sensor is an error."""
        with self.lock:
            for name, ret in retention.items():
                if ret not in ("raw", "aggregated", "discarded"):
                    raise ValueError(f"{sensor}.{name}: unknown retention {ret!r}")
                owner = self._fields.get(name)
                if owner and owner[0] != sensor:
                    raise ValueError(f"field {name!r} of {sensor} is already declared by {owner[0]}")
                self.db.execute("INSERT OR REPLACE INTO fields VALUES (?, ?, ?)", (name, sensor, ret))
                self._fields[name] = (sensor, ret)

    def retention(self, name: str) -> Retention | None:
        f = self._fields.get(name)
        return f[1] if f else None  # type: ignore[return-value]

    def filter_fields(self, sensor: str, values: Mapping[str, Any]) -> dict[str, Any]:
        """The fields of one sensor's contribution that may be written: declared by that sensor as
        raw or aggregated. Everything else is dropped (undeclared ones are logged once)."""
        out = {}
        for k, v in values.items():
            owner = self._fields.get(k)
            if owner is None or owner[0] != sensor:
                if (sensor, k) not in self._warned:
                    self._warned.add((sensor, k))
                    self.log(f"store: dropping undeclared field {k!r} from {sensor}")
                continue
            if owner[1] != "discarded":
                out[k] = v
        return out

    def add_bucket(
        self, t: float, dur: float, play_id: int | None, playing: bool, contributions: Mapping[str, Mapping[str, Any]]
    ) -> int:
        data: dict[str, Any] = {}
        for sensor, values in contributions.items():
            data.update(self.filter_fields(sensor, values))
        return self.x(
            "INSERT INTO buckets(t, dur, play_id, playing, data) VALUES (?, ?, ?, ?, ?)",
            (t, dur, play_id, int(playing), json.dumps(data)),
        )

    def prune(self, now: float) -> int:
        """Remove aggregated fields from buckets older than the retention window."""
        agg = [n for n, (_, ret) in self._fields.items() if ret == "aggregated"]
        if not agg:
            return 0
        paths = ", ".join("?" for _ in agg)
        with self.lock:
            cur = self.db.execute(
                f"UPDATE buckets SET data = json_remove(data, {paths}), pruned = 1 WHERE pruned = 0 AND t < ?",
                (*[f'$."{n}"' for n in agg], now - self.aggregated_s),
            )
            return cur.rowcount

    def bucket(self, bucket_id: int) -> dict:
        r = self.q("SELECT * FROM buckets WHERE id = ?", (bucket_id,))[0]
        return {**dict(r), "data": json.loads(r["data"])}

    def last_bucket(self) -> dict | None:
        rows = self.q("SELECT * FROM buckets ORDER BY id DESC LIMIT 1")
        return {**dict(rows[0]), "data": json.loads(rows[0]["data"])} if rows else None

    # -- tracks and plays

    def upsert_track(self, video_id: str, title: str, artist: str, length: float | None) -> None:
        self.x(
            "INSERT INTO tracks VALUES (?, ?, ?, ?) ON CONFLICT(video_id) DO UPDATE SET "
            "title = excluded.title, artist = excluded.artist, length = COALESCE(excluded.length, tracks.length)",
            (video_id, title, artist, length),
        )

    def start_play(self, **cols: Any) -> int:
        cols = {k: v for k, v in cols.items() if k in PLAY_COLUMNS}
        if cols.get("video_id"):
            self.upsert_track(cols["video_id"], cols.get("title") or "", cols.get("artist") or "", cols.get("length"))
        names = ", ".join(cols)
        return self.x(f"INSERT INTO plays({names}) VALUES ({', '.join('?' for _ in cols)})", tuple(cols.values()))

    def update_play(self, play_id: int, **cols: Any) -> None:
        cols = {k: v for k, v in cols.items() if k in (*PLAY_COLUMNS, "summary")}
        if "summary" in cols:
            cols["summary"] = _j(cols["summary"])
        if cols:
            sets = ", ".join(f"{k} = ?" for k in cols)
            self.x(f"UPDATE plays SET {sets} WHERE id = ?", (*cols.values(), play_id))

    def play(self, play_id: int) -> dict | None:
        rows = self.q("SELECT * FROM plays WHERE id = ?", (play_id,))
        return dict(rows[0]) if rows else None

    def open_play(self) -> dict | None:
        """The newest play that has not ended (the daemon stopped during it)."""
        rows = self.q("SELECT * FROM plays WHERE end IS NULL ORDER BY id DESC LIMIT 1")
        return dict(rows[0]) if rows else None

    def plays(self, limit: int | None = None, since: float | None = None) -> list[dict]:
        """Ended plays as track summaries, oldest first."""
        sql = "SELECT id, summary FROM plays WHERE summary IS NOT NULL"
        params: tuple = ()
        if since is not None:
            sql += " AND start > ?"
            params = (since,)
        sql += " ORDER BY start DESC, id DESC"
        if limit is not None:
            sql += f" LIMIT {int(limit)}"
        return [{"id": r["id"], **json.loads(r["summary"])} for r in reversed(self.q(sql, params))]

    def played_since(self, since: float) -> dict[str, float]:
        """videoId -> start of its latest play after `since`."""
        rows = self.q(
            "SELECT video_id, MAX(start) AS s FROM plays WHERE video_id IS NOT NULL AND start > ? GROUP BY video_id",
            (since,),
        )
        return {r["video_id"]: r["s"] for r in rows}

    # -- events, feedback, wakes

    def add_event(self, t: float, kind: str, data: Mapping[str, Any] | None = None, play_id: int | None = None) -> int:
        return self.x("INSERT INTO events(t, kind, play_id, data) VALUES (?, ?, ?, ?)", (t, kind, play_id, _j(data)))

    def events(self, kind: str | None = None, limit: int = 100) -> list[dict]:
        sql, params = "SELECT * FROM events", ()
        if kind:
            sql, params = sql + " WHERE kind = ?", (kind,)
        rows = self.q(sql + f" ORDER BY id DESC LIMIT {int(limit)}", params)
        return [{**dict(r), "data": json.loads(r["data"]) if r["data"] else None} for r in reversed(rows)]

    def add_feedback(self, t: float, play_id: int | None, kind: str, text: str | None = None, pos: float | None = None):
        return self.x(
            "INSERT INTO feedback(t, play_id, kind, text, pos) VALUES (?, ?, ?, ?, ?)", (t, play_id, kind, text, pos)
        )

    def feedback_for(self, play_id: int) -> list[str]:
        """Feedback on one play in the prototype's form: "like", "dislike", "said: TEXT"."""
        rows = self.q("SELECT kind, text FROM feedback WHERE play_id = ? ORDER BY id", (play_id,))
        return [f"said: {r['text']}" if r["kind"] == "say" else r["kind"] for r in rows]

    def add_wake(self, t: float, kind: str, text: str, notify: bool, play_id: int | None = None) -> int:
        return self.x(
            "INSERT INTO wakes(t, kind, text, notify, play_id) VALUES (?, ?, ?, ?, ?)",
            (t, kind, text, int(notify), play_id),
        )

    def wakes_after(self, wake_id: int, limit: int = 50) -> list[dict]:
        rows = self.q(
            "SELECT id, t, kind, text FROM wakes WHERE id > ? AND notify = 1 ORDER BY id LIMIT ?", (wake_id, limit)
        )
        return [dict(r) for r in rows]

    def last_wake_id(self) -> int:
        return self.q("SELECT COALESCE(MAX(id), 0) AS m FROM wakes")[0]["m"]

    def cursor(self, name: str) -> int | None:
        rows = self.q("SELECT wake_id FROM cursors WHERE name = ?", (name,))
        return rows[0]["wake_id"] if rows else None

    def set_cursor(self, name: str, wake_id: int) -> None:
        self.x("INSERT OR REPLACE INTO cursors VALUES (?, ?)", (name, wake_id))

    # -- analyzer cache

    def put_features(
        self,
        video_id: str,
        data: Mapping[str, Any] | None,
        *,
        error: str | None = None,
        analyzer: str = "",
        secs: float | None = None,
        t: float | None = None,
    ) -> None:
        self.x(
            "INSERT OR REPLACE INTO features VALUES (?, ?, ?, ?, ?, ?)",
            (video_id, t or time.time(), secs, analyzer, error, _j(dict(data) if data else None)),
        )

    def features(self, video_id: str | None) -> dict | None:
        """Cached analysis of one track: its feature dict, or {"error": ...}; None when not analysed."""
        if not video_id:
            return None
        rows = self.q("SELECT * FROM features WHERE video_id = ?", (video_id,))
        if not rows:
            return None
        r = rows[0]
        return {"error": r["error"]} if r["error"] else json.loads(r["data"] or "{}")

    def all_features(self) -> dict[str, dict]:
        rows = self.q("SELECT video_id, data FROM features WHERE error IS NULL AND data IS NOT NULL")
        return {r["video_id"]: {"videoId": r["video_id"], **json.loads(r["data"])} for r in rows}

    # -- typing (derived only)

    def add_typed(self, row: Mapping[str, Any]) -> int:
        """One minute of typing, as derived values only. Keys outside TYPED_KEYS (and stats outside
        TYPED_STATS) are refused, so no text can reach the table through this call."""
        unknown = set(row) - set(TYPED_KEYS)
        if unknown:
            raise ValueError(f"typed: refusing non-derived keys {sorted(unknown)}")
        stats = row.get("stats") or {}
        if set(stats) - set(TYPED_STATS):
            raise ValueError(f"typed: refusing unknown stats {sorted(set(stats) - set(TYPED_STATS))}")
        if any(not isinstance(v, int | float) for v in stats.values()):
            raise ValueError("typed: stats must be numbers")
        topic = row.get("topic")
        if topic is not None and any(not isinstance(w, str) or " " in w for w in topic):
            raise ValueError("typed: topic must be single vocabulary words")
        emb = row.get("emb")
        return self.x(
            "INSERT INTO typed(t, words, label, topic, topic_sim, concepts, stats, scores, emb) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                row["t"],
                int(row["words"]),
                row.get("label"),
                _j(topic),
                row.get("topic_sim"),
                _j(row.get("concepts")),
                _j(stats or None),
                _j(row.get("scores")),
                array("f", emb).tobytes() if emb is not None else None,
            ),
        )

    def typed_between(self, start: float, end: float) -> list[dict]:
        rows = self.q("SELECT * FROM typed WHERE t > ? AND t <= ? ORDER BY t", (start, end))
        out = []
        for r in rows:
            d = dict(r)
            for k in ("topic", "concepts", "stats", "scores"):
                d[k] = json.loads(d[k]) if d[k] else None
            d["emb"] = array("f", d["emb"]).tolist() if d["emb"] else None
            out.append(d)
        return out

    # -- calibration samples

    def add_calib(self, kind: str, t: float, data: Mapping[str, Any]) -> int:
        return self.x("INSERT INTO calib(t, kind, data) VALUES (?, ?, ?)", (t, kind, json.dumps(data)))

    def calib(self, kind: str, limit: int) -> list[dict]:
        rows = self.q("SELECT t, data FROM calib WHERE kind = ? ORDER BY id DESC LIMIT ?", (kind, limit))
        return [{"t": r["t"], **json.loads(r["data"])} for r in reversed(rows)]

    # -- player entries and the agent's pick

    def set_loaded(self, url: str, data: Mapping[str, Any], loaded_at: float) -> None:
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO loaded VALUES (?, ?, ?)", (url, json.dumps(data), loaded_at))
            self.db.execute(
                "DELETE FROM loaded WHERE url NOT IN (SELECT url FROM loaded ORDER BY loaded_at DESC LIMIT 30)"
            )

    def loaded(self) -> dict[str, dict]:
        rows = self.q("SELECT * FROM loaded ORDER BY loaded_at")
        return {r["url"]: {**json.loads(r["data"]), "loaded_at": r["loaded_at"]} for r in rows}

    def set_pick(self, data: Mapping[str, Any] | None) -> None:
        if data is None:
            self.x("DELETE FROM queue WHERE slot = 'next'")
        else:
            self.x("INSERT OR REPLACE INTO queue VALUES ('next', ?, ?)", (json.dumps(data), time.time()))

    def pick(self) -> dict | None:
        rows = self.q("SELECT data FROM queue WHERE slot = 'next'")
        return json.loads(rows[0]["data"]) if rows else None
