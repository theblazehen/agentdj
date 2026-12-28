"""Learning from the play log: per-track reward, lanes, a Thompson-sampling bandit over lanes, and
N-of-1 permutation tests. Everything is recomputed from the play summaries on each call."""

from __future__ import annotations

import itertools
import math
import random
import time
from collections import defaultdict
from collections.abc import Mapping
from typing import Any

# Reward weights (see reward()).
W = {
    "like": 2.0,  # explicit like, once per track
    "said_pos": 1.5,  # 'said:' remark with a positive word
    "said_neg": -0.75,  # 'said:' remark asking for less of this
    "dislike": -2.0,  # explicit dislike, once per track
    "skip_early": -1.5,  # user skip within EARLY_S or before EARLY_FRAC heard
    "skip_late": -1.0,  # later skips: -0.2 + skip_late * (1 - heard_frac)
    "natural": 0.3,  # played to the end (heard_frac >= 0.5)
    "kpm_z": 0.25,  # per sd of keys/min above the rolling at-desk baseline
    "frown_z": -0.2,  # per sd of frown above baseline
    "smile_z": 0.15,  # per sd of smile above baseline
}
EARLY_S = 60
EARLY_FRAC = 0.25
Z_CLIP = 3.0
AWAY_FACE = 0.3  # below: the listener was away, behaviour says nothing
DESK_FACE = 0.5  # at or above: at the desk, behaviour terms count
DESK_KPM = 5.0  # typing at or above this counts as at-desk even when the camera angle misses the face
DESK_CPM = 3.0  # clicks/min at or above this also counts as at-desk
BEHAVIOUR_MIN_S = 60  # shorter plays give noisy per-track behaviour numbers
BASELINE_N = 20  # rolling baseline over this many previous at-desk tracks
BASELINE_MIN = 5
POSITIVE = ("banger", "nice", "love", "great", "good", "liked", "fire", "repeat")
NEGATIVE = ("too high", "different vibe", "genre change", "less ")
SKIPS = ("user_skip", "dislike_skip")
# Not the listener's verdict on their own: the agent skipping, or the player moving on for another
# reason. Scored only through explicit feedback on the track.
UNSCORED_ENDS = ("agent_skip", "skipped_via_player_controls", "error")

HALF_LIFE_H = 24.0  # recency weighting of bandit observations
TAU = 0.5  # how far a daypart's mean may sit from its lane's mean (reward units)
EXPLORE_EVERY = 5

