"""Track summaries: SQL aggregations over a play's buckets plus the typing, feedback and feature
tables, and the one-line format the agent reads."""

from __future__ import annotations

import json
import math
import statistics
import time
from bisect import bisect_left
from collections import Counter
from collections.abc import Callable, Mapping
from typing import Any

from agentdj.store import Store
from agentdj.wakes import mmss

# bucket field -> decimals of its per-play mean
MEANS = {
    "face": 2,
    "smile": 3,
    "frown": 3,
    "browup": 3,
    "jaw": 3,
    "yaw": 1,
    "pitch": 1,
    "bob": 2,
    "dbfs": 1,
    "hr_snr": 2,
    "iki_ms": 0,
    "iki_cv": 2,
    "phone_on": 2,
    "phone_chg": 2,
    "lookdown": 3,
    "squint": 3,
    "near": 0,
    "others": 2,
    "light": 0,
    "valence": 3,
    "arousal": 3,
    "body": 2,
    "neck": 2,
    "hand_face": 2,
    "room_speech": 2,
    "room_laugh": 2,
    "room_sing": 2,
    "room_typing": 2,
    "mic_db": 1,
    "gaze_yaw": 1,
    "gaze_pitch": 1,
}
SUMS = ("keys", "clicks", "switches", "blinks", "pauses", "bksp", "mouse_px")
POSTURE = ("neck", "near", "pitch", "hand_face")
# every bucket field the summary reads by name, with the type it reads it as; other fields are
# aggregated generically (plugin_fields). Exec sensors may declare these only with this type.
FIELD_TYPES: dict[str, str] = {
    **dict.fromkeys((*MEANS, *SUMS, "mouse_s", "bob_bpm", "tempo", "hr"), "number"),
    **dict.fromkeys(("emotion", "titles", "win", "gaze_mon", "gaze_win"), "map"),
    "phone_app": "text",
    "typed": "typing label",
    "typed_mood": "typing concepts",
}
BUILTIN = frozenset(FIELD_TYPES) - {"typed_mood"}


def r(x: Any, n: int = 2) -> float | None:
    return None if x is None else round(float(x), n)


def _jx(k: str) -> str:
    """A bucket field as a number (booleans as 0/1); NULL when missing or of another type, so a
    plugin's wrongly typed value cannot break or skew a summary."""
    p = f"'$.\"{k}\"'"
    return f"(CASE WHEN json_type(data, {p}) IN ('integer', 'real', 'true', 'false') THEN json_extract(data, {p}) END)"


def _tx(k: str) -> str:
    """A bucket field as text; NULL when missing or of another type."""
    p = f"'$.\"{k}\"'"
    return f"(CASE WHEN json_type(data, {p}) = 'text' THEN json_extract(data, {p}) END)"


NUMERIC = "j.type IN ('integer', 'real')"  # json_each yields one null row for a null field


def _shares(store: Store, play_id: int, field: str, n: int, mean: bool = False) -> dict[str, float]:
    """Time or count shares of a dict-valued field: summed over buckets and normalised by the total
    (mean=False), or averaged over the buckets that have it (mean=True)."""
    each = f"FROM buckets b, json_each(b.data, '$.\"{field}\"') j WHERE b.play_id = ? AND {NUMERIC}"
    rows = store.q(
        f"SELECT j.key AS k, SUM(j.value) AS v {each} GROUP BY j.key ORDER BY v DESC",
        (play_id,),
    )
    if not rows:
        return {}
    if mean:
        nb = store.q(f"SELECT COUNT(DISTINCT b.id) AS n {each}", (play_id,))[0]["n"]
        return {x["k"]: r(x["v"] / nb) for x in rows[:n]}
    total = sum(x["v"] for x in rows) or 1
    return {x["k"]: r(x["v"] / total) for x in rows[:n]}


