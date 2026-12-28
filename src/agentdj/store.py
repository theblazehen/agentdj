"""SQLite store (WAL). Owned by the daemon process; every access goes through one connection under
a lock. See docs/design.md for the schema and the retention model."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from array import array
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from agentdj.plugins import FIELD_NAME, Retention
from agentdj.sensors.typing import CONCEPTS, PROTOTYPES

SCHEMA_VERSION = 3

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
    play_id INTEGER, extra TEXT);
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
CREATE INDEX IF NOT EXISTS calib_kind ON calib(kind, id);
CREATE TABLE IF NOT EXISTS loaded(url TEXT PRIMARY KEY, data TEXT NOT NULL, loaded_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS queue(slot TEXT PRIMARY KEY, data TEXT NOT NULL, t REAL NOT NULL);
CREATE TABLE IF NOT EXISTS blocked(key TEXT PRIMARY KEY, name TEXT NOT NULL, t REAL NOT NULL);
"""

# Derived per-minute typing values; there is deliberately no column for the text itself, and every
# text-typed value is checked against this schema: labels and concept names from the typing
# sensor's fixed sets, numbers where numbers belong, topic entries single vocabulary tokens.
TYPED_KEYS = ("t", "words", "label", "topic", "topic_sim", "concepts", "stats", "scores", "emb")
TYPED_STATS = ("chars", "word_len", "questions", "exclaims", "lines", "code_frac", "digit_frac", "caps_frac", "swears")
TYPED_LABELS = frozenset(PROTOTYPES)
TYPED_CONCEPTS = frozenset(CONCEPTS)
TYPING_FOLD_COUNTS = ("minutes", "words", "questions", "exclaims", "swears", "lines")
TOKEN = re.compile(r"\S{1,40}")
STRICTNESS: dict[str, int] = {"raw": 0, "aggregated": 1, "discarded": 2}
PRUNE_BATCH = 100  # field paths per json_remove call (SQLite caps a function's arguments)
CALIB_KEEP = 2000  # calibration samples kept per kind (gaze reads its newest 600)
CALIB_LIST_MAX = 256  # numbers in one list value of a calibration sample


def _typing_label(v: Any) -> bool:
    """not a typing label"""
    return isinstance(v, str) and v in TYPED_LABELS


def _typing_concepts(v: Any) -> bool:
    """not a list of typing concept names"""
    return isinstance(v, list) and all(isinstance(c, str) and c in TYPED_CONCEPTS for c in v)


# bucket fields whose values are checked before they are written, live or imported
FIELD_CHECKS: dict[str, Callable[[Any], bool]] = {"typed": _typing_label, "typed_mood": _typing_concepts}


def _number(v: Any) -> bool:
    return isinstance(v, int | float) and not isinstance(v, bool)


def _scores(name: str, d: Any, allowed: frozenset[str]) -> None:
    if d is None:
        return
    if not isinstance(d, Mapping) or set(d) - allowed or not all(_number(v) for v in d.values()):
        raise ValueError(f"typed: {name} must map known names to numbers")


def _topic(topic: Any) -> None:
    if topic is None:
        return
    if (
        not isinstance(topic, list)
        or len(topic) > 50
        or not all(isinstance(w, str) and TOKEN.fullmatch(w) for w in topic)
    ):
        raise ValueError("typed: topic must be single vocabulary words")


def check_typed(row: Mapping[str, Any]) -> None:
    """Raise ValueError unless `row` is one minute of derived typing values (see TYPED_KEYS)."""
    unknown = set(row) - set(TYPED_KEYS)
    if unknown:
        raise ValueError(f"typed: refusing non-derived keys {sorted(unknown)}")
    if not _number(row.get("t")) or not _number(row.get("words")):
        raise ValueError("typed: t and words must be numbers")
    if row.get("label") is not None and row["label"] not in TYPED_LABELS:
        raise ValueError("typed: label must be one of the typing labels")
    _topic(row.get("topic"))
    if row.get("topic_sim") is not None and not _number(row["topic_sim"]):
        raise ValueError("typed: topic_sim must be a number")
    _scores("concepts", row.get("concepts"), TYPED_CONCEPTS)
    _scores("scores", row.get("scores"), TYPED_LABELS)
    _scores("stats", row.get("stats"), frozenset(TYPED_STATS))
    emb = row.get("emb")
    if emb is not None and (not isinstance(emb, list) or not all(_number(v) for v in emb)):
        raise ValueError("typed: emb must be a list of numbers")


