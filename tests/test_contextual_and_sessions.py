import json
import random

from agentdj.learners.contextual import ContextualBandit, track_features
from agentdj.sessions import SessionGraph
from agentdj.slate import build_slate, fmt_slate_compact

NOW = 1_800_000_000.0
DAY = 86400.0


def _feat(**kw):
    base = {
        "hf": 0.010,
        "flat": 0.015,
        "centroid": 400.0,
        "aggressive": 0.40,
        "relaxed": 0.40,
        "dark": 0.60,
        "dance": 0.85,
        "electronic": 0.90,
        "acoustic": 0.05,
        "voice": 0.45,
        "vocal_frac": 0.50,
        "valence": 4.8,
        "arousal": 5.8,
        "genres": [["Electronic---Electro", 0.5]],
    }
    return {**base, **kw}


def _play(vid, artist, start, **kw):
    return {
        "videoId": vid,
        "title": vid,
        "artist": artist,
        "length": 220,
        "start": start,
        "ended": "natural",
        "heard": 220,
        "heard_frac": 1.0,
        "face": 0.8,
        "feedback": [],
        **kw,
    }


def test_contextual_bandit_learns_negative_hf_weight_and_uncertainty():
    plays = []
    feats = {}
    for i in range(12):
        # Clean dark tracks are liked; screechy high-hf tracks are disliked + skipped.
        vc, vs = f"clean0000{i:02d}", f"harsh0000{i:02d}"
        feats[vc] = _feat(hf=0.004, flat=0.006, dark=0.80)
        feats[vs] = _feat(hf=0.055, flat=0.085, dark=0.10)
        plays.append(_play(vc, "CleanArt", NOW - (12 - i) * 3600, feedback=["like"]))
        plays.append(
            _play(
                vs,
                "HarshArt",
                NOW - (12 - i) * 3600 + 60,
                ended="dislike_skip",
                heard=15,
                heard_frac=0.08,
                feedback=["dislike"],
            )
        )

    model = ContextualBandit.fit(plays, feats, NOW)
    summary = model.weights_summary()
    assert summary["n_obs"] == 24
    assert summary["weights"]["hf"] < -0.2
    assert summary["weights"]["flat"] < -0.2
    assert summary["weights"]["dark"] > 0.1

    p_clean = model.predict(_feat(hf=0.005, flat=0.006, dark=0.85))
    p_harsh = model.predict(_feat(hf=0.055, flat=0.085, dark=0.10))
    assert p_clean is not None and p_harsh is not None
    assert p_clean["mean"] > p_harsh["mean"] + 2.0

    # An unseen out-of-distribution acoustic track should carry higher epistemic uncertainty than a familiar one.
    p_ood = model.predict(_feat(hf=0.010, flat=0.015, acoustic=0.98, electronic=0.01, dance=0.05))
    assert p_ood is not None and p_ood["sd"] > p_clean["sd"]

    # Thompson weight samples differ across RNG seeds and produce valid draws.
    w1 = model.sample_weights(random.Random(1))
    w2 = model.sample_weights(random.Random(2))
    assert w1 != w2
    assert (
        model.predict(feats["clean000000"], sampled_w=w1)["draw"]
        != model.predict(feats["clean000000"], sampled_w=w2)["draw"]
    )
    assert track_features({"error": "failed"}) is None


def test_session_graph_separates_mood_sessions_and_ranks_co_listened_tracks(tmp_path):
    # Focus sessions: A <-> B <-> C co-listened together 5 times.
    # Separate acoustic sessions: X <-> Y <-> Z co-listened together 5 times, 3 hours apart.
    events = []
    t0 = 1_700_000_000.0
    for s in range(5):
        base = t0 + s * 86400
        for idx, (vid, title, art) in enumerate(
            [
                ("aaaaaaaaaa1", "Edge", "REZZ"),
                ("bbbbbbbbbb2", "Pursuit", "Gesaffelstein"),
                ("cccccccccc3", "Acid Rain", "Lorn"),
            ]
        ):
            events.append(
                {
                    "svc": "YouTube Music",
                    "t": base + idx * 240,
                    "videoId": vid,
                    "title": title,
                    "channel": f"{art} - Topic",
                }
            )
        base2 = base + 4 * 3600  # >30 min gap -> separate session
        for idx, (vid, title, art) in enumerate(
            [
                ("xxxxxxxxxx1", "Creep", "chloe moriondo"),
                ("yyyyyyyyyy2", "Juliet", "chloe moriondo"),
                ("zzzzzzzzzz3", "This Is Home", "Cavetown"),
            ]
        ):
            events.append(
                {"svc": "YouTube Music", "t": base2 + idx * 240, "videoId": vid, "title": title, "channel": art}
            )

    p = tmp_path / "plays.jsonl"
    p.write_text("\n".join(json.dumps(e) for e in events) + "\n")
    g = SessionGraph.from_jsonl(p)
    assert g.n_sessions == 10

    focus_nbrs = [h["videoId"] for h in g.query(["aaaaaaaaaa1"])]
    assert set(focus_nbrs) == {"bbbbbbbbbb2", "cccccccccc3"}
    assert "xxxxxxxxxx1" not in focus_nbrs

    acoustic_nbrs = [h["videoId"] for h in g.query(["xxxxxxxxxx1"])]
    assert set(acoustic_nbrs) == {"yyyyyyyyyy2", "zzzzzzzzzz3"}
    assert "aaaaaaaaaa1" not in acoustic_nbrs


def test_build_slate_includes_session_neighbors_and_lints_predictions():
    # Build a small session graph linking liked000001 -> sess_nbr001.
    events = []
    for s in range(4):
        base = NOW - (s + 5) * DAY
        events.append((base, "liked000001", "Edge", "REZZ"))
        events.append((base + 200, "sess_nbr001", "Anvil", "Lorn"))
    graph = SessionGraph.from_events(events)

    plays = [
        _play("liked000001", "REZZ", NOW - 2 * DAY, feedback=["like"]),
        _play(
            "harsh_bad01",
            "Harsh",
            NOW - 2 * DAY + 60,
            ended="dislike_skip",
            heard=10,
            heard_frac=0.05,
            feedback=["dislike"],
        ),
    ]
    tracks = {
        "liked000001": {"title": "Edge", "artist": "REZZ"},
        "sess_nbr001": {"title": "Anvil", "artist": "Lorn"},
        "audio_nbr01": {"title": "A New Error", "artist": "Moderat"},
    }
    feats = {
        "liked000001": _feat(hf=0.005, flat=0.007, dark=0.80),
        "harsh_bad01": _feat(hf=0.060, flat=0.090, dark=0.10),
        "sess_nbr001": _feat(hf=0.004, flat=0.005, dark=0.82),
        "audio_nbr01": _feat(hf=0.003, flat=0.004, dark=0.78),
    }
    contextual = ContextualBandit.fit(plays, feats, NOW)
    res = build_slate(
        plays,
        feats,
        tracks,
        now=NOW,
        session_graph=graph,
        contextual=contextual,
        n=6,
        rng=random.Random(7),
    )
    by_vid = {c["videoId"]: c for c in res["candidates"]}
    assert "sess_nbr001" in by_vid
    assert by_vid["sess_nbr001"]["pred"] is not None
    assert res["taste_weights"] is not None and res["taste_weights"]["n_obs"] == 2
    assert "LinTS" in fmt_slate_compact(res)
