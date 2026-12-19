"""Import the prototype's history (`data/*.jsonl` of ~/Projects/dj) into the store.

Reads tracks, features, events (buckets, wakes, commands, loads, marks), typed, gaze_calib and
blocked_artists.json (artists never to auto-pick).
The source directory is only ever opened for reading. Bucket fields go through the same retention
filter and value checks as live buckets, with the retention the sensor plugin that reports each
field declares (only fields the imported buckets hold are claimed);
track summaries keep only the keys a summary has now, and typing values only when they pass the
derived-only schema. Room transcript lines in wakes become sensor text (expiring wakes.extra).
"""

from __future__ import annotations

import bisect
import json
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any

from agentdj.plugins import Retention, load_plugin, plugin_names, track_key
from agentdj.store import FIELD_CHECKS, TYPED_KEYS, Store, check_typed, check_typing_fold
from agentdj.summary import SUMMARY_KEYS

EVENT_KINDS = ("cmd", "loaded", "mark", "handoff")
MATCH_SLACK_S = 15  # a bucket is stamped at its end; plays are matched with this much slack


def known_retention() -> dict[str, Mapping[str, Retention]]:
    """sensor name -> declared retention, for every installed sensor plugin (no heavy imports)."""
    return {n: load_plugin("sensor", n).retention for n in plugin_names("sensor")}


def _lines(path: Path) -> Iterator[dict]:
    if not path.exists():
        return
    with path.open(encoding="utf-8", errors="surrogateescape") as f:
        for line in f:
            if line.strip():
                try:
                    yield json.loads(line)
                except ValueError:
                    continue


def _summary(t: Mapping[str, Any], dropped: Counter[str]) -> dict[str, Any]:
    """A prototype track summary limited to the keys summaries have now; typing folds and typing
    label shares that are not derived values only are dropped."""
    out = {}
    for k, v in t.items():
        if k not in SUMMARY_KEYS:
            dropped[f"summary.{k}"] += 1
        elif v and k == "typing" and not _valid(check_typing_fold, v):
            dropped["summary.typing"] += 1
        elif v and k == "typed" and not _valid(check_typing_fold, {"labels": v}):
            dropped["summary.typed"] += 1
        else:
            out[k] = v
    return out


def _wake_text(kind: str, text: str) -> tuple[str, str]:
    """A prototype wake's text split into the part kept and the sensor text (room transcript
    lines), which goes to wakes.extra and so expires after sensor_text_h like a live wake's."""
    if kind == "overheard":  # "music talk in the room transcript (...): SPEAKER at HH:MM: "QUOTE"; ..."
        head, sep, quotes = text.partition("): ")
        return (head + ")", ": " + quotes) if sep else ("overheard", ": " + text)
    i = text.find(" || room")  # the track wake's room context line: " || room (...) ...; latest: SPEAKER: "QUOTE""
    return (text, "") if i < 0 else (text[:i], text[i:])


def _valid(check: Callable[[Any], None], v: Any) -> bool:
    try:
        check(v)
    except ValueError:
        return False
    return True


