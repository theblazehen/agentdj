"""The HTTP side of `agentdj web`: who may read the status, and who may act."""

from __future__ import annotations

import http.client
import json
import threading

import pytest

from agentdj.web import Server
from tests.conftest import until


@pytest.fixture
def web(make_daemon):
    started = []

    def start(token=None):
        d = make_daemon()
        srv = Server(("127.0.0.1", 0), d.cfg["daemon"]["socket"], token)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        started.append(srv)
        return d, srv

    yield start
    for srv in started:
        srv.shutdown()
        srv.server_close()


def ask(srv, method, path, body=None, **headers):
    c = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=10)
    headers = {k.replace("_", "-"): v for k, v in headers.items()}
    if body is not None:
        headers = {"Content-Type": "application/json", **headers}
    c.request(method, path, body, headers)
    r = c.getresponse()
    data = r.read()
    c.close()
    return r, data


def test_the_page_reads_status_and_acts_on_the_playing_track(web):
    d, srv = web()
    r, data = ask(srv, "POST", "/api/queue", json.dumps({"query": "teardrop massive attack", "why": "warm-up"}))
    assert r.status == 200, data
    until(lambda: d.cur and d.cur["key"] == "Teardrop — Massive Attack")
    assert ask(srv, "POST", "/api/feedback", '{"kind": "like"}')[0].status == 200
    r, data = ask(srv, "GET", "/api/status")
    play = json.loads(data)["play"]
    assert (r.status, play["why"], play["feedback"]) == (200, "warm-up", ["like"])
    d.player.finish()
    until(lambda: json.loads(ask(srv, "GET", "/api/status")[1])["recent"])
    heard = json.loads(ask(srv, "GET", "/api/status")[1])["recent"][0]
    assert (heard["title"], heard["artist"], heard["why"], heard["feedback"]) == (
        "Teardrop",
        "Massive Attack",
        "warm-up",
        ["like"],
    )


@pytest.mark.parametrize("path", ["/", "/app.js", "/style.css"])
def test_the_page_is_packaged(web, path):
    r, data = ask(web()[1], "GET", path)
    assert r.status == 200 and data


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        ({"Host": "evil.example"}, 403),  # DNS rebinding
        ({"Origin": "https://evil.example"}, 403),
        ({"Content_Type": "text/plain"}, 415),  # what a cross-site form can send without asking
    ],
)
def test_other_sites_cannot_act(web, headers, status):
    assert ask(web()[1], "POST", "/api/skip", "{}", **headers)[0].status == status


@pytest.mark.parametrize("path", ["/api/import", "/api/block", "/api/notes", "/fonts/../__init__.py"])
def test_only_the_page_and_its_methods_are_served(web, path):
    _, srv = web()
    assert ask(srv, "POST", path, "{}")[0].status == 404
    assert ask(srv, "GET", path)[0].status == 404


def test_beyond_loopback_a_token_is_needed(web):
    _, srv = web(token="s3cret")
    assert ask(srv, "GET", "/api/status")[0].status == 403
    assert ask(srv, "GET", "/?token=wrong")[0].status == 403
    r, _ = ask(srv, "GET", "/?token=s3cret")
    assert r.status == 303 and "HttpOnly" in r.headers["Set-Cookie"]
    cookie = r.headers["Set-Cookie"].split(";")[0]
    assert ask(srv, "GET", "/api/status", Cookie=cookie)[0].status == 200


def test_a_stopped_daemon_is_told_apart_from_a_refused_action(web):
    d, srv = web()
    assert ask(srv, "POST", "/api/feedback", '{"kind": "like"}')[0].status == 400  # nothing has played
    d.stop()
    assert ask(srv, "GET", "/api/status")[0].status == 503
