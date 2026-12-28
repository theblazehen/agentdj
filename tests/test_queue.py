import random
import time

from agentdj.plugins import PlayerState, Track
from agentdj.queue import Adopt, Load, NeedFallback, Pick, Reresolve, artist_ok, fallback, is_video_id, plan_ahead

NOW = 1_800_000_000.0
PICK = Pick("ddddddddd-4", "Opus", "Eric Prydz", 540, "probe", "long build")
FB = {
    "videoId": "ccccccccc_3",
    "title": "Teardrop",
    "artist": "Massive Attack",
    "key": "Teardrop — Massive Attack",
    "tag": "fallback",
    "loaded_at": NOW - 60,
}


def playing(ahead=()):
    return PlayerState("playing", "Voodoo People — The Prodigy", 10, 245, "fake://cur", tuple(ahead))


# --- keep_ahead: the prototype's cases


def test_loads_the_agents_pick_when_it_is_not_ahead():
    assert plan_ahead(playing(), PICK, {}, set(), "aaaaaaaaaa1", NOW) == Load(PICK)


def test_agents_pick_replaces_a_loaded_fallback():
    assert plan_ahead(playing(["fake://fb"]), PICK, {"fake://fb": FB}, set(), None, NOW) == Load(PICK)


def test_nothing_to_do_when_the_pick_is_already_ahead():
    loaded = {"fake://opus": {**PICK.as_dict(), "key": PICK.key, "loaded_at": NOW - 60}}
    assert plan_ahead(playing(["fake://opus"]), PICK, loaded, set(), None, NOW) is None


def test_fallback_that_already_is_the_pick_is_adopted_not_reloaded():
    pick = Pick("ccccccccc_3", "Teardrop", "Massive Attack", 330, "", "asked for it")
    assert plan_ahead(playing(["fake://fb"]), pick, {"fake://fb": FB}, set(), None, NOW) == Adopt("fake://fb", pick)


def test_the_pick_queued_again_with_another_tag_is_adopted_not_reloaded():
    loaded = {"fake://opus": {**PICK.as_dict(), "key": PICK.key, "loaded_at": NOW - 60}}
    again = Pick(PICK.video_id, PICK.title, PICK.artist, PICK.length, "early-probe", "check the drop", 5)
    assert plan_ahead(playing(["fake://opus"]), again, loaded, set(), None, NOW) == Adopt("fake://opus", again)


def test_stale_stream_url_ahead_is_resolved_again():
    loaded = {"fake://opus": {**PICK.as_dict(), "key": PICK.key, "loaded_at": NOW - 5 * 3600}}
    action = plan_ahead(playing(["fake://opus"]), PICK, loaded, set(), None, NOW)
    assert isinstance(action, Reresolve) and action.pick.key == PICK.key


def test_a_new_pick_replaces_a_stale_entry_without_resolving_it_again():
    loaded = {"fake://fb": {**FB, "loaded_at": NOW - 5 * 3600}}
    assert plan_ahead(playing(["fake://fb"]), PICK, loaded, set(), None, NOW) == Load(PICK)


def test_stale_entry_that_failed_to_resolve_counts_as_nothing_ahead():
    loaded = {"fake://fb": {**FB, "loaded_at": NOW - 5 * 3600}}
    assert plan_ahead(playing(["fake://fb"]), None, loaded, {FB["videoId"]}, None, NOW) == NeedFallback()
    stale_pick = {"fake://opus": {**PICK.as_dict(), "key": PICK.key, "loaded_at": NOW - 5 * 3600}}
    assert plan_ahead(playing(["fake://opus"]), PICK, stale_pick, {PICK.video_id}, None, NOW) == NeedFallback()


def test_fallback_when_nothing_is_queued_and_nothing_ahead():
    assert plan_ahead(playing(), None, {}, set(), None, NOW) == NeedFallback()


def test_failed_pick_falls_back():
    assert plan_ahead(playing(), PICK, {}, {PICK.video_id}, None, NOW) == NeedFallback()


def test_pick_equal_to_current_track_is_not_loaded_again():
    st = PlayerState("playing", PICK.key, 10, 540, "fake://opus", ())
    assert plan_ahead(st, PICK, {}, set(), PICK.video_id, NOW) == NeedFallback()


def test_idle_player_has_nothing_ahead_even_with_finished_entries():
    st = PlayerState("stopped", None, 0, 0, None, ("fake://old",))
    assert plan_ahead(st, PICK, {"fake://old": {"videoId": PICK.video_id, "loaded_at": NOW}}, set(), None, NOW) == Load(
        PICK
    )


def test_tracks_are_told_apart_by_video_id_not_metadata():
    other = Pick("eeeeeeeeee5", "Teardrop", "Massive Attack", 330, "", "the live recording")
    assert plan_ahead(playing(["fake://fb"]), other, {"fake://fb": FB}, set(), None, NOW) == Load(other)
    same_title = PlayerState("playing", "Teardrop — Massive Attack", 10, 330, "fake://cur", ())
    assert plan_ahead(same_title, other, {}, set(), "ccccccccc_3", NOW) == Load(other)


def test_fallback_ahead_is_kept_while_nothing_is_queued():
    assert plan_ahead(playing(["fake://fb"]), None, {"fake://fb": FB}, set(), None, NOW) is None


# --- fallback pool


def _play(vid, start, **kw):
    return {
        "videoId": vid,
        "title": vid,
        "artist": "A",
        "length": 200,
        "start": start,
        "ended": "natural",
        "feedback": [],
        **kw,
    }