def import_dir(
    store: Store,
    src: Path,
    retention: Mapping[str, Mapping[str, Retention]] | None = None,
    log: Callable[[str], None] = print,
) -> dict[str, Any]:
    src = src.resolve()
    if not (src / "tracks.jsonl").exists():
        raise ValueError(f"{src} has no tracks.jsonl; point at the prototype's data directory")
    mark = f"import:{src}"
    if store.meta(mark):
        raise ValueError(f"{src} was already imported at {store.meta(mark)}")
    retention = known_retention() if retention is None else retention
    # claim only the fields the imported buckets hold, as not running: a sensor that runs later (an
    # exec sensor reporting `hr`, say) can still take a field no running sensor declares
    seen: set[str] = set()
    for e in _lines(src / "events.jsonl"):
        if "dur" in e:
            seen.update(e)
    owner: dict[str, str] = {}
    for sensor, fields in retention.items():
        for k, ret in fields.items():
            if k not in seen or k in owner:
                continue
            try:
                store.declare(sensor, {k: ret}, running=False)
            except ValueError as e:  # a running sensor owns it: its imported values are dropped
                log(f"import: {e}")
                continue
            owner[k] = sensor
    counts: Counter[str] = Counter()
    dropped: Counter[str] = Counter()

    with store.tx():
        # plays, oldest first, with their feedback
        by_key: dict[str, list[tuple[float, float, int]]] = defaultdict(list)
        for t in sorted(_lines(src / "tracks.jsonl"), key=lambda t: t["start"]):
            key = track_key(t["title"], t["artist"])
            pid = store.start_play(
                video_id=t.get("videoId"),
                key=key,
                title=t["title"],
                artist=t["artist"],
                length=t.get("length"),
                start=t["start"],
                end=t.get("end"),
                heard=t.get("heard") or 0,
                last_pos=t.get("heard") or 0,
                ended=t.get("ended"),
                end_reliability="imported",
                queued=int(bool(t.get("queued"))),
                tag=t.get("tag") or "",
                why=t.get("why") or "",
            )
            store.update_play(pid, summary=_summary(t, dropped))
            by_key[key].append((t["start"], t.get("end") or t["start"], pid))
            for fb in t.get("feedback") or []:
                kind, text = ("say", fb[5:].strip()) if fb.startswith("said:") else (fb, None)
                store.add_feedback(t.get("end") or t["start"], pid, kind, text)
                counts["feedback"] += 1
            counts["plays"] += 1

        def play_for(key: str | None, t: float) -> int | None:
            spans = by_key.get(key or "")
            if not spans:
                return None
            i = bisect.bisect_right(spans, (t + MATCH_SLACK_S, float("inf"), 0)) - 1
            if i >= 0 and spans[i][0] - MATCH_SLACK_S <= t <= spans[i][1] + MATCH_SLACK_S:
                return spans[i][2]
            return None

        feats: dict[str, dict] = {}
        for f in _lines(src / "features.jsonl"):
            if f.get("videoId"):
                feats[f["videoId"]] = f  # newest line wins
        # a cached analysis is replaced only by a better one: a success over a failure, else a
        # newer one of the same kind; so an import never undoes an analysis made here
        have = {
            r["video_id"]: (r["error"] is None, r["t"] or 0) for r in store.q("SELECT video_id, error, t FROM features")
        }
        for vid, f in feats.items():
            if vid in have and have[vid] >= (not f.get("error"), f.get("t") or 0):
                continue
            data = {k: v for k, v in f.items() if k not in ("videoId", "t", "secs", "error")}
            store.put_features(
                vid,
                None if f.get("error") else data,
                error=f.get("error"),
                analyzer="essentia",
                secs=f.get("secs"),
                t=f.get("t"),
            )
            counts["features"] += 1

        for e in _lines(src / "events.jsonl"):
            t = e.get("t", 0)
            if "dur" in e:
                contrib: dict[str, dict] = defaultdict(dict)
                for k, v in e.items():
                    if k in ("t", "dur", "track", "playing"):
                        continue
                    if k not in owner:
                        dropped[k] += 1
                    elif (check := FIELD_CHECKS.get(k)) and v is not None and not check(v):
                        dropped[f"{k} (value)"] += 1  # e.g. typed text where a typing label belongs
                    else:
                        contrib[owner[k]][k] = v
                store.add_bucket(t, e["dur"], play_for(e.get("track"), t), bool(e.get("playing")), contrib)
                counts["buckets"] += 1
            elif "wake" in e:  # history only: never delivered again
                text, extra = _wake_text(e["wake"], e.get("text", ""))
                store.add_wake(t, e["wake"], text, notify=False, extra=extra)
                counts["wakes"] += 1
            else:
                kind = next((k for k in EVENT_KINDS if k in e), None)
                if kind:
                    store.add_event(t, kind, {k: v for k, v in e.items() if k != "t"})
                    counts["events"] += 1

        for row in _lines(src / "typed.jsonl"):
            row = {k: v for k, v in row.items() if k in TYPED_KEYS}
            if _valid(check_typed, row):
                store.add_typed(row)
                counts["typed"] += 1
            else:
                dropped["typed_row"] += 1

        for row in _lines(src / "gaze_calib.jsonl"):
            try:
                store.add_calib("gaze", row.get("t"), {k: v for k, v in row.items() if k != "t"})
            except ValueError:  # anything but numbers
                dropped["calib_row"] += 1
                continue
            counts["calib"] += 1

        if (blocked := src / "blocked_artists.json").exists():
            try:
                names = json.loads(blocked.read_text(encoding="utf-8"))
            except ValueError:
                names = None
            if not isinstance(names, list):
                dropped["blocked_artists.json"] += 1
                names = []
            for name in names:
                if isinstance(name, str) and name.strip():
                    store.block(name, time.time())
                    counts["blocked"] += 1

        store.set_meta(mark, time.strftime("%Y-%m-%d %H:%M:%S"))
    out = {"source": str(src), **counts, "dropped_fields": dict(dropped)}
    log(f"import: {out}")
    return out