def _label_shares(store: Store, play_id: int, field: str, n: int) -> dict[str, float]:
    rows = store.q(
        f"SELECT {_tx(field)} AS v, COUNT(*) AS c FROM buckets WHERE play_id = ? AND v IS NOT NULL "
        "GROUP BY v ORDER BY c DESC",
        (play_id,),
    )
    total = sum(x["c"] for x in rows)
    return {x["v"]: r(x["c"] / total) for x in rows[:n]}


def synced(bob_bpm: float | None, tempo: float | None) -> bool:
    """Head bobbing at the music's tempo (or half / double)."""
    return bool(bob_bpm and tempo) and any(abs(bob_bpm - tempo * m) / (tempo * m) < 0.08 for m in (0.5, 1, 2))


def _unit(v: list[float]) -> list[float]:
    n = math.sqrt(sum(x * x for x in v)) + 1e-9
    return [x / n for x in v]


def typing_fold(rows: list[dict], decode: Callable[[list[float], int], list[str]] | None) -> dict | None:
    """The minutes typed during one play, folded together: topic words of the mean embedding (or
    the most common per-minute topic words without the model), mean concept scores, summed counts
    and label shares."""
    rows = [x for x in rows if x.get("concepts")]
    if not rows:
        return None
    embs = [x["emb"] for x in rows if x.get("emb")]
    if decode and embs:
        topic = decode(_unit([statistics.fmean(c) for c in zip(*embs, strict=True)]), 12)
    else:
        topic = [w for w, _ in Counter(w for x in rows for w in (x.get("topic") or [])).most_common(12)]
    names = rows[0]["concepts"].keys()
    concepts = {c: r(statistics.fmean(x["concepts"][c] for x in rows), 3) for c in names}
    return {
        "minutes": len(rows),
        "words": sum(x["words"] for x in rows),
        "topic": topic,
        "concepts": dict(sorted(concepts.items(), key=lambda kv: -kv[1])[:4]),
        "labels": dict(Counter(x["label"] for x in rows).most_common(3)),
        **{
            s: sum((x.get("stats") or {}).get(s, 0) for x in rows) for s in ("questions", "exclaims", "swears", "lines")
        },
    }


def day_start(now: float) -> float:
    return time.mktime(time.strptime(time.strftime("%Y-%m-%d", time.localtime(now)), "%Y-%m-%d"))


def posture(store: Store, s: Mapping[str, Any], now: float, min_ref: int = 60) -> dict[str, int] | None:
    """Where this stretch sits within today's range, as percentiles of today's at-desk buckets
    (needs about 10 minutes of today): low neck = slumped, high closeness = leaning in."""
    cols = ", ".join(f"{_jx(k)} AS {k}" for k in POSTURE)
    rows = store.q(f"SELECT {cols} FROM buckets WHERE t >= ? AND {_jx('face')} > 0", (day_start(now),))
    out = {}
    for k in POSTURE:
        ref = sorted(x[k] for x in rows if x[k] is not None)
        v = s.get(k)
        if v is not None and len(ref) >= min_ref:
            out[k] = int(100 * bisect_left(ref, v) / len(ref))
    return out or None


