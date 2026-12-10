"""The per-network limit on page views by visitors who aren't logged in."""

import pytest
from fastapi.testclient import TestClient

from conftest import register


@pytest.fixture
def limit(monkeypatch):
    from fedibbs.config import settings
    monkeypatch.setattr(settings, "guest_page_views", 3)
    return 3


@pytest.fixture
def client_at(app):
    """A test client whose requests come from the given address."""
    clients = []

    def factory(address):
        c = TestClient(app, follow_redirects=False, client=(address, 50000))
        c.__enter__()
        clients.append(c)
        return c
    yield factory
    for c in clients:
        c.__exit__(None, None, None)


def test_guests_are_limited_per_network(client_at, limit):
    a = client_at("203.0.113.5")
    for _ in range(limit):
        assert a.get("/").status_code == 200
    r = a.get("/discover")
    assert r.status_code == 429 and 0 < int(r.headers["Retry-After"]) <= 60
    assert "Slow down a little" in r.text and 'href="/login"' in r.text
    # Another address in the same /24 shares the count; another network doesn't.
    assert client_at("203.0.113.77").get("/").status_code == 429
    assert client_at("198.51.100.9").get("/").status_code == 200
    # IPv6 is counted per /64.
    for _ in range(limit):
        assert client_at("2001:db8:1:2::5").get("/").status_code == 200
    assert client_at("2001:db8:1:2:ffff::1").get("/").status_code == 429
    assert client_at("2001:db8:1:3::5").get("/").status_code == 200


def test_what_is_never_counted(client_at, limit):
    a = client_at("203.0.113.5")
    for _ in range(limit):
        a.get("/")
    assert a.get("/").status_code == 429
    # Logging in, static files, feeds and federation still work for the same network.
    assert a.get("/login").status_code == 200
    assert a.get("/static/site.js").status_code == 200
    assert a.get("/.well-known/nodeinfo").status_code == 200
    assert a.get("/u/nobody", headers={"Accept": "application/activity+json"}).status_code != 429
    assert a.get("/f/nothing/outbox").status_code != 429
    # Local addresses (a reverse proxy without proxy_headers, or the LAN) aren't counted.
    local = client_at("127.0.0.1")
    for _ in range(limit + 2):
        assert local.get("/").status_code == 200


def test_members_are_not_limited(client_at, limit):
    a = client_at("203.0.113.5")
    register(a, "limitless")
    for _ in range(limit + 5):
        assert a.get("/").status_code == 200


def test_zero_turns_it_off(client_at, monkeypatch):
    from fedibbs.config import settings
    monkeypatch.setattr(settings, "guest_page_views", 0)
    a = client_at("203.0.113.5")
    for _ in range(100):
        assert a.get("/").status_code == 200
