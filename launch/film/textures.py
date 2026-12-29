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

from PIL import Image, ImageDraw
from playwright.sync_api import sync_playwright

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]
import mock  # noqa: E402, UP026
import timeline as T  # noqa: E402

OUT = Path(sys.argv[1]).resolve()
OUT.mkdir(parents=True, exist_ok=True)


def scenario(name: str) -> dict:
    d = mock.load_base()
    now = time.time()
    vid, title, artist, length, pos, why, key, bpm, valence, arousal, vocal = T.TRACKS[name]
    full = f"{title} — {artist}"
    d["t"] = now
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
        feedback=[],
        features=dict(bpm=bpm, key=key, valence=valence, arousal=arousal, vocal_frac=vocal),
    )
    d["last_bucket"] |= dict(t=now - 1, keys=24, tempo=bpm, win={"nvim": 9.4, "firefox": 0.6})
    order = "abcd"
    past = [T.TRACKS[k] for k in reversed(order[: order.index(name)])]
    d["recent"] = [
        dict(
            id=i,
            start=now - 600 * (i + 1),
            title=p[1],
            artist=p[2],
            tag="",
            why=p[5],
            heard=p[3],
            length=p[3],
            ended="natural",
            feedback=["said: too screechy"] if p[1] == "Overdrive" else [],
            kpm=143.0 if p[1] == "Glue" else 135.0,
            line="",
        )
        for i, p in enumerate(past)
    ] + d["recent"][: 4 - len(past)]
    return d


idle = mock.make_scenario
mock.make_scenario = lambda name: idle("idle") if name == "e" else scenario(name)


def shoot(browser) -> None:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), mock.make_handler(mock.MockDaemon("a", freeze=True)))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    page = browser.new_page(viewport={"width": 1440, "height": 900}, device_scale_factor=2, color_scheme="dark")
    spots = {}
    for name in "abcd":
        page.goto(f"http://127.0.0.1:{srv.server_port}/?state={name}")
        page.wait_for_selector("#sleeve-frame path")
        page.wait_for_timeout(500)
        page.screenshot(path=OUT / f"page-{name}.png")
        svg = page.evaluate("document.querySelector('#sleeve-frame svg').outerHTML")
        (OUT / f"disc-{name}.svg").write_text(svg)
        for label, sel in (("why", "text=Why the agent picked this"), ("dislike", "button:has-text('Dislike & skip')")):
            spots[f"{name}-{label}"] = page.locator(sel).first.bounding_box()
    b = page.get_by_role("button", name="Dislike & skip")
    b.hover()
    page.wait_for_timeout(300)
    page.screenshot(path=OUT / "page-hover.png")
    page.goto(f"http://127.0.0.1:{srv.server_port}/?state=e")
    page.wait_for_timeout(600)
    page.screenshot(path=OUT / "page-e.png")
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
    for name in "abcd":
        svg = re.sub(r"<text.*?</text>", "", (OUT / f"disc-{name}.svg").read_text(), flags=re.S)
        # Crop to the record itself: r = 156 of the 360-unit sleeve.
        svg = svg.replace('viewBox="0 0 360 360"', 'viewBox="24 24 312 312" width="1024" height="1024"')
        flat.set_content(f"<style>body{{margin:0}}svg{{display:block;animation:none}}</style>{svg}")
        flat.screenshot(path=OUT / f"disc-{name}.png")
    flat.set_content(f"<style>body{{margin:0}}svg{{display:block}}</style>{logo}")
    flat.screenshot(path=OUT / "disc-e.png")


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
    im = Image.new("RGB", (GRID_W * DOT, GRID_H * DOT), (5, 4, 3))
    px = ImageDraw.Draw(im)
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
            c = (255, 172, 48) if (x, y) in lit else (17, 12, 7)
            px.ellipse((x * DOT + 0.6, y * DOT + 0.6, (x + 1) * DOT - 1.4, (y + 1) * DOT - 1.4), fill=c)
    return im


def main() -> None:
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("CHROMIUM"), args=["--no-sandbox"])
        shoot(browser)
        browser.close()
    font, seen, d = glyphs(Path(sys.argv[2])), {}, OUT / "display"
    d.mkdir(exist_ok=True)
    for f in range(T.FRAMES + 1):
        lines, cursor = T.display(f / T.FPS)
        key = (*lines, cursor)
        if key not in seen:
            seen[key] = d / f"u{len(seen):03d}.png"
            panel(font, lines, cursor).save(seen[key])
    order = [seen[(*T.display(f / T.FPS)[0], T.display(f / T.FPS)[1])].name for f in range(T.FRAMES + 1)]
    (OUT / "display.json").write_text(json.dumps(order))
    print(len(seen), "display states;", GRID_W, "x", GRID_H, "dots")


main()
