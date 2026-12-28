"""Anti-collapse candidate slate: diverse, texture-filtered suggestions drawn from the store
(and optional external play history) with true-RNG pacing, so the agent curates instead of
collapsing toward pretraining popularity defaults.

Pure Python (stdlib only); never touches the player or catalog directly.
"""

from __future__ import annotations

import json
import math
import random
import re
from collections import Counter, defaultdict
from collections.abc import Collection, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from agentdj.analyzers.essentia import decode_embedding
from agentdj.learners.bandit import LANES, BanditLearner, lane
from agentdj.learners.contextual import ContextualBandit, history_count_map
from agentdj.plugins import artist_keys

if TYPE_CHECKING:
    from agentdj.sessions import SessionGraph
# Scalar acoustic features used for similarity when EffNet embeddings are not cached yet.
# Values are (key, center, scale) for z-like normalization into a comparable unit vector.
SCALAR_SPEC: tuple[tuple[str, float, float], ...] = (
    ("hf", 0.018, 0.015),
    ("flat", 0.030, 0.025),
    ("centroid", 520.0, 260.0),
    ("aggressive", 0.42, 0.28),
    ("relaxed", 0.38, 0.26),
    ("happy", 0.38, 0.25),
    ("sad", 0.22, 0.20),
    ("party", 0.62, 0.30),
    ("dance", 0.80, 0.24),
    ("voice", 0.72, 0.25),
    ("dark", 0.42, 0.28),
    ("acoustic", 0.16, 0.24),
    ("electronic", 0.65, 0.36),
    ("valence", 4.8, 1.1),
    ("arousal", 5.7, 1.0),
    ("bpm", 115.0, 26.0),
    ("vocal_frac", 0.68, 0.28),
)

_CHANNEL_NOISE = re.compile(r"(?:\s*-\s*Topic$|\s+Official$|\s+Music$|VEVO$)", re.IGNORECASE)
_VIDEO_HINTS = re.compile(
    r"\b(?:how to|review|unboxing|explained|podcast|interview|trailer|gameplay|stream|vod|"
    r"tutorial|speedrun|world record|tier list|reacts to|reaction|episode \d+|ep\.\s*\d+|"
    r"highlights|vlog|documentary|teardown|benchmark|linus|hardware)\b",
    re.IGNORECASE,
)