def summarize(
    store: Store,
    play: Mapping[str, Any],
    end: float,
    ended: str,
    *,
    music: dict | None = None,
    decode: Callable[[list[float], int], list[str]] | None = None,
) -> dict[str, Any]:
    pid = play["id"]
    cols = [f"AVG({_jx(k)}) AS {k}" for k in MEANS]
    cols += [f"SUM({_jx(k)}) AS sum_{k}" for k in SUMS]
    cols += [
        "COUNT(*) AS n",
        "SUM(dur) AS dur",
        f"MAX(COALESCE({_jx('bob')}, 0)) AS bob_max",
        f"AVG(CASE WHEN {_jx('keys')} IS NULL THEN NULL ELSE ({_jx('keys')} = 0 AND COALESCE({_jx('mouse_s')}, 0) = 0) "
        "END) AS idle_frac",
    ]
    a = dict(store.q(f"SELECT {', '.join(cols)} FROM buckets WHERE play_id = ?", (pid,))[0])
    mins = max((a["dur"] or 0) / 60, 1 / 60)
    per = store.q(
        f"SELECT {_jx('tempo')} AS tempo, {_jx('hr')} AS hr, {_jx('bob_bpm')} AS bob_bpm "
        "FROM buckets WHERE play_id = ?",
        (pid,),
    )
    tempos = [x["tempo"] for x in per if x["tempo"]]
    hrs = [x["hr"] for x in per if x["hr"]]
    emotion = {
        x["k"]: r(x["v"])
        for x in store.q(
            "SELECT j.key AS k, AVG(j.value) AS v FROM buckets b, json_each(b.data, '$.emotion') j "
            f"WHERE b.play_id = ? AND {NUMERIC} GROUP BY j.key",
            (pid,),
        )
    }
    apps = store.q(
        f"SELECT {_tx('phone_app')} AS v, COUNT(*) AS c FROM buckets WHERE play_id = ? AND v IS NOT NULL "
        "GROUP BY v ORDER BY c DESC LIMIT 2",
        (pid,),
    )

    def rate(k: str, nd: int = 0) -> float | None:
        v = a[f"sum_{k}"]
        return None if v is None else r(v / mins, nd)

    keys = a["sum_keys"]
    titles = _shares(store, pid, "titles", 3)
    s: dict[str, Any] = {
        **basics(store, play, end, ended),
        "kpm": rate("keys"),
        "cpm": rate("clicks"),
        "spm": rate("switches", 1),
        "idle_frac": r(a["idle_frac"]) if a["idle_frac"] is not None else None,
        "win": _shares(store, pid, "win", 3),
        "titles": list(titles),
        **{k: r(a[k], nd) if a[k] is not None else None for k, nd in MEANS.items()},
        "blinks_pm": rate("blinks", 1),
        "bob_max": r(a["bob_max"], 2) if a["n"] else None,
        "sync_frac": r(statistics.fmean(synced(x["bob_bpm"], x["tempo"]) for x in per)) if per else None,
        "tempo": r(statistics.median(tempos), 0) if tempos else None,
        "hr": r(statistics.median(hrs), 0) if hrs else None,
        "pauses_pm": rate("pauses", 1),
        "phone_apps": [x["v"] for x in apps],
        "emotion": emotion or None,
        "bksp_frac": r(a["sum_bksp"] / keys) if keys and a["sum_bksp"] is not None else None,
        "mouse_ppm": rate("mouse_px"),
        "typed": _label_shares(store, pid, "typed", 3),
        "gaze_mon": _shares(store, pid, "gaze_mon", 3, mean=True),
        "gaze_win": _shares(store, pid, "gaze_win", 3, mean=True),
        "music": {k: v for k, v in (music or {}).items() if k not in ("t", "secs", "videoId")} or None,
    }
    s["typing"] = typing_fold(store.typed_between(play["start"], end + 30), decode)
    s["posture"] = posture(store, s, end)
    s["sensors"] = plugin_fields(store, pid) or None
    return s


def basics(store: Store, play: Mapping[str, Any], end: float, ended: str) -> dict[str, Any]:
    """The play itself: track, timing, how it ended and the feedback on it (no sensor values)."""
    length, heard = play.get("length") or 0, play.get("heard") or 0
    return {
        "title": play["title"],
        "artist": play["artist"],
        "videoId": play.get("video_id"),
        "length": r(length, 0),
        "start": r(play["start"], 0),
        "end": r(end, 0),
        "heard": r(heard, 0),
        "heard_frac": r(heard / length) if length else None,
        "ended": ended,
        "feedback": store.feedback_for(play["id"]),
        "queued": bool(play.get("queued")),
        "tag": play.get("tag") or "",
        "why": play.get("why") or "",
        "end_reliability": play.get("end_reliability"),
    }


