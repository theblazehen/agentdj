# The launch film

A 30-second video in two versions, a turntable and a radio, drawn in Blender. Both show the real web page, with a
conversation and song picks written for the film.

```sh
uv run launch/film/textures.py out/tex spleen-8x16.bdf     # sleeves, pages, display (CHROMIUM=/path if needed)
uv run launch/film/sound.py songs out/film.wav --version radio     # or turntable
blender -b --python launch/film/radio.py -- out/tex out/frames --range 0:900 --samples 18     # or scene.py, --samples 16
ffmpeg -framerate 30 -i out/frames/%04d.png -i out/film.wav -c:v libx264 -crf 16 -pix_fmt yuv420p -c:a aac -b:a 256k -shortest out/agentdj.mp4
```

`timeline.py` holds the words, the shots and the timing that everything shares. `sound.py` describes the `songs` folder.

[Spleen](https://github.com/fcambus/spleen), the display's font, is BSD-2-Clause.

## Songs

The songs are [NoCopyrightSounds](https://ncs.io) releases and aren't in this repository. Download them from their pages:

| File | Song |
|---|---|
| `s1` | [Disfigure - Blank](https://ncs.io/blank) |
| `s2` | [Janji - Heroes Tonight (feat. Johnning)](https://ncs.io/ht) |
| `s3` | [Elektronomia - Sky High](https://ncs.io/skyhigh) |
| `s4` | [Electro-Light - Symbolism](https://ncs.io/symbolism) |
| `s5` | [Egzod, Maestro Chives, Neoni - Royalty](https://ncs.io/royalty) |
| `s6` | [Sub Urban - Cradles](https://ncs.io/cradles) |
| `s7` | [Lost Sky x Chris Linton - Fearless Pt. II](https://ncs.io/fearless2) |

[NCS's terms](https://ncs.io/usage-policy/terms) allow them in videos on social platforms, with credit, cut to fit but
not otherwise changed. A video with this soundtrack can't be hosted here or on a website.
