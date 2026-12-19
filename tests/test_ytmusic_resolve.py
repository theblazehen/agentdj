import stat

import pytest

from agentdj.catalogs.ytmusic import YTMusicCatalog


def fake_ytdlp(tmp_path, body: str) -> str:
    p = tmp_path / "yt-dlp"
    p.write_text("#!/bin/sh\n" + body)
    p.chmod(p.stat().st_mode | stat.S_IEXEC)
    return str(p)


def test_command_gets_cookies_and_a_leading_hyphen_id_after_the_separator(tmp_path):
    log = tmp_path / "argv"
    cmd = fake_ytdlp(tmp_path, f'printf "%s\\n" "$@" > {log}\necho https://audio.example/x\n')
    cat = YTMusicCatalog({"ytdlp_command": cmd, "cookies_from_browser": "firefox"})
    assert cat.resolve("-FEfIaR-W2U") == "https://audio.example/x"
    argv = log.read_text().split("\n")
    assert argv[argv.index("--cookies-from-browser") + 1] == "firefox"
    assert argv[argv.index("--") + 1] == "https://music.youtube.com/watch?v=-FEfIaR-W2U"


def test_command_failure_raises_with_its_stderr(tmp_path):
    cmd = fake_ytdlp(tmp_path, 'echo "ERROR: Requested format is not available" >&2\nexit 1\n')
    with pytest.raises(RuntimeError, match="format is not available"):
        YTMusicCatalog({"ytdlp_command": cmd}).resolve("abcdefghijk")


def test_command_output_that_is_not_a_url_raises(tmp_path):
    cmd = fake_ytdlp(tmp_path, "echo not-a-url\n")
    with pytest.raises(RuntimeError):
        YTMusicCatalog({"ytdlp_command": cmd}).resolve("abcdefghijk")
