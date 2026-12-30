#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["pillow", "playwright"]
# ///
"""Draw the film's textures from the real app: record sleeves, now-playing pages and the display.

uv run launch/film/textures.py OUT SPLEEN_8x16.bdf   (CHROMIUM=/path/to/chromium)
"""

import json
import os
import re
import sys
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter
from playwright.sync_api import sync_playwright

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]
import mock  # noqa: E402, UP026
import timeline as T  # noqa: E402

OUT = Path(sys.argv[1]).resolve()
OUT.mkdir(parents=True, exist_ok=True)
LOGO = T.CHANGES[-1]["new"]
TRACKS = [change["old"] for change in T.CHANGES]
SPOKEN = T.TEXT[0][2].replace("you:", "said:", 1)
FOCUS_KPM = int(next(text for _, _, text, _ in T.TEXT if text.startswith("typing:")).split()[1])
base_scenario = mock.make_scenario


def scenario(name: str) -> dict:
    d = base_scenario("idle" if name == LOGO else "playing")
    now = d["t"] = time.time()
    d["requests"] = []
    d["recent"] = []
    if name == LOGO:
        history, start = TRACKS, now
    else:
        history = TRACKS[: TRACKS.index(name)]
        start = now - T.TRACKS[name][4]
        now_playing(d, name)
    for i, previous in enumerate(reversed(history)):
        p = T.TRACKS[previous]
        heard = p[4] if previous in ("a", "e", "f") else p[3]  # the others played to the end
        start -= heard
        d["recent"].append(
            dict(
                id=i,
                start=start,
                title=p[1],
                artist=p[2],
                tag="",
                why=p[5],
                heard=heard,
                length=p[3],
                ended="skip" if previous in ("e", "f") else "",
                feedback=[SPOKEN] if previous == "a" else [],
                line="",
            )
        )
    return d


def now_playing(d: dict, name: str) -> None:
    vid, title, artist, length, pos, why, key, bpm, valence, arousal, vocal = T.TRACKS[name]
    full = f"{title} — {artist}"
    d["player"] = {"status": "playing", "key": full, "pos": pos, "length": length}
    d["play"] |= dict(
        key=full,
        title=title,
        artist=artist,
        video_id=vid,
        length=length,
        heard=pos,
        last_pos=pos,
        tag="",
        why=why,
        feedback=[SPOKEN] if name == "a" else [],
        features=dict(bpm=bpm, key=key, valence=valence, arousal=arousal, vocal_frac=vocal),
    )
    d["last_bucket"] |= dict(t=d["t"] - 1, tempo=bpm)
    if name in ("d", "e", "f"):
        d["present"] = True
        d["last_bucket"] |= dict(dur=60, keys=FOCUS_KPM, switches=0, win={"nvim": 60})
    if name == TRACKS[-1]:
        pick = dict(
            title="Fearless Pt. II",
            artist="Lost Sky, Chris Linton",
            length=None,
            why="Two skips in a row, so back to something familiar.",
        )
    else:
        nxt = T.TRACKS[TRACKS[TRACKS.index(name) + 1]]
        pick = dict(videoId=nxt[0], title=nxt[1], artist=nxt[2], length=nxt[3], why=nxt[5])
    d["pick"] = pick
    d["upcoming"] = [f"{pick['title']} — {pick['artist']}"]


mock.make_scenario = scenario


