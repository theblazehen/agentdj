"""YouTube Music: search, radio and lookup through ytmusicapi; stream URLs through yt-dlp."""

from __future__ import annotations

import subprocess
from collections.abc import Mapping
from typing import Any

from agentdj.plugins import Track


def parse_length(s: str | None) -> float | None:
    """ "3:46" or "1:02:03" -> seconds."""
    if not s:
        return None
    try:
        return float(sum(int(x) * 60**i for i, x in enumerate(reversed(s.split(":")))))
    except ValueError:
        return None


def to_track(h: Mapping[str, Any]) -> Track:
    length = h.get("duration_seconds")
    return Track(
        video_id=h["videoId"],
        title=h.get("title") or "?",
        artists=tuple(a["name"] for a in h.get("artists") or [] if a.get("name")),
        length=float(length) if length else parse_length(h.get("length") or h.get("duration")),
    )


class YTMusicCatalog:
    def __init__(self, config: Mapping[str, Any] | None = None) -> None:
        c = dict(config or {})
        self.auth = c.get("auth") or None  # ytmusicapi browser.json, optional
        self.cookies_from_browser = c.get("cookies_from_browser") or None  # e.g. "firefox", for yt-dlp
        self.language = c.get("language", "en")
        # a yt-dlp executable to run instead of the yt_dlp library, e.g. "yt-dlp": distro builds bundle
        # the JavaScript challenge solver YouTube now requires, which a plain pip install lacks
        self.ytdlp_command = c.get("ytdlp_command") or None
        self._yt: Any = None

    @property
    def yt(self) -> Any:
        if self._yt is None:
            from ytmusicapi import YTMusic

            self._yt = YTMusic(self.auth, language=self.language) if self.auth else YTMusic(language=self.language)
        return self._yt

    def search(self, query: str, limit: int = 5) -> list[Track]:
        hits = self.yt.search(query, filter="songs", limit=limit)
        return [to_track(h) for h in hits if h.get("videoId")][:limit]

    def radio(self, video_id: str, limit: int = 25) -> list[Track]:
        tracks = self.yt.get_watch_playlist(video_id, radio=True, limit=limit)["tracks"]
        return [to_track(t) for t in tracks[1:] if t.get("videoId")]

    def lookup(self, video_id: str) -> Track | None:
        """The song with this videoId; None when there is none (the server rejects the id, or
        answers with some other song)."""
        from ytmusicapi.exceptions import YTMusicServerError

        try:
            tracks = self.yt.get_watch_playlist(video_id, limit=1).get("tracks") or []
        except YTMusicServerError:
            return None
        return to_track(tracks[0]) if tracks and tracks[0].get("videoId") == video_id else None

    def lyrics_words(self, video_id: str) -> int | None:
        browse = self.yt.get_watch_playlist(video_id, limit=1).get("lyrics")
        text = ((self.yt.get_lyrics(browse) or {}).get("lyrics") or "") if browse else ""
        return len(text.split()) or None

    def resolve(self, video_id: str) -> str:
        """Direct audio URL (valid for a few hours)."""
        page = f"https://music.youtube.com/watch?v={video_id}"
        if self.ytdlp_command:
            cookies = ["--cookies-from-browser", self.cookies_from_browser] if self.cookies_from_browser else []
            run = subprocess.run(
                [self.ytdlp_command, "-q", "--no-warnings", "--no-playlist", *cookies, "-f", "bestaudio", "-g", "--", page],
                capture_output=True, text=True, timeout=60,
            )  # fmt: skip
            url = (run.stdout.strip().splitlines() or [""])[0]
            if run.returncode != 0 or not url.startswith("http"):
                raise RuntimeError(f"yt-dlp: no audio URL for {video_id}: {run.stderr.strip()[-300:]}")
            return url
        import yt_dlp

        opts: dict[str, Any] = {"quiet": True, "no_warnings": True, "format": "bestaudio", "noplaylist": True}
        if self.cookies_from_browser:
            opts["cookiesfrombrowser"] = (self.cookies_from_browser,)
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(page, download=False)
        url = (info or {}).get("url")
        if not url or not str(url).startswith("http"):
            raise RuntimeError(f"yt-dlp: no audio URL for {video_id}")
        return url
