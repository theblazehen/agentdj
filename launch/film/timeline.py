"""The film's timing and words, shared by the textures, the 3D scene and the sound.

Every quote and reason is from a real play history. Times are seconds.
"""

FPS = 30
END = 27.0
FRAMES = round(END * FPS)
COLS = 34  # display characters per line

# (video_id, title, artist, length, position, why, key, bpm, valence, arousal, vocal_frac)
TRACKS = {
    "a": (
        "5dNP-a-XXx0",
        "Overdrive",
        "Lazerhawk",
        271.0,
        180.0,
        "synthwave lane, instrumental: you asked for less loud singing",
        "Bb minor",
        134,
        5.8,
        6.7,
        0.40,
    ),
    "b": (
        "Qzp6Xigrts0",
        "Sunset",
        "The Midnight",
        327.0,
        12.0,
        "Lazerhawk 'too screechy'; smooth, warm synthwave, soft vocals (not loud)",
        "F major",
        114,
        5.5,
        5.7,
        0.70,
    ),
    "c": (
        "lXc8EHmFXOM",
        "Glue",
        "Bicep",
        269.0,
        39.0,
        "after the dark midtempo run: a bit more lift; full play at high typing 12-28",
        "E minor",
        130,
        5.7,
        5.9,
        0.56,
    ),
    "d": (
        "ANyml48tjIU",
        'OpenBSD 3.3 "Puff the Barbarian"',
        "Ty Semaka",
        234.0,
        37.0,
        "her comment 'openbsd w^x': the 3.3 release song, the release that shipped W^X",
        "C minor",
        82,
        3.4,
        5.3,
        0.79,
    ),
}

# Record changes: when the arm lifts, when the old record leaves, when the new one lands, when the needle drops.
CHANGES = [
    dict(old="a", new="b", lift=0.95, eject=1.15, land=1.85, needle=2.45),
    dict(old="b", new="c", lift=6.35, eject=6.50, land=7.05, needle=7.55),
    dict(old="c", new="d", lift=14.45, eject=14.65, land=15.35, needle=16.00),
    dict(old="d", new="e", lift=20.95, eject=21.09, land=22.60, needle=None),
]

# Shots: name, start.
SHOTS = [
    ("deck", 0.0),
    ("page", 8.8),
    ("deck2", 12.2),
    ("needle", 17.3),
    ("deck3", 18.6),
    ("click", 19.9),
    ("fling", 20.9),
]
CLICK = 20.65

# Display lines: (start, line, text, characters per second or None for all at once)
TEXT = [
    (-0.80, 0, "you: too screechy", 22),
    (1.30, 1, "dj:  smooth, warm synthwave", 34),
    (4.80, 0, "typing: 143 keys/min", 26),
    (4.80, 1, "", None),
    (5.70, 1, "dj:  a bit more lift", 34),
    (12.20, 1, "", None),
    (12.35, 0, "you: ooh openbsd w^x", 17),
    (14.15, 1, "dj:  the release that shipped W^X", 34),
    (16.00, 0, 'OpenBSD 3.3 "Puff the Barbarian"', None),
    (20.90, 0, "you: dislike", None),
    (20.90, 1, "", None),
    (22.30, 0, "", None),
    (22.75, 0, "agentdj: an AI agent as your DJ", 48),
    (23.45, 1, "github.com/theblazehen/agentdj", 48),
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


# The OpenBSD 3.3 song enters on its first downbeat; these are its beats, measured from the recording.
SONG_AT, SONG_IN = 16.0, 5.34
BEATS = [SONG_AT + b - SONG_IN for b in (5.34, 5.80, 6.25, 6.71, 7.11, 7.55, 8.13, 8.59, 9.04, 9.50, 10.00)]


def beat(t: float) -> tuple[int, float]:
    """Which beat of the song is sounding, and how many seconds ago it hit."""
    i = max((i for i, b in enumerate(BEATS) if b <= t), default=0)
    return i, max(0.0, t - BEATS[i])
