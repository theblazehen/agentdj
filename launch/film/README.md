# The turntable film

A 27-second launch video, drawn in Blender from the real app: the records are the page's own sleeves, the
tablet shows the real page, and every quote and reason comes from a real play history.

```sh
uv run launch/film/textures.py out/tex spleen-8x16.bdf     # sleeves, pages, display (CHROMIUM=/path if needed)
uv run launch/film/sound.py song33.ogg out/film.wav
blender -b --python launch/film/scene.py -- out/tex out/frames --samples 24
ffmpeg -framerate 30 -i out/frames/%04d.png -i out/film.wav -c:v libx264 -crf 16 -pix_fmt yuv420p -c:a aac -b:a 256k -shortest out/agentdj.mp4
```

`timeline.py` holds the words, the shots and the timing that all three share.

- [Spleen](https://github.com/fcambus/spleen), the display's font, is BSD-2-Clause.
- The song at 16 s is ["Puff the Barbarian"](https://www.openbsd.org/lyrics.html#33), the OpenBSD 3.3 release song: written and
  arranged by Ty Semaka, recorded by Jonathan Lewis. Get it from [OpenBSD's mirror](https://ftp.openbsd.org/pub/OpenBSD/songs/song33.ogg).
  The rest of the music is made by `sound.py`.