# Discogs style -> {lane: share}. Parent genre fallbacks are in PARENT.
LANES = {
    "melodic": "melodic / synth electronic (Moderat, Bicep, Lane 8, Orbital, Jon Hopkins, techno, trance)",
    "house": "French / filter house, disco, vocal house (Daft Punk, Justice, Stardust, Royksopp)",
    "synthwave": "synthwave / darksynth / synth-pop (Kavinsky, Perturbator, Com Truise, M83)",
    "driving": "big beat, breaks, electro-rock, glitch, industrial, dnb (Prodigy, Glitch Mob, Pendulum)",
    "chill": "ambient / downtempo / trip-hop (Tycho, Bonobo, Nujabes, Khruangbin, Boards of Canada)",
    "indie": "alt / indie rock and indie-pop (Muse, Foo Fighters, Killers, Arctic Monkeys, MGMT)",
    "punk": "pop-punk / emo / post-hardcore (Jimmy Eat World, Rise Against, La Dispute)",
    "heavy": "nu-metal / heavy (Linkin Park, Evanescence, Celldweller)",
    "hiphop": "vocal hip-hop (Lupe Fiasco, Beastie Boys)",
}
STYLE = {
    "Techno": {"melodic": 1},
    "Minimal Techno": {"melodic": 1},
    "Deep Techno": {"melodic": 1},
    "Tech Trance": {"melodic": 1},
    "Trance": {"melodic": 1},
    "Hard Trance": {"melodic": 1},
    "Hands Up": {"melodic": 1},
    "Progressive House": {"melodic": 1},
    "Progressive Breaks": {"melodic": 1},
    "Progressive Trance": {"melodic": 1},
    "Tech House": {"melodic": 1},
    "IDM": {"melodic": 1},
    "Experimental": {"melodic": 1},
    "Synthwave": {"synthwave": 1},
    "Darkwave": {"synthwave": 1},
    "Vaporwave": {"synthwave": 1},
    "Synth-pop": {"synthwave": 0.5, "indie": 0.5},
    "Chillwave": {"synthwave": 0.5, "chill": 0.5},
    "Chiptune": {"synthwave": 0.5, "house": 0.5},
    "Italo-Disco": {"synthwave": 1},
    "Big Beat": {"driving": 1},
    "Breakbeat": {"driving": 1},
    "Breaks": {"driving": 1},
    "Dubstep": {"driving": 1},
    "Glitch": {"driving": 1},
    "Grime": {"driving": 1},
    "Hardstyle": {"driving": 1},
    "Rhythmic Noise": {"driving": 1},
    "Bass Music": {"driving": 1},
    "Electro House": {"driving": 0.5, "house": 0.5},
    "Hardcore": {"driving": 1},
    "Ambient": {"chill": 1},
    "Downtempo": {"chill": 1},
    "Trip Hop": {"chill": 1},
    "Future Jazz": {"chill": 1},
    "Instrumental": {"chill": 1},
    "Jazzy Hip-Hop": {"chill": 1},
    "Lo-Fi": {"chill": 1},
    "Afrobeat": {"chill": 1},
    "Neo Soul": {"chill": 1},
    "Soul": {"chill": 1},
    "Funk": {"house": 1},
    "Disco": {"house": 1},
    "Nu-Disco": {"house": 1},
    "Freestyle": {"house": 1},
    "K-pop": {"indie": 1},
    "Dance-pop": {"indie": 1},
    "Pop Rock": {"indie": 1},
    "Indie Pop": {"indie": 1},
    "Alternative Rock": {"indie": 1},
    "Indie Rock": {"indie": 1},
    "Garage Rock": {"indie": 1},
    "Stoner Rock": {"indie": 1},
    "Blues Rock": {"indie": 1},
    "Post-Punk": {"indie": 1},
    "Dream Pop": {"indie": 1},
    "Math Rock": {"indie": 1},
    "Post Rock": {"indie": 1},
    "Hard Rock": {"indie": 0.5, "heavy": 0.5},
    "Punk": {"punk": 0.6, "indie": 0.4},
    "Pop Punk": {"punk": 1},
    "Emo": {"punk": 1},
    "Melodic Hardcore": {"punk": 1},
    "Post-Hardcore": {"punk": 1},
    "Screamo": {"punk": 1},
    "Nu Metal": {"heavy": 1},
    "Metalcore": {"heavy": 1},
    "Gothic Metal": {"heavy": 1},
}
HOUSE = {
    "House",
    "Deep House",
    "Garage House",
    "Euro House",
    "Acid House",
    "New Beat",
    "Tropical House",
    "Bassline",
    "French House",
    "Disco House",
}
PARENT = {
    "Electronic": {"melodic": 1},
    "Rock": {"indie": 1},
    "Pop": {"indie": 1},
    "Funk / Soul": {"house": 1},
    "Hip Hop": {"hiphop": 1},
}


def active_input(track: Mapping[str, Any]) -> bool:
    """Keyboard or mouse activity high enough to prove the listener is at the desk."""
    return (track.get("kpm") or 0) >= DESK_KPM or (track.get("cpm") or 0) >= DESK_CPM


def at_desk(track: Mapping[str, Any]) -> bool:
    """At the desk by camera coverage or by active keyboard/mouse input."""
    return (track.get("face") or 0) >= DESK_FACE or active_input(track)


def baselines(tracks: list[dict], kpm_valid_after: float = 0.0) -> list[dict]:
    """Per track, {metric: (mean, sd)} over the previous BASELINE_N at-desk tracks (metrics with
    fewer than BASELINE_MIN observations are left out)."""
    hist: dict[str, list[float]] = defaultdict(list)
    out = []
    for t in tracks:
        b = {}
        for k, xs in hist.items():
            xs = xs[-BASELINE_N:]
            if len(xs) >= BASELINE_MIN:
                m = sum(xs) / len(xs)
                b[k] = (m, math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1)))
        out.append(b)
        if (t.get("heard") or 0) >= BEHAVIOUR_MIN_S:
            if (t.get("face") or 0) >= DESK_FACE:
                for k in ("frown", "smile"):
                    if t.get(k) is not None:
                        hist[k].append(t[k])
            if at_desk(t) and t.get("kpm") is not None and t["start"] >= kpm_valid_after:
                hist["kpm"].append(t["kpm"])
    return out