def _kind(json_type: str) -> str:
    return "number" if json_type in ("integer", "real", "true", "false") else json_type


def _aggregate(values: list[tuple[str, Any]]) -> Any:
    """One field's values over a play's buckets, as (SQLite JSON type, value): numbers their mean,
    text its most common value, maps the mean of each key over the buckets that have the field,
    lists the share of buckets each item is in. Values of a minority type are ignored."""
    kind = Counter(_kind(t) for t, _ in values).most_common(1)[0][0]
    vs = [v for t, v in values if _kind(t) == kind]
    if kind == "number":
        return r(statistics.fmean(float(v) for v in vs), 3)
    if kind == "text":
        return Counter(vs).most_common(1)[0][0]
    if kind == "object":
        maps = [m for m in map(json.loads, vs) if isinstance(m, dict)]
        sums: Counter[str] = Counter()
        for m in maps:
            for k, x in m.items():
                if isinstance(x, int | float) and not isinstance(x, bool):
                    sums[k] += x
        return {k: r(x / len(maps), 3) for k, x in sorted(sums.items(), key=lambda kv: -kv[1])} or None
    if kind == "array":
        lists = [x for x in map(json.loads, vs) if isinstance(x, list)]
        items = Counter(i for x in lists for i in {i for i in x if isinstance(i, str | int | float)})
        return {str(k): r(n / len(lists)) for k, n in items.most_common(5)} or None
    return None


def plugin_fields(store: Store, play_id: int) -> dict[str, dict[str, Any]]:
    """Per-play aggregates of the stored fields the fixed summary above does not cover (exec
    sensors' fields, face blendshapes and the like), by sensor, so they outlive the buckets'
    aggregated retention. See _aggregate for how each type is folded."""
    owner = {f: sensor for f, (sensor, ret) in store.fields().items() if ret != "discarded" and f not in BUILTIN}
    if not owner:
        return {}
    values: dict[str, list[tuple[str, Any]]] = {}
    for x in store.q(
        "SELECT j.key AS k, j.type AS t, j.value AS v FROM buckets b, json_each(b.data) j WHERE b.play_id = ?",
        (play_id,),
    ):
        if x["k"] in owner and x["t"] != "null":
            values.setdefault(x["k"], []).append((x["t"], x["v"]))
    out: dict[str, dict[str, Any]] = {}
    for f, vs in sorted(values.items()):
        if (agg := _aggregate(vs)) is not None:
            out.setdefault(owner[f], {})[f] = agg
    return dict(sorted(out.items()))


# every key summarize() returns; imported summaries keep only these
SUMMARY_KEYS = frozenset(
    (
        *("title", "artist", "videoId", "length", "start", "end", "heard", "heard_frac", "ended", "feedback"),
        *("queued", "tag", "why", "kpm", "cpm", "spm", "idle_frac", "win", "titles", "blinks_pm", "bob_max"),
        *("sync_frac", "tempo", "hr", "pauses_pm", "phone_apps", "emotion", "bksp_frac", "mouse_ppm", "typed"),
        *("gaze_mon", "gaze_win", "music", "end_reliability", "typing", "posture", "sensors"),
        *MEANS,
    )
)


def fmt_posture(p: Mapping[str, int] | None) -> str:
    if not p:
        return ""
    names = {"neck": "neck height", "near": "closeness", "pitch": "head-down", "hand_face": "hand@face"}
    return " (vs today: " + ", ".join(f"{names[k]} p{v}" for k, v in p.items()) + ")"


def fmt_fields(fields: Mapping[str, Any]) -> str:
    """Generically aggregated fields: `name value`, maps and lists as their top three entries."""
    out = []
    for k, v in fields.items():
        if isinstance(v, dict):
            v = "{" + ", ".join(f"{a} {b}" for a, b in list(v.items())[:3]) + "}"
        out.append(f"{k} {v}")
    return " ".join(out)