def check_typing_fold(fold: Mapping[str, Any]) -> None:
    """Raise ValueError unless `fold` is a per-play typing fold (summary.typing_fold) of derived
    values only."""
    if set(fold) - {*TYPING_FOLD_COUNTS, "topic", "concepts", "labels"}:
        raise ValueError("typing fold: unknown keys")
    if not all(_number(fold.get(k, 0)) for k in TYPING_FOLD_COUNTS):
        raise ValueError("typing fold: counts must be numbers")
    _topic(fold.get("topic"))
    _scores("concepts", fold.get("concepts"), TYPED_CONCEPTS)
    _scores("labels", fold.get("labels"), TYPED_LABELS)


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
    def __init__(
        self,
        path: str | Path,
        aggregated_days: float = 2.0,
        log: Callable[[str], None] = print,
        sensor_text_h: float = 6.0,
    ) -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        self.aggregated_s = aggregated_days * 86400
        self.sensor_text_s = sensor_text_h * 3600
        self.log = log
        self._warned: set[tuple[str, str]] = set()
        self.last_rev = 0  # the revision of the latest queue write in this run
        with self.lock:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=NORMAL")
            self.db.executescript(SCHEMA)
            if "extra" not in {r["name"] for r in self.db.execute("PRAGMA table_info(wakes)")}:  # schema 1
                self.db.execute("ALTER TABLE wakes ADD COLUMN extra TEXT")
            self.db.execute("INSERT OR REPLACE INTO meta VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
        # every field ever declared, with the strictest retention it was declared with: old values
        # keep the cleanup they were written under
        self._fields = {r["name"]: (r["sensor"], r["retention"]) for r in self.q("SELECT * FROM fields")}
        self._allowed: dict[str, str] = {}  # field -> sensor, declared in this run: what may be written
        self._running: set[str] = set()  # sensors that declared their fields in this run as running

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

    def declare(self, sensor: str, retention: Mapping[str, Retention], running: bool = True) -> None:
        """Register the fields a sensor contributes in this run and how long each is kept. Only
        fields declared in this run are written. A field's name is an identifier (FIELD_NAME), so
        it addresses one key of a bucket's JSON. A field belongs to one sensor: declaring it from
        another sensor is an error while its owner runs (declared in this run with `running`; the
        importer declares with running=False), and moves the field to the new sensor otherwise. A
        field's retention only ever tightens (raw, aggregated, discarded): a looser declaration
        keeps the stricter one it had, and a tighter one applies to the values already stored too
        (the next prune removes them from old buckets). The whole declaration is checked before
        any of it applies: one that is refused changes nothing."""
        moved: list[str] = []
        with self.lock:
            plan: list[tuple[str, str, bool]] = []  # (field, retention, tightened from raw)
            kept: list[str] = []
            for name, ret in retention.items():
                if not isinstance(name, str) or not FIELD_NAME.fullmatch(name):
                    raise ValueError(f"{sensor}: field name {name!r} is not a letter or _ then letters, digits, _")
                if ret not in STRICTNESS:
                    raise ValueError(f"{sensor}.{name}: unknown retention {ret!r}")
                owner = self._fields.get(name)
                if owner and owner[0] != sensor:
                    if owner[0] in self._running:
                        raise ValueError(f"field {name!r} of {sensor} is already declared by {owner[0]}")
                    moved.append(f"store: field {name!r} moves from {owner[0]} (not running) to {sensor}")
                if owner and STRICTNESS[owner[1]] > STRICTNESS[ret]:
                    kept.append(f"store: {sensor}.{name} declared {ret}; keeping {owner[1]} as declared before")
                    ret = owner[1]  # type: ignore[assignment]
                plan.append((name, ret, bool(owner and owner[1] == "raw" and ret != "raw")))
            with self.tx():
                for name, ret, tightened in plan:
                    if tightened:  # buckets already pruned still hold the raw values; prune them again
                        self.db.execute(
                            "UPDATE buckets SET pruned = 0 WHERE pruned = 1 AND json_type(data, ?) IS NOT NULL",
                            (f'$."{name}"',),
                        )
                    self.db.execute("INSERT OR REPLACE INTO fields VALUES (?, ?, ?)", (name, sensor, ret))
            for name, ret, _ in plan:
                if (old := self._allowed.get(name)) and old != sensor:  # moved: the old owner may not write it
                    del self._allowed[name]
                self._fields[name] = (sensor, ret)
                self._allowed[name] = sensor
            if running:
                self._running.add(sensor)
        for msg in moved + kept:
            self.log(msg)

    def fields(self) -> dict[str, tuple[str, Retention]]:
        """Every field ever declared: name -> (sensor, retention)."""
        return dict(self._fields)  # type: ignore[arg-type]

    def retention(self, name: str) -> Retention | None:
        f = self._fields.get(name)
        return f[1] if f else None  # type: ignore[return-value]

    def filter_fields(self, sensor: str, values: Mapping[str, Any]) -> dict[str, Any]:
        """The fields of one sensor's contribution that may be written: declared by that sensor in
        this run, as raw or aggregated, with a value its field check accepts (FIELD_CHECKS: the
        typing fields hold only labels and concept names). Everything else is dropped; undeclared
        fields and rejected values are logged once, without the value."""
        out = {}
        for k, v in values.items():
            if self._allowed.get(k) != sensor:
                self._warn_once(sensor, k, f"store: dropping undeclared field {k!r} from {sensor}")
                continue
            if (check := FIELD_CHECKS.get(k)) and v is not None and not check(v):
                self._warn_once(
                    sensor, f"value:{k}", f"store: dropping a value of {k!r} from {sensor}: {check.__doc__}"
                )
                continue
            if self._fields[k][1] != "discarded":
                out[k] = v
        return out

    def _warn_once(self, sensor: str, key: str, msg: str) -> None:
        if (sensor, key) not in self._warned:
            self._warned.add((sensor, key))
            self.log(msg)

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
        """Remove aggregated fields (and fields that were aggregated before being discarded) from
        buckets older than the retention window, and sensor text from wakes older than
        sensor_text_h. Returns the number of buckets pruned. The buckets of a play without a frozen
        summary (still open, or left open when the daemon stopped) wait until a prune after its
        summary is written. One transaction: a bucket is marked pruned only once every such field
        is gone from it."""
        with self.tx():
            self.db.execute(
                "UPDATE wakes SET extra = NULL WHERE extra IS NOT NULL AND t < ?", (now - self.sensor_text_s,)
            )
            agg = [f'$."{n}"' for n, (_, ret) in self._fields.items() if ret != "raw"]
            if not agg:
                return 0
            where = (
                "pruned = 0 AND t < ? AND (play_id IS NULL OR play_id NOT IN "
                "(SELECT id FROM plays WHERE summary IS NULL))"
            )
            params = (now - self.aggregated_s,)
            for i in range(0, len(agg), PRUNE_BATCH):
                batch = agg[i : i + PRUNE_BATCH]
                self.db.execute(
                    f"UPDATE buckets SET data = json_remove(data, {', '.join('?' for _ in batch)}) WHERE {where}",
                    (*batch, *params),
                )
            return self.db.execute(f"UPDATE buckets SET pruned = 1 WHERE {where}", params).rowcount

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

    def add_wake(
        self, t: float, kind: str, text: str, notify: bool, play_id: int | None = None, extra: str = ""
    ) -> int:
        """`extra` is sensor text delivered after `text` and removed after sensor_text_h."""
        return self.x(
            "INSERT INTO wakes(t, kind, text, notify, play_id, extra) VALUES (?, ?, ?, ?, ?, ?)",
            (t, kind, text, int(notify), play_id, extra or None),
        )

    def wakes_after(self, wake_id: int, limit: int = 50) -> list[dict]:
        rows = self.q(
            "SELECT id, t, kind, text || COALESCE(extra, '') AS text FROM wakes WHERE id > ? AND notify = 1 "
            "ORDER BY id LIMIT ?",
            (wake_id, limit),
        )
        return [dict(r) for r in rows]

    def last_wake_id(self) -> int:
        return self.q("SELECT COALESCE(MAX(id), 0) AS m FROM wakes")[0]["m"]

    def cursor(self, name: str) -> int | None:
        rows = self.q("SELECT wake_id FROM cursors WHERE name = ?", (name,))
        return rows[0]["wake_id"] if rows else None

    def set_cursor(self, name: str, wake_id: int) -> None:
        """Move a cursor forward (never back)."""
        self.x(
            "INSERT INTO cursors VALUES (?, ?) ON CONFLICT(name) DO UPDATE SET wake_id = MAX(wake_id, excluded.wake_id)",
            (name, wake_id),
        )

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

    def all_tracks(self) -> dict[str, dict]:
        rows = self.q("SELECT video_id, title, artist, length FROM tracks")
        return {r["video_id"]: dict(r) for r in rows}

    # -- typing (derived only)

    def add_typed(self, row: Mapping[str, Any]) -> int:
        """One minute of typing, as derived values only (check_typed), so no text can reach the
        table through this call."""
        check_typed(row)
        topic, stats, emb = row.get("topic"), row.get("stats"), row.get("emb")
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
        """One calibration sample: field names to numbers or lists of numbers only (no text can be
        kept this way). The newest CALIB_KEEP samples of each kind are kept."""
        if not FIELD_NAME.fullmatch(kind) or not _number(t):
            raise ValueError("calib: kind must be a name and t a number")
        for k, v in data.items():
            if not FIELD_NAME.fullmatch(k) or not (
                _number(v) or (isinstance(v, list) and len(v) <= CALIB_LIST_MAX and all(map(_number, v)))
            ):
                raise ValueError(f"calib.{kind}: {k!r} must be a number or a list of numbers")
        with self.lock:
            rid = self.x("INSERT INTO calib(t, kind, data) VALUES (?, ?, ?)", (t, kind, json.dumps(dict(data))))
            self.db.execute(
                "DELETE FROM calib WHERE kind = ? AND id <= "
                "(SELECT id FROM calib WHERE kind = ? ORDER BY id DESC LIMIT 1 OFFSET ?)",
                (kind, kind, CALIB_KEEP),
            )
            return rid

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

    def set_pick(self, data: Mapping[str, Any]) -> dict:
        """Make `data` the agent's pick under a new revision ("rev"), unique and increasing over
        every queue write: the same pick queued twice is two writes, told apart by revision.
        Returns the stored pick."""
        with self.lock:
            old = self.pick()
            self.last_rev = max(time.time_ns(), self.last_rev + 1, int((old or {}).get("rev") or 0) + 1)
            stored = {**data, "rev": self.last_rev}
            self.x("INSERT OR REPLACE INTO queue VALUES ('next', ?, ?)", (json.dumps(stored), time.time()))
            return stored

    def clear_pick(self, data: Mapping[str, Any]) -> bool:
        """Remove the pick if it still is `data` (a pick queued since then stays)."""
        with self.lock:
            return (
                self.db.execute("DELETE FROM queue WHERE slot = 'next' AND data = ?", (json.dumps(data),)).rowcount > 0
            )

    def pick(self) -> dict | None:
        rows = self.q("SELECT data FROM queue WHERE slot = 'next'")
        return json.loads(rows[0]["data"]) if rows else None

    # -- explicit multi-song request FIFO (drains into `next` as each track starts)

    def requests(self) -> list[dict]:
        rows = self.q("SELECT data FROM queue WHERE slot = 'requests'")
        return json.loads(rows[0]["data"]) if rows else []

    def push_request(self, data: Mapping[str, Any]) -> dict:
        with self.lock:
            self.last_rev += 1
            stored = {**data, "rev": self.last_rev}
            items = self.requests()
            items.append(stored)
            self.x("INSERT OR REPLACE INTO queue VALUES ('requests', ?, ?)", (json.dumps(items), time.time()))
            return stored

    def pop_request(self) -> dict | None:
        with self.lock:
            items = self.requests()
            if not items:
                return None
            head, rest = items[0], items[1:]
            if rest:
                self.x("INSERT OR REPLACE INTO queue VALUES ('requests', ?, ?)", (json.dumps(rest), time.time()))
            else:
                self.x("DELETE FROM queue WHERE slot = 'requests'")
            return head

    def clear_requests(self) -> int:
        with self.lock:
            items = self.requests()
            self.x("DELETE FROM queue WHERE slot = 'requests'")
            return len(items)

    # -- blocked artists: never a fallback pick

    def block(self, name: str, t: float) -> None:
        name = name.strip()
        if not name:
            raise ValueError("artist name is empty")
        self.x("INSERT OR IGNORE INTO blocked VALUES (?, ?, ?)", (name.casefold(), name, t))

    def unblock(self, name: str) -> bool:
        with self.lock:
            return self.db.execute("DELETE FROM blocked WHERE key = ?", (name.strip().casefold(),)).rowcount > 0

    def blocked(self) -> dict[str, str]:
        """Case-folded name -> the name as it was blocked."""
        return {r["key"]: r["name"] for r in self.q("SELECT key, name FROM blocked ORDER BY name")}