def _dot(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


def _unit(v: list[float]) -> list[float] | None:
    norm = math.sqrt(sum(x * x for x in v))
    return [x / norm for x in v] if norm > 1e-12 else None


def scalar_vector(f: Mapping[str, Any]) -> list[float] | None:
    """Standardized unit vector from scalar Essentia features (fallback when effnet_b64 is absent)."""
    vec: list[float] = []
    present = 0
    for key, center, scale in SCALAR_SPEC:
        val = f.get(key)
        if isinstance(val, (int, float)):
            vec.append((float(val) - center) / scale)
            present += 1
        else:
            vec.append(0.0)
    return _unit(vec) if present >= 5 else None


def audio_similarity(f1: Mapping[str, Any], f2: Mapping[str, Any]) -> float | None:
    """Cosine similarity in [-1, 1] between two feature dicts. Prefers 1280-d EffNet embeddings
    when both tracks have them, falling back to standardized scalar features."""
    e1, e2 = decode_embedding(f1), decode_embedding(f2)
    if e1 is not None and e2 is not None and len(e1) == len(e2):
        return _dot(e1, e2)
    v1, v2 = scalar_vector(f1), scalar_vector(f2)
    if v1 is not None and v2 is not None:
        return _dot(v1, v2)
    return None


def normalize_channel(channel: str) -> str:
    """Collapse YouTube channel variants like 'BadflowerVEVO' or 'Ren - Topic' to a clean artist."""
    s = _CHANNEL_NOISE.sub("", (channel or "").strip()).strip()
    return s


def _looks_like_music(entry: Mapping[str, Any]) -> bool:
    """Filter obvious non-music YouTube videos out of mixed Takeout history exports."""
    title = str(entry.get("title") or "")
    ch = str(entry.get("channel") or "")
    if not title or not ch or entry.get("removed"):
        return False
    svc = str(entry.get("svc") or "")
    if svc == "YouTube Music" or ch.endswith(" - Topic") or ch.lower().endswith("vevo"):
        return True
    if _VIDEO_HINTS.search(title):
        return False
    # Plain YouTube entries: keep songs with typical "Artist - Title" or music video markers,
    # or short clean titles without question/clickbait phrasing.
    return len(title) <= 90


def load_history_cuts(
    path: str | Path,
    min_plays: int = 4,
) -> list[dict[str, Any]]:
    """Aggregate an external YouTube Music Takeout plays.jsonl into deduplicated track counts.

    Returns rows sorted by play count descending: {videoId, title, artist, plays}.
    """
    p = Path(path).expanduser()
    if not p.is_file():
        return []
    by_key: dict[tuple[str, str], Counter[str]] = defaultdict(Counter)
    display: dict[tuple[str, str], tuple[str, str]] = {}
    totals: Counter[tuple[str, str]] = Counter()
    with p.open(encoding="utf-8", errors="ignore") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not _looks_like_music(d):
                continue
            vid = d.get("videoId")
            if not isinstance(vid, str) or len(vid) != 11:
                continue
            art = normalize_channel(str(d.get("channel") or ""))
            title = str(d.get("title") or "").strip()
            if not art or not title:
                continue
            k = (art.casefold(), title.casefold())
            totals[k] += 1
            by_key[k][vid] += 1
            display.setdefault(k, (art, title))
    out = []
    for k, n in totals.most_common():
        if n < min_plays:
            break
        art, title = display[k]
        vid = by_key[k].most_common(1)[0][0]
        out.append({"videoId": vid, "title": title, "artist": art, "plays": n})
    return out


def texture_ok(f: Mapping[str, Any] | None, max_hf: float | None, max_flat: float | None) -> bool:
    if not f or f.get("error"):
        return True
    if max_hf is not None and isinstance(f.get("hf"), (int, float)) and f["hf"] > max_hf:
        return False
    return not (max_flat is not None and isinstance(f.get("flat"), (int, float)) and f["flat"] > max_flat)


def fmt_slate_compact(slate: Mapping[str, Any]) -> str:
    """One-line slate summary suitable for appending to a track wake."""
    parts = [f"pacing={slate['pacing']} ({slate['pacing_why']})"]
    if (tw := slate.get("taste_weights")) and tw.get("n_obs", 0) >= 10:
        pos = ",".join(f"+{k}" for k, _ in tw.get("positive", [])[:2])
        neg = ",".join(f"-{k}" for k, _ in tw.get("negative", [])[:2])
        cue = " ".join(x for x in (pos, neg) if x)
        if cue:
            parts.append(f"lints={cue}")
    if capped := slate.get("capped_artists"):
        parts.append(f"daily-cap={', '.join(capped[:6])}")
    cands = []
    for c in slate["candidates"]:
        pred = f" LinTS {c['pred']['mean']:+.2f}" if c.get("pred") else ""
        cands.append(f"[{c['bucket']}] {c['title']} — {c['artist']} ({c['videoId']}{pred}: {c['reason']})")
    if cands:
        parts.append(" | ".join(cands))
    return "slate: " + " ; ".join(parts)


def _pick_pacing(recent_lanes: list[str], rng: random.Random) -> tuple[str, str]:
    """True-RNG pacing hint so the agent avoids symmetric A/B/A/B or fixed-length ruts."""
    streak = 0
    if recent_lanes:
        last = recent_lanes[-1]
        for ln in reversed(recent_lanes):
            if ln == last:
                streak += 1
            else:
                break
    if streak >= 3:
        weights = [("pivot", 0.65), ("probe", 0.25), ("ride", 0.10)]
        reason = f"{streak} tracks in '{recent_lanes[-1]}' lane"
    elif streak == 2:
        weights = [("ride", 0.35), ("pivot", 0.45), ("probe", 0.20)]
        reason = f"2 tracks in '{recent_lanes[-1]}' lane"
    else:
        weights = [("ride", 0.45), ("pivot", 0.30), ("probe", 0.25)]
        reason = "varied recent lanes"
    roll = rng.random()
    acc = 0.0
    mode = "pivot"
    for name, w in weights:
        acc += w
        if roll <= acc:
            mode = name
            break
    return mode, reason


def build_slate(
    plays: list[dict[str, Any]],
    features: Mapping[str, dict[str, Any]],
    tracks: Mapping[str, Mapping[str, Any]] | None = None,
    *,
    now: float,
    blocked: Collection[str] = (),
    exclude: Collection[str] = (),
    history_cuts: list[dict[str, Any]] | None = None,
    session_graph: SessionGraph | None = None,
    contextual: ContextualBandit | None = None,
    learner: BanditLearner | None = None,
    context: tuple[str, bool] = ("afternoon", True),
    n: int = 6,
    avoid_recent_h: float = 16.0,
    max_artist_per_day: int = 2,
    max_hf: float | None = 0.030,
    max_flat: float | None = 0.055,
    rng: random.Random | None = None,
) -> dict[str, Any]:
    """Assemble an anti-collapse candidate slate of up to `n` diverse, texture-gated tracks:
    liked-track neighbours, unplayed/dormant history deep cuts, and under-sampled lane probes,
    paired with an RNG pacing hint and daily artist-cap status."""
    rng = rng or random.Random()
    blocked_set = set(blocked)
    exclude_set = set(exclude)
    tracks = tracks or {}

    bad_vids: set[str] = set()
    recent_vids: set[str] = set()
    plays_7d: Counter[str] = Counter()
    artist_24h: Counter[str] = Counter()
    artist_all: Counter[str] = Counter()
    last_played: dict[str, float] = {}
    liked_plays: list[dict[str, Any]] = []
    meta_by_vid: dict[str, tuple[str, str]] = {}

    for vid, tr in tracks.items():
        if tr.get("title") and tr.get("artist"):
            meta_by_vid[vid] = (str(tr["title"]), str(tr["artist"]))

    for t in plays:
        vid = t.get("videoId")
        art = t.get("artist") or ""
        title = t.get("title") or ""
        if vid and title and art:
            meta_by_vid[vid] = (title, art)
        fb = [f.lower() for f in (t.get("feedback") or [])]
        if vid and ("dislike" in fb or t.get("ended") in ("user_skip", "dislike_skip")):
            bad_vids.add(vid)
        age = now - float(t.get("start") or 0)
        if vid:
            last_played[vid] = max(last_played.get(vid, 0.0), float(t.get("start") or 0))
            if age < avoid_recent_h * 3600:
                recent_vids.add(vid)
            if age < 7 * 86400:
                plays_7d[vid] += 1
        akeys = artist_keys(art)
        for ak in akeys:
            artist_all[ak] += 1
            if age < 86400:
                artist_24h[ak] += 1
        if vid and ("like" in fb or any("banger" in f for f in fb)) and vid not in bad_vids:
            liked_plays.append(t)

    capped_artists = {ak for ak, c in artist_24h.items() if max_artist_per_day > 0 and c >= max_artist_per_day}

    def eligible(vid: str, artist: str, used_vids: set[str], used_artists: set[str]) -> bool:
        if not vid or vid in bad_vids or vid in recent_vids or vid in exclude_set or vid in used_vids:
            return False
        akeys = artist_keys(artist)
        if akeys & blocked_set or akeys & capped_artists or akeys & used_artists:
            return False
        return texture_ok(features.get(vid), max_hf, max_flat)

    # Recent lane sequence (last 6 plays with a known lane) for pacing.
    recent_lanes: list[str] = []
    for t in plays[-8:]:
        ln = lane(t, features)
        if ln:
            recent_lanes.append(ln)
    pacing, pacing_why = _pick_pacing(recent_lanes, rng)

    hist_counts = history_count_map(history_cuts)
    sampled_w = contextual.sample_weights(rng) if contextual is not None else None

    def score_track(vid: str) -> dict[str, float] | None:
        if contextual is None:
            return None
        return contextual.predict(
            features.get(vid),
            history_plays=hist_counts.get(vid, 0),
            plays_7d=plays_7d[vid],
            sampled_w=sampled_w,
        )

    chosen: list[dict[str, Any]] = []
    used_vids: set[str] = set()
    used_artists: set[str] = set()

    def take(vid: str, title: str, artist: str, bucket: str, reason: str) -> None:
        f = features.get(vid) or {}
        ln = lane({"videoId": vid, "music": f}, features) if f else None
        chosen.append(
            {
                "videoId": vid,
                "title": title,
                "artist": artist,
                "bucket": bucket,
                "lane": ln,
                "hf": f.get("hf"),
                "flat": f.get("flat"),
                "pred": score_track(vid),
                "reason": reason,
            }
        )
        used_vids.add(vid)
        used_artists.update(artist_keys(artist))

    has_sessions = session_graph is not None and bool(session_graph.neighbors)
    # 1. Audio neighbours of explicitly liked tracks.
    n_like = max(1, n // (4 if has_sessions else 3))
    liked_seeds = []
    seen_seed: set[str] = set()
    for t in reversed(liked_plays):
        vid = t["videoId"]
        if vid not in seen_seed and vid in features and not features[vid].get("error"):
            liked_seeds.append(t)
            seen_seed.add(vid)
    if liked_seeds:
        scored_nbrs: list[tuple[float, str, str, str, str]] = []
        for vid, f in features.items():
            if f.get("error") or vid in seen_seed:
                continue
            title, artist = meta_by_vid.get(vid, ("", ""))
            if not title or not eligible(vid, artist, used_vids, used_artists):
                continue
            best_sim, best_seed = -2.0, ""
            for seed in liked_seeds[:8]:
                s = audio_similarity(f, features[seed["videoId"]])
                if s is not None and s > best_sim:
                    best_sim = s
                    best_seed = f"{seed['title']} — {seed['artist']}"
            if best_sim > 0.2:
                # Apply 7-day fatigue penalty and blend in LinTS Thompson draw when available.
                adj = best_sim / (1.0 + 0.35 * plays_7d[vid])
                if pr := score_track(vid):
                    adj += 0.15 * max(-1.5, min(1.5, pr["draw"]))
                scored_nbrs.append((adj, vid, title, artist, f"near liked {best_seed} (sim {best_sim:.2f})"))
        scored_nbrs.sort(key=lambda x: x[0], reverse=True)
        # Sample from top candidates rather than always taking the exact #1 deterministically.
        top_pool = scored_nbrs[: max(n_like * 4, 8)]
        rng.shuffle(top_pool)
        top_pool.sort(key=lambda x: x[0] + rng.uniform(-0.08, 0.08), reverse=True)
        for _, vid, title, artist, reason in top_pool:
            if sum(1 for c in chosen if c["bucket"] == "liked_neighbor") >= n_like:
                break
            if eligible(vid, artist, used_vids, used_artists):
                take(vid, title, artist, "liked_neighbor", reason)

    # 1b. Session co-listening neighbours (cultural transitions from timestamped history).
    if has_sessions and session_graph is not None:
        n_sess = max(1, n // 4)
        seed_ids: list[str] = []
        # Seed from current/most-recent plays and recent likes.
        for t in reversed(plays[-5:]):
            if (vid := t.get("videoId")) and vid not in seed_ids and vid not in bad_vids:
                seed_ids.append(vid)
        for t in reversed(liked_plays[-5:]):
            if (vid := t.get("videoId")) and vid not in seed_ids:
                seed_ids.append(vid)
        sess_hits = session_graph.query(seed_ids[:8], limit=max(n_sess * 12, 24))
        scored_sess: list[tuple[float, dict[str, Any]]] = []
        for hit in sess_hits:
            vid = hit["videoId"]
            if not eligible(vid, hit["artist"], used_vids, used_artists):
                continue
            s = hit["score"] / (1.0 + 0.35 * plays_7d[vid])
            if pr := score_track(vid):
                s += 0.15 * max(-1.5, min(1.5, pr["draw"]))
            scored_sess.append((s + rng.uniform(-0.06, 0.06), hit))
        scored_sess.sort(key=lambda x: x[0], reverse=True)
        for _, hit in scored_sess:
            if sum(1 for c in chosen if c["bucket"] == "session_neighbor") >= n_sess:
                break
            if eligible(hit["videoId"], hit["artist"], used_vids, used_artists):
                take(
                    hit["videoId"],
                    hit["title"],
                    hit["artist"],
                    "session_neighbor",
                    f"co-listened with {hit['seed']} ({hit['plays']} plays)",
                )

    # 2. History deep cuts: unplayed / dormant favourites from Takeout history or older plays.
    n_hist = max(1, n // (4 if has_sessions else 3))
    hist_pool: list[tuple[float, str, str, str, str]] = []
    if history_cuts:
        for row in history_cuts:
            vid, title, artist, n_plays = row["videoId"], row["title"], row["artist"], row["plays"]
            if not eligible(vid, artist, used_vids, used_artists):
                continue
            # Strongly favour artists the DJ has never played or tracks silent for 14+ days.
            akeys = artist_keys(artist)
            unheard_artist = not any(artist_all[ak] > 0 for ak in akeys)
            days_quiet = (now - last_played[vid]) / 86400 if vid in last_played else 999.0
            if not unheard_artist and days_quiet < 14.0:
                continue
            weight = math.log1p(n_plays) * (1.8 if unheard_artist else 1.0)
            tag = "new artist to DJ" if unheard_artist else f"silent {int(days_quiet)}d"
            hist_pool.append((weight, vid, title, artist, f"{n_plays} history plays ({tag})"))
    else:
        for vid, (title, artist) in meta_by_vid.items():
            if not eligible(vid, artist, used_vids, used_artists):
                continue
            days_quiet = (now - last_played[vid]) / 86400 if vid in last_played else 999.0
            if days_quiet >= 7.0:
                hist_pool.append((days_quiet, vid, title, artist, f"unheard for {int(days_quiet)}d"))
    if hist_pool:
        hist_pool.sort(key=lambda x: x[0], reverse=True)
        window = hist_pool[: max(n_hist * 12, 30)]
        rng.shuffle(window)
        for _, vid, title, artist, reason in window:
            if sum(1 for c in chosen if c["bucket"] == "deep_cut") >= n_hist:
                break
            if eligible(vid, artist, used_vids, used_artists):
                take(vid, title, artist, "deep_cut", reason)

    # 3. Under-sampled / exploratory lane probes to fill the remaining slots up to `n`.
    target_lanes: list[str] = []
    if learner is not None:
        info = learner.lanes(plays, features, context, now, rng=rng)
        # Rank lanes by uncertainty (sd) and low recent exposure, excluding the current streak lane.
        streak_lane = recent_lanes[-1] if len(recent_lanes) >= 2 and recent_lanes[-1] == recent_lanes[-2] else None
        ranked = sorted(
            info["lanes"],
            key=lambda x: (x["lane"] == streak_lane, -x["sd"], x["n_lane"]),
        )
        target_lanes = [x["lane"] for x in ranked]
    else:
        target_lanes = list(LANES)
        rng.shuffle(target_lanes)

    by_lane: dict[str, list[tuple[float, str, str, str]]] = defaultdict(list)
    for vid, f in features.items():
        if f.get("error"):
            continue
        title, artist = meta_by_vid.get(vid, ("", ""))
        if not title or not eligible(vid, artist, used_vids, used_artists):
            continue
        ln = lane({"videoId": vid, "music": f}, features)
        if not ln:
            continue
        freshness = 1.0 / (1.0 + 2.0 * plays_7d[vid])
        pr = score_track(vid)
        bonus = 0.25 * max(-1.5, min(1.5, pr["draw"])) if pr else 0.0
        by_lane[ln].append((freshness + bonus + rng.uniform(0, 0.30), vid, title, artist))

    for ln in target_lanes:
        if len(chosen) >= n:
            break
        cands = by_lane.get(ln)
        if not cands:
            continue
        cands.sort(key=lambda x: x[0], reverse=True)
        for _, vid, title, artist in cands:
            if eligible(vid, artist, used_vids, used_artists):
                take(vid, title, artist, "probe", f"under-sampled lane '{ln}'")
                break

    return {
        "pacing": pacing,
        "pacing_why": pacing_why,
        "recent_lanes": recent_lanes[-5:],
        "capped_artists": sorted(capped_artists),
        "taste_weights": contextual.weights_summary() if contextual is not None else None,
        "candidates": chosen,
    }