def reward(track: Mapping[str, Any], baseline: Mapping | None = None, kpm_valid_after: float = 0.0) -> float | None:
    """Scalar reward for one play summary, or None when it says nothing.

    Explicit feedback (each counted once per track):
      like +2.0; 'said:' remark containing a POSITIVE word +1.5, a NEGATIVE phrase -0.75;
      dislike -2.0.
    How it ended:
      user_skip / dislike_skip: -1.5 if within the first 60 s or before 25% heard, else
      -0.2 - 1.0 * (1 - heard_frac) (a skip at 90% costs -0.3);
      natural end with at least half heard +0.3;
      agent_skip / skipped_via_player_controls / error: nothing, and None without explicit feedback.
    Behaviour, only when at the desk (face >= 0.5) for at least 60 s, as z-scores against the
    rolling baseline of the previous 20 at-desk tracks, clipped to +-3:
      keys/min +0.25 per sd (only for plays after kpm_valid_after);
      frown -0.2 per sd; smile +0.15 per sd.
    Away (face < 0.3) with no explicit feedback and no user skip -> None.
    """
    fb = [f.lower() for f in track.get("feedback") or []]
    said = [f[5:] for f in fb if f.startswith("said:")]
    r = 0.0
    explicit = False
    if "like" in fb:
        r += W["like"]
        explicit = True
    if "dislike" in fb:
        r += W["dislike"]
        explicit = True
    if any(w in s for s in said for w in POSITIVE):
        r += W["said_pos"]
        explicit = True
    if any(w in s for s in said for w in NEGATIVE):
        r += W["said_neg"]
        explicit = True
    ended = track.get("ended")
    if ended in UNSCORED_ENDS and not explicit:
        return None
    heard = track.get("heard") or 0
    frac = track.get("heard_frac") or 0
    if ended in SKIPS:
        r += W["skip_early"] if heard < EARLY_S or frac < EARLY_FRAC else -0.2 + W["skip_late"] * (1 - frac)
    elif ended == "natural" and frac >= 0.5:
        r += W["natural"]
    face = track.get("face") or 0
    desk = at_desk(track)
    if face < AWAY_FACE and not active_input(track) and not explicit and ended not in SKIPS:
        return None
    if heard >= BEHAVIOUR_MIN_S and baseline:
        if desk and "kpm" in baseline and track.get("kpm") is not None and track["start"] >= kpm_valid_after:
            m, sd = baseline["kpm"]
            if sd > 0:
                r += W["kpm_z"] * max(-Z_CLIP, min(Z_CLIP, (track["kpm"] - m) / sd))
        if face >= DESK_FACE:
            for k, w in (("frown", W["frown_z"]), ("smile", W["smile_z"])):
                if k not in baseline or track.get(k) is None:
                    continue
                m, sd = baseline[k]
                if sd > 0:
                    r += w * max(-Z_CLIP, min(Z_CLIP, (track[k] - m) / sd))
    return round(r, 3)


