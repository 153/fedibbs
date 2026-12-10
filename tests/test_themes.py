"""Themes: the site default, a visitor's pick (a cookie), an account's pick, and the settings page."""

import re

from conftest import csrf_of, register

THEME_RE = re.compile(r'<html lang="en" data-theme="([a-z]+)"')


def theme_of(client, path="/"):
    return THEME_RE.search(client.get(path).text).group(1)


def test_visitor_picks_a_theme(make_client):
    c = make_client()
    assert theme_of(c) == "auto"
    tok = csrf_of(c.get("/").text)
    r = c.post("/theme", data={"theme": "terminal", "back": "/discover", "csrf": tok})
    assert r.status_code == 303 and r.headers["location"] == "/discover"
    assert theme_of(c) == "terminal"
    # Scripts save in the background; unknown themes and other sites as `back` are refused.
    assert c.post("/theme", data={"theme": "paper", "csrf": tok}, headers={"X-Requested-With": "fetch"}).status_code == 204
    assert theme_of(c) == "paper"
    assert c.post("/theme", data={"theme": "neon", "csrf": tok}).status_code == 400
    assert c.post("/theme", data={"theme": "dark", "back": "//evil.example/", "csrf": tok}).headers["location"] == "/"
    assert c.post("/theme", data={"theme": "dark"}).status_code == 403          # no CSRF token
    # A made-up cookie falls back to the default.
    c.cookies.set("theme", "<script>")
    assert theme_of(c) == "auto"


def test_account_theme_follows_the_user(make_client):
    a, b = make_client(), make_client()
    tok = register(a, "theme_user")
    a.post("/theme", data={"theme": "amber", "csrf": tok})
    assert theme_of(a) == "amber"
    assert theme_of(b) == "auto"                       # someone else's choice isn't yours
    # Logging in elsewhere brings it along.
    btok = csrf_of(b.get("/login").text)
    b.post("/login", data={"username": "theme_user", "password": "password123", "csrf": btok})
    assert theme_of(b) == "amber"

    page = a.get("/settings").text
    assert re.search(r'name="theme" value="amber" checked', page)
    a.post("/settings/display", data={"time_format": "relative", "theme": "contrast", "csrf": tok})
    assert theme_of(a) == "contrast"
    a.post("/settings/display", data={"time_format": "relative", "theme": "", "csrf": tok})   # site default
    assert theme_of(a) == "auto"
    assert re.search(r'name="theme" value="" checked', a.get("/settings").text)


def test_site_default_theme(make_client, monkeypatch):
    from fedibbs.config import OPTIONS_BY_KEY, ConfigError, settings
    monkeypatch.setattr(settings, "default_theme", "paper")
    c = make_client()
    assert theme_of(c) == "paper"
    tok = csrf_of(c.get("/").text)
    c.post("/theme", data={"theme": "light", "csrf": tok})
    assert theme_of(c) == "light"

    opt = OPTIONS_BY_KEY["default_theme"]
    assert opt.parse(" dark ") == "dark"
    try:
        opt.parse("neon")
    except ConfigError as e:
        assert "must be one of" in str(e)
    else:
        raise AssertionError("an unknown theme was accepted")