def shoot(browser) -> None:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), mock.make_handler(mock.MockDaemon("a", freeze=True)))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    page = browser.new_page(viewport={"width": 1440, "height": 900}, device_scale_factor=3, color_scheme="dark")
    spots = {}
    for name in TRACKS:
        page.goto(f"http://127.0.0.1:{srv.server_port}/?state={name}")
        page.wait_for_selector("#sleeve-frame path")
        page.wait_for_timeout(500)
        page.screenshot(path=OUT / f"page-{name}.png")
        svg = page.evaluate("document.querySelector('#sleeve-frame svg').outerHTML")
        (OUT / f"disc-{name}.svg").write_text(svg)
        for label, sel in (("why", "#why-box"), ("skip", "#btn-skip")):
            spots[f"{name}-{label}"] = page.locator(sel).bounding_box()
    b = page.locator("#btn-skip")
    b.hover()
    page.wait_for_timeout(300)
    page.screenshot(path=OUT / "page-hover.png")
    page.goto(f"http://127.0.0.1:{srv.server_port}/?state={LOGO}")
    page.wait_for_timeout(600)
    page.screenshot(path=OUT / f"page-{LOGO}.png")
    (OUT / "spots.json").write_text(json.dumps(spots, indent=1))
    # The closing record carries the app's own mark.
    page.goto(f"http://127.0.0.1:{srv.server_port}/?state=a")
    logo = page.evaluate("(document.querySelector('header svg') || {}).outerHTML || ''")
    for a, b in (
        ("currentColor", "#efe9df"),
        ('class="mark-accent"', 'fill="#e8a33d"'),
        ('viewBox="0 0 20 20"', 'viewBox="-20.5 -20 60 60"'),
    ):
        logo = logo.replace(a, b)
    logo = re.sub(
        r'width="20" height="20"([^>]*)>',
        r'width="1024" height="1024"\1><rect x="-30" y="-30" width="90" height="90" fill="#16130f"/><circle cx="9.5" cy="10" r="10.4" fill="#2a241c"/>',
        logo,
        count=1,
    )

    flat = browser.new_page(viewport={"width": 1024, "height": 1024}, device_scale_factor=2)
    for name in TRACKS:
        svg = re.sub(r"<text.*?</text>", "", (OUT / f"disc-{name}.svg").read_text(), flags=re.S)
        # Crop to the record itself: r = 156 of the 360-unit sleeve.
        svg = svg.replace('viewBox="0 0 360 360"', 'viewBox="24 24 312 312" width="1024" height="1024"')
        flat.set_content(f"<style>body{{margin:0}}svg{{display:block;animation:none}}</style>{svg}")
        flat.screenshot(path=OUT / f"disc-{name}.png")
    flat.set_content(f"<style>body{{margin:0}}svg{{display:block}}</style>{logo}")
    flat.screenshot(path=OUT / f"disc-{LOGO}.png")


def glyphs(bdf: Path) -> dict[str, list[int]]:
    out, code, rows, on = {}, None, [], False
    for line in bdf.read_text(errors="replace").splitlines():
        if line.startswith("ENCODING"):
            code = int(line.split()[1])
        elif line == "BITMAP":
            rows, on = [], True
        elif line == "ENDCHAR":
            on = False
            if code is not None and 32 <= code < 127:
                out[chr(code)] = rows
        elif on:
            rows.append(int(line, 16))
    return out


DOT, MX, MY, GAP = 8, 6, 5, 4
GRID_W, GRID_H = T.COLS * 8 + 2 * MX, 2 * 16 + GAP + 2 * MY


def panel(font: dict, lines: list[str], cursor) -> Image.Image:
    size = GRID_W * DOT, GRID_H * DOT
    im = Image.new("RGB", size, (5, 4, 3))
    dots = Image.new("L", size)
    px, light = ImageDraw.Draw(im), ImageDraw.Draw(dots)
    lit = set()
    for row, text in enumerate(lines):
        for i, ch in enumerate(text[: T.COLS]):
            for y, bits in enumerate(font[ch]):
                lit |= {(MX + i * 8 + x, MY + row * (16 + GAP) + y) for x in range(8) if bits >> (7 - x) & 1}
    if cursor and cursor[1] < T.COLS:
        row, i = cursor
        lit |= {(MX + i * 8 + x, MY + row * (16 + GAP) + y) for x in range(6) for y in range(2, 14)}
    for y in range(GRID_H):
        for x in range(GRID_W):
            x0, y0 = x * DOT, y * DOT
            bounds = x0, y0, x0 + DOT - 2, y0 + DOT - 2
            px.ellipse(bounds, fill=(19, 13, 8))
            if (x, y) in lit:
                light.ellipse(bounds, fill=255)
    # Scattered light inside the tinted window. Bake it before projection
    # so the glow follows the panel, rather than bleeding over the whole shot.
    im.paste((132, 53, 4), mask=dots.filter(ImageFilter.GaussianBlur(9)))
    im.paste((224, 105, 9), mask=dots.filter(ImageFilter.GaussianBlur(2)))
    im.paste((255, 170, 52), mask=dots)
    return im


def main() -> None:
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("CHROMIUM"), args=["--no-sandbox"])
        shoot(browser)
        browser.close()
    font, seen, d, order = glyphs(Path(sys.argv[2])), {}, OUT / "display", []
    d.mkdir(exist_ok=True)
    for f in range(T.FRAMES + 1):
        lines, cursor = T.display(f / T.FPS)
        key = (*lines, cursor)
        if key not in seen:
            seen[key] = d / f"u{len(seen):03d}.png"
            panel(font, lines, cursor).save(seen[key])
        order.append(seen[key].name)
    (OUT / "display.json").write_text(json.dumps(order))
    print(len(seen), "display states;", GRID_W, "x", GRID_H, "dots")


main()