def lane(x: Mapping[str, Any], features: Mapping[str, dict]) -> str | None:
    """Lane for a play summary (its `music`, else the features cache by videoId) or a features
    dict. Scores lanes by the top-3 Discogs style probabilities through STYLE, with the ambiguous
    styles resolved by audio features:
      Electro: driving if aggressive >= 0.65, else half house / half synthwave.
      House styles: house if voice >= 0.3, else melodic (instrumental house = melodic).
      Drum n Bass / Halftime / Jungle: driving if aggressive >= 0.4, else melodic.
      Industrial / EBM: driving when electronic >= 0.5, else heavy.
      Hip Hop styles: hiphop when voice >= 0.7, else chill.
      Other metal styles -> heavy; unknown styles fall back to their parent genre.
    Then: Emo >= 0.2, or Pop Punk / Melodic Hardcore anywhere in the top 3 -> punk; relaxed >= 0.6
    with aggressive < 0.15 -> chill. None when the track has no features."""
    f = x.get("music") or x
    if "genres" not in f:
        f = features.get(x.get("videoId") or "")
    if not f or "genres" not in f:
        return None
    ag, voice, el = f["aggressive"], f["voice"], f["electronic"]
    score: dict[str, float] = defaultdict(float)
    for name, p in f["genres"]:
        parent, _, style = name.partition("---")
        if style == "Electro":
            share = {"driving": 1} if ag >= 0.65 else {"house": 0.5, "synthwave": 0.5}
        elif style in HOUSE:
            share = {"house": 1} if voice >= 0.3 else {"melodic": 1}
        elif style in ("Drum n Bass", "Halftime", "Jungle"):
            share = {"driving": 1} if ag >= 0.4 else {"melodic": 1}
        elif style in ("Industrial", "EBM"):
            share = {"driving": 1} if el >= 0.5 else {"heavy": 1}
        elif parent == "Hip Hop" and style not in STYLE:
            share = {"hiphop": 1} if voice >= 0.7 else {"chill": 1}
        elif style in STYLE:
            share = STYLE[style]
        elif "Metal" in style:
            share = {"heavy": 1}
        else:
            share = PARENT.get(parent, {"chill": 1})
        for k, s in share.items():
            score[k] += p * s
    if f["relaxed"] >= 0.6 and ag < 0.15:
        return "chill"
    styles = {name.partition("---")[2]: p for name, p in f["genres"]}
    if styles.get("Emo", 0) >= 0.2 or "Pop Punk" in styles or "Melodic Hardcore" in styles:
        return "punk"
    return max(score, key=lambda k: score[k])


def daypart(t: float) -> str:
    h = time.localtime(t).tm_hour
    if 5 <= h < 12:
        return "morning"
    if 12 <= h < 17:
        return "afternoon"
    if 17 <= h < 22:
        return "evening"
    return "night"  # 22:00 to 04:59, across midnight


def posteriors(rows: list[tuple[dict, float | None, str | None]], context: tuple[str, bool], now: float) -> dict:
    """Gaussian posterior of the mean reward per lane for one context (daypart, at desk).

    Observations are recency-weighted (half-life HALF_LIFE_H). Hierarchy: global mean -> lane mean
    (prior worth one observation) -> lane in this context (prior = lane posterior widened by TAU).
    Observation sd is the pooled sd of all rewards."""
    obs = []
    for t, r, ln in rows:
        if r is None or ln is None:
            continue
        w = 0.5 ** ((now - t["start"]) / 3600 / HALF_LIFE_H)
        ctx = (daypart(t["start"]), at_desk(t))
        obs.append((ln, ctx, r, w))
    wsum = sum(o[3] for o in obs)
    mu0 = sum(o[2] * o[3] for o in obs) / wsum if wsum else 0.0
    var = max(0.25, sum(o[3] * (o[2] - mu0) ** 2 for o in obs) / wsum) if wsum else 1.0
    out = {}
    for ln in LANES:
        mine = [o for o in obs if o[0] == ln]
        prec = 1 / var + sum(o[3] for o in mine) / var
        m = (mu0 / var + sum(o[2] * o[3] for o in mine) / var) / prec
        here = [o for o in mine if o[1] == context]
        p0 = 1 / (1 / prec + TAU**2)
        cprec = p0 + sum(o[3] for o in here) / var
        cm = (m * p0 + sum(o[2] * o[3] for o in here) / var) / cprec
        out[ln] = {"mean": cm, "sd": 1 / math.sqrt(cprec), "n": len(here), "n_lane": len(mine), "lane_mean": m}
    return out