# fields of the optional summary sections: a section is shown when any of its sensors reported
MORE = ("lookdown", "valence", "body", "room_speech", "mic_db", "bksp_frac", "mouse_ppm", "phone_chg")


def fmt_summary(s: Mapping[str, Any], describe: Callable[[dict | None], str] | None = None) -> str:
    """One line per track, as the prototype printed it (older imported rows lack some sections)."""
    win = " ".join(f"{k} {int(v * 100)}%" for k, v in (s.get("win") or {}).items())
    face = (
        "no cam"
        if s.get("face") is None
        else (
            f"face {int(s['face'] * 100)}% smile {s['smile']} frown {s['frown']} browup {s['browup']} jaw {s['jaw']} "
            f"yaw {s['yaw']} pitch {s['pitch']} blinks/min {s['blinks_pm']} bob {s['bob']} (max {s['bob_max']}) "
            f"sync {s['sync_frac']}"
        )
    )
    q = "agent pick" if s.get("queued") else "NOT an agent pick"
    tag = f" tag={s['tag']}" if s.get("tag") else ""
    fb = f" feedback={','.join(s['feedback'])}" if s.get("feedback") else ""
    emo = s.get("emotion")
    top = ", ".join(f"{k} {v}" for k, v in sorted(emo.items(), key=lambda kv: -kv[1])[:2]) if emo else None
    g = s.get
    more = (
        f" | gaze down {g('lookdown')} squint {g('squint')} near {g('near')}px others {g('others')} light {g('light')}"
        f" | face valence {g('valence')} arousal {g('arousal')} ({top})"
        f" | body {g('body')} neck {g('neck')} hand@face {g('hand_face')}{fmt_posture(g('posture'))}"
        f" | room speech {g('room_speech')} laugh {g('room_laugh')} sing {g('room_sing')} typing {g('room_typing')}"
        f" mic {g('mic_db')}dB"
        f" | backspace {g('bksp_frac')} mouse {g('mouse_ppm')}/min phone charging {g('phone_chg')}"
        if any(g(k) is not None for k in MORE)
        else ""
    )
    work = (
        f" | typing kind {g('typed')} | looking at {g('gaze_mon')} {g('gaze_win')}"
        f" (gaze yaw {g('gaze_yaw')} pitch {g('gaze_pitch')}) | titles {[t[:60] for t in g('titles') or []]}"
        if g("typed") or g("gaze_mon") or g("gaze_win") or g("titles")
        else ""
    )
    ty = s.get("typing")
    typing = (
        f" | typed {ty['words']} words over {ty['minutes']} min ({ty['labels']}), about: {' '.join(ty['topic'])}"
        f" | tone {ty['concepts']} | ? {ty['questions']} ! {ty['exclaims']} swears {ty['swears']}"
        if ty
        else ""
    )
    sensors = "".join(f" | {name}: {fmt_fields(fields)}" for name, fields in (s.get("sensors") or {}).items())
    music = f" || {describe(s['music']) if describe else s['music']}" if s.get("music") else ""
    return (
        f"{s['title']} — {s['artist']} [{q}{tag}] heard {mmss(s.get('heard'))}/{mmss(s.get('length'))} "
        f"ended={s.get('ended')}{fb} | "
        f"keys/min {s.get('kpm')} clicks/min {s.get('cpm')} switches/min {s.get('spm')} idle {s.get('idle_frac')} | "
        f"{win} | {face} | "
        f"tempo {s.get('tempo')} {s.get('dbfs')}dBFS | hr {s.get('hr')} (snr {s.get('hr_snr')}) | "
        f"typing iki {s.get('iki_ms')}ms cv {s.get('iki_cv')} pauses/min {s.get('pauses_pm')} | "
        f"phone on {s.get('phone_on')} {s.get('phone_apps')}{more}{work}{typing}{sensors}{music}"
    )