def test_fallback_pool_rules():
    day = 86400
    plays = [
        _play("liked", NOW - 2 * day, feedback=["like"]),
        _play("banger", NOW - 2 * day, feedback=["said: absolute banger"]),
        _play("focused", NOW - 2 * day, heard_frac=0.95, face=0.8, kpm=90),
        _play("unfocused", NOW - 2 * day, heard_frac=0.95, face=0.8, kpm=10),
        _play("skipped", NOW - 2 * day, feedback=["like"]),
        _play("skipped", NOW - 3 * day, ended="user_skip"),
        _play("disliked", NOW - 2 * day, feedback=["like", "dislike"]),
        _play("recent", NOW - 3600, feedback=["like"]),
    ]
    picked = {fallback(plays, NOW, rng=random.Random(i)).video_id for i in range(60)}
    assert picked == {"liked", "banger", "focused"}
    fb = fallback(plays, NOW, exclude={"liked", "banger"}, failed={"focused"})
    assert fb is None
    assert fallback(plays, NOW, exclude={"banger", "focused"}).tag == "fallback"


def test_fallback_prefers_this_time_of_day():
    hour = time.localtime(NOW).tm_hour
    near = NOW - 2 * 86400  # same hour two days ago
    far = near + 8 * 3600 if hour < 12 else near - 8 * 3600
    plays = [_play("near", near, feedback=["like"]), _play("far", far, feedback=["like"])]
    assert {fallback(plays, NOW, rng=random.Random(i)).video_id for i in range(30)} == {"near"}


def test_fallback_enforces_daily_artist_cap_and_texture_and_fatigue():
    day = 86400
    plays = [
        _play("cap1", NOW - 3600, artist="Capped", feedback=["like"]),
        _play("cap2", NOW - 7200, artist="Capped", feedback=["like"]),
        _play("cap3", NOW - 2 * day, artist="Capped", feedback=["like"]),
        _play("harsh", NOW - 2 * day, artist="Harsh", feedback=["like"]),
        _play("clean", NOW - 2 * day, artist="Clean", feedback=["like"]),
        _play("typing_hit", NOW - 2 * day, artist="Typist", heard_frac=0.95, face=0.05, kpm=110),
    ]
    feats = {
        "harsh": {"hf": 0.06, "flat": 0.09},
        "clean": {"hf": 0.01, "flat": 0.01},
        "typing_hit": {"hf": 0.01, "flat": 0.01},
    }
    picked = {
        fallback(
            plays, NOW, rng=random.Random(i), max_artist_per_day=2, features=feats, max_hf=0.035, max_flat=0.06
        ).video_id
        for i in range(60)
    }
    assert picked == {"clean", "typing_hit"}
    # If only the harsh track remains, fallback still returns it rather than stalling playback.
    only_harsh = fallback(
        plays,
        NOW,
        exclude={"clean", "typing_hit"},
        rng=random.Random(0),
        max_artist_per_day=2,
        features=feats,
        max_hf=0.035,
        max_flat=0.06,
    )
    assert only_harsh is not None and only_harsh.video_id == "harsh"

    # 7-day fatigue weighting favours fresh tracks over a track played 4 times this week.
    fatigue_plays = [
        _play("fresh", NOW - 8 * day, artist="Fresh", feedback=["like"]),
        *(_play("hammered", NOW - (i + 1) * day, artist="Hammer", feedback=["like"]) for i in range(4)),
    ]
    picks = [fallback(fatigue_plays, NOW, rng=random.Random(i)).video_id for i in range(120)]
    assert picks.count("fresh") > picks.count("hammered") * 3


# --- queue guards


def test_artist_guard():
    t = Track("aaaaaaaaaa1", "Voodoo People", ("The Prodigy",))
    assert artist_ok("voodoo people prodigy", t)
    assert not artist_ok("voodoo people", t)
    assert not artist_ok("the voodoo", t)  # "the" alone does not name an artist
    assert artist_ok("Prodigy", Track("x" * 11, "Firestarter", ("The Prodigy", "Keith Flint")))
    assert artist_ok("RØRY hurt myself", Track("x" * 11, "hurt myself", ("RØRY",)))
    assert artist_ok("Sigur Rós Hoppípolla", Track("x" * 11, "Hoppípolla", ("Sigur Rós",)))
    assert artist_ok("U2 One", Track("x" * 11, "One", ("U2",)))
    bootleg = Track("x" * 11, "Bring Me To Life (Bootleg)", ("xlout", "R3BEL"))
    assert not artist_ok("Evanescence Bring Me To Life Bootleg", bootleg)
    assert artist_ok("F.O.O.L MENTAL STATE", Track("x" * 11, "MENTAL STATE", ("F.O.O.L",)))
    assert artist_ok("fool mental state", Track("x" * 11, "MENTAL STATE", ("F.O.O.L",)))
    assert not artist_ok("F.O.O.L MENTAL STATE", Track("x" * 11, "Mental State", ("Someone Else",)))


def test_video_id_detection():
    assert is_video_id("dQw4w9WgXcQ") and is_video_id("a-b_c-d_e-f")
    assert not is_video_id("voodoo people") and not is_video_id("dQw4w9WgXcQx")


def test_fallback_never_picks_a_blocked_artist_alone_or_with_others():
    day = 86400
    plays = [
        _play("solo", NOW - 2 * day, feedback=["like"], artist="The Glitch Mob"),
        _play("collab", NOW - 2 * day, feedback=["like"], artist="Aja Volkman, the glitch mob"),
        _play("other", NOW - 2 * day, feedback=["like"], artist="Massive Attack"),
    ]
    picked = {fallback(plays, NOW, rng=random.Random(i), blocked={"the glitch mob"}).video_id for i in range(30)}
    assert picked == {"other"}