def suggest(post: Mapping[str, dict], rng: random.Random | None = None) -> tuple[dict[str, float], str, str]:
    """One Thompson draw per lane; returns (draws, best lane, exploratory alternative). The
    alternative is the least-known other lane that could still beat the best one's mean."""
    rng = rng or random.Random()
    draws = {ln: rng.gauss(p["mean"], p["sd"]) for ln, p in post.items()}
    best = max(draws, key=lambda k: draws[k])
    others = [ln for ln in post if ln != best]
    plausible = [ln for ln in others if post[ln]["mean"] + 2 * post[ln]["sd"] > post[best]["mean"]] or others
    return draws, best, max(plausible, key=lambda ln: post[ln]["sd"])


class BanditLearner:
    def __init__(self, config: Mapping[str, Any] | None = None) -> None:
        self.kpm_valid_after = float(dict(config or {}).get("kpm_valid_after", 0.0))

    def scored(self, plays: list[dict], features: Mapping[str, dict]) -> list[tuple[dict, float | None, str | None]]:
        """(play, reward, lane) for every play, oldest first."""
        bases = baselines(plays, self.kpm_valid_after)
        return [(t, reward(t, b, self.kpm_valid_after), lane(t, features)) for t, b in zip(plays, bases, strict=True)]

    def lanes(
        self,
        plays: list[dict],
        features: Mapping[str, dict],
        context: tuple[str, bool],
        now: float,
        rng: random.Random | None = None,
    ) -> dict:
        post = posteriors(self.scored(plays, features), context, now)
        draws, best, alt = suggest(post, rng)
        return {
            "context": {"daypart": context[0], "at_desk": context[1]},
            "lanes": [
                {"lane": ln, **p, "draw": draws[ln]} for ln, p in sorted(post.items(), key=lambda kv: -kv[1]["mean"])
            ],
            "suggested": best,
            "suggested_text": LANES[best],
            "explore": alt,
            "explore_text": LANES[alt],
            "explore_every": EXPLORE_EVERY,
        }

    def ntest(
        self,
        plays: list[dict],
        features: Mapping[str, dict],
        tag_a: str,
        tag_b: str,
        metric: str = "reward",
        n_perm: int = 20000,
        seed: int = 0,
    ) -> dict:
        """Difference in mean `metric` between plays tagged tag_a and tag_b (a trailing '*' matches a
        tag prefix), with a two-sided permutation p-value (exact when the number of splits is at
        most n_perm). metric 'reward' uses reward(); 'kpm' uses keys/min of valid at-desk plays
        heard for at least 60 s."""
        rows = self.scored(plays, features)

        def value(t: dict, r: float | None) -> float | None:
            if metric == "reward":
                return r
            if metric == "kpm":
                ok = (t.get("face") or 0) >= DESK_FACE and (t.get("heard") or 0) >= BEHAVIOUR_MIN_S
                return t.get("kpm") if ok and t["start"] >= self.kpm_valid_after else None
            raise ValueError(f"unknown metric {metric}")

        def match(tag: str, want: str) -> bool:
            return tag.startswith(want[:-1]) if want.endswith("*") else tag == want

        a = [v for t, r, _ in rows if match(t.get("tag", ""), tag_a) and (v := value(t, r)) is not None]
        b = [v for t, r, _ in rows if match(t.get("tag", ""), tag_b) and (v := value(t, r)) is not None]
        res: dict[str, Any] = {
            "metric": metric,
            "tag_a": tag_a,
            "tag_b": tag_b,
            "n_a": len(a),
            "n_b": len(b),
            "mean_a": None,
            "mean_b": None,
            "effect": None,
            "p": None,
        }
        if not a or not b:
            return res
        res["mean_a"], res["mean_b"] = sum(a) / len(a), sum(b) / len(b)
        obs = res["mean_a"] - res["mean_b"]
        pool, k = a + b, len(a)
        total = sum(pool)
        if math.comb(len(pool), k) <= n_perm:
            hits = n = 0
            splits: Any = itertools.combinations(pool, k)
        else:
            hits = n = 1  # the observed split counts as one of the permutations
            rng = random.Random(seed)
            splits = (rng.sample(pool, k) for _ in range(n_perm))
        for s in splits:
            sa = sum(s)
            d = sa / k - (total - sa) / (len(pool) - k)
            hits += abs(d) >= abs(obs) - 1e-12
            n += 1
        res["effect"], res["p"] = obs, hits / n
        return res
