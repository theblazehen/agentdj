"""The film's timing and words, shared by the textures, the 3D scene and the sound.

The conversation is written for the film, and the songs are NoCopyrightSounds releases. Times are seconds.
"""

FPS = 30
END = 30.0
FRAMES = round(END * FPS)
COLS = 34  # display characters per line

# (video_id, title, artist, length, position, why, key, bpm, valence, arousal, vocal_frac)
TRACKS = {
    "a": (
        "blank",
        "Blank",
        "Disfigure",
        209.0,
        30.0,
        "Picking up where yesterday left off: loud and fast.",
        "B minor",
        140,
        5.7,
        6.5,
        0.70,
    ),
    "b": (
        "ht",
        "Heroes Tonight",
        "Janji, Johnning",
        208.0,
        0.0,
        "Too much for just waking up. Something lighter, with a soft start.",
        "G# major",
        129,
        5.2,
        6.0,
        0.93,
    ),
    "c": (
        "skyhigh",
        "Sky High",
        "Elektronomia",
        236.0,
        47.0,
        "Coffee's in, so a brighter, bigger song in the same style.",
        "D# major",
        129,
        4.7,
        6.4,
        0.34,
    ),
    "d": (
        "symbolism",
        "Symbolism",
        "Electro-Light",
        293.0,
        96.0,
        "143 keys/min in the same window for 20 minutes. Fast drums to hold the focus.",
        "E major",
        170,
        5.3,
        5.7,
        0.44,
    ),
    "e": (
        "royalty",
        "Royalty",
        "Egzod, Maestro Chives, Neoni",
        224.0,
        96.0,
        "The focus is holding, so a good time to try something new.",
        "E minor",
        161,
        4.9,
        5.9,
        0.86,
    ),
    "f": (
        "cradles",
        "Cradles",
        "Sub Urban",
        210.0,
        12.0,
        "That one got skipped, so a change of mood: slower and darker.",
        "F minor",
        80,
        5.1,
        6.3,
        0.71,
    ),
}

# Record changes: when the arm lifts, when the old record leaves, when the new one lands, when the needle drops.
# throw: "away" slides the old record out of shot, "camera" flings it at the lens. "g" is the logo record.
CHANGES = [
    dict(old="a", new="b", lift=0.95, eject=1.15, land=1.85, needle=2.45, throw="away"),
    dict(old="b", new="c", lift=5.75, eject=5.92, land=6.45, needle=6.95, throw="away"),
    dict(old="c", new="d", lift=11.00, eject=11.17, land=11.75, needle=12.30, throw="away"),
    dict(old="d", new="e", lift=20.20, eject=20.35, land=20.90, needle=21.20, throw="away"),
    dict(old="e", new="f", lift=21.65, eject=21.75, land=22.20, needle=22.45, throw="camera"),
    dict(old="f", new="g", lift=23.30, eject=23.40, land=25.30, needle=None, throw="camera"),
]

# Shots: name, start.
SHOTS = [
    ("deck", 0.0),
    ("page", 13.8),
    ("deck2", 16.6),
    ("needle", 17.9),
    ("deck3", 19.1),
    ("click", 22.6),
    ("fling", 23.3),
]
CLICK = 23.10  # on Skip, on the page of record "f"

# Display lines: (start, line, text, characters per second or None for all at once)
TEXT = [
    (-1.35, 0, "you: too much, i just woke up", 22),
    (1.30, 1, "dj:  easing you in", 34),
    (4.30, 0, "you: coffee's in. more energy", 22),
    (4.30, 1, "", None),
    (5.80, 1, "dj:  turning it up", 34),
    (9.30, 0, "typing: 143 keys/min", 24),
    (9.30, 1, "", None),
    (11.10, 1, "dj:  locked in. keeping it fast", 34),
    (20.20, 0, "dj:  trying something new", 34),
    (20.20, 1, "", None),
    (21.60, 1, "you: skip", None),
    (23.30, 0, "you: skip, skip", None),
    (23.30, 1, "", None),
    (24.10, 1, "dj:  two skips. something familiar", 34),
    (26.20, 0, "", None),
    (26.20, 1, "", None),
    (26.35, 0, "agentdj: an AI agent as your DJ", 48),
    (27.05, 1, "github.com/theblazehen/agentdj", 48),
]


def display(t: float) -> tuple[list[str], tuple[int, int] | None]:
    """The two lines at time t, and where the cursor is while something is being typed."""
    lines, cursor = ["", ""], None
    for start, row, text, cps in TEXT:
        if t < start:
            continue
        n = len(text) if cps is None else min(len(text), int((t - start) * cps) + 1)
        lines[row] = text[:n]
        if cps is not None and t < start + len(text) / cps + 0.35:
            cursor = (row, n)
    return lines, cursor


def keystrokes() -> list[tuple[float, int]]:
    """(time, row) of every character typed, for the sound."""
    return [
        (s + i / cps, row)
        for s, row, text, cps in TEXT
        if cps
        for i, ch in enumerate(text)
        if ch != " " and s + i / cps >= 0
    ]


# The lock-in track is cut to start on a downbeat, so lights and cuts can follow it. It runs at 170 bpm; following
# every second beat keeps the lights well under three changes a second.
LOCK_AT, LOCK_BPM = CHANGES[2]["needle"], 85
BEATS = [LOCK_AT + i * 60 / LOCK_BPM for i in range(int((CHANGES[3]["lift"] - LOCK_AT) * LOCK_BPM / 60) + 1)]


def beat(t: float) -> tuple[int, float]:
    """Which beat of the lock-in track is sounding, and how many seconds ago it hit."""
    i = max((i for i, b in enumerate(BEATS) if b <= t), default=0)
    return i, max(0.0, t - BEATS[i])
