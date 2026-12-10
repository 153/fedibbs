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


ACCENT_RE = re.compile(r'href="/accent/([0-9a-f]{6})\.css"')


def accent_of(client, path="/"):
    m = ACCENT_RE.search(client.get(path).text)
    return m and m.group(1)


def test_accent_colour(make_client):
    from fedibbs import themes
    c = make_client()
    tok = csrf_of(c.get("/").text)
    assert accent_of(c) is None
    c.post("/theme", data={"accent": "#D23F8F", "csrf": tok})
    assert accent_of(c) == "d23f8f"
    c.post("/theme", data={"theme": "dark", "csrf": tok})            # changing the theme keeps the accent
    assert accent_of(c) == "d23f8f" and theme_of(c) == "dark"
    assert c.post("/theme", data={"accent": "red", "csrf": tok}).status_code == 400
    c.post("/theme", data={"accent_reset": "1", "accent": "#123456", "csrf": tok})
    assert accent_of(c) is None

    # Logged in: saved on the account, from the footer or from settings (presets and any colour).
    tok = register(c, "accent_user")
    c.post("/theme", data={"accent": "2f9a4a", "csrf": tok})
    assert accent_of(c) == "2f9a4a"
    c.post("/theme", data={"accent": "", "csrf": tok}, headers={"X-Requested-With": "fetch"})   # empty: kept
    assert accent_of(c) == "2f9a4a"
    c.post("/theme", data={"accent_reset": "1", "csrf": tok}, headers={"X-Requested-With": "fetch"})
    assert accent_of(c) is None
    c.post("/theme", data={"accent": "2f9a4a", "csrf": tok})
    assert re.search(r'name="accent" value="2f9a4a" checked', c.get("/settings").text)
    c.post("/settings/display", data={"accent": "custom", "accent_custom": "#ffd400", "csrf": tok})
    assert accent_of(c) == "ffd400"
    assert re.search(r'name="accent" value="custom" checked', c.get("/settings").text)
    c.post("/settings/display", data={"accent": "", "accent_custom": "#ffd400", "csrf": tok})
    assert accent_of(c) is None

    # The stylesheet keeps links readable: yellow is darkened on light themes, kept on dark ones.
    css = c.get("/accent/ffd400.css")
    assert css.status_code == 200 and css.headers["content-type"].startswith("text/css")
    light = re.search(r"\[data-theme=light\][^{]*\{\s*--accent: (#[0-9a-f]{6})", css.text).group(1)
    dark = re.search(r"\[data-theme=dark\][^{]*\{\s*--accent: (#[0-9a-f]{6})", css.text).group(1)
    assert themes.contrast(light, "#ffffff") >= 4.5 and themes.contrast(dark, "#1d2027") >= 4.5
    assert dark == "#ffd400" and light != "#ffd400"
    assert c.get("/accent/FFD400.css").status_code == 404
    assert c.get("/accent/nope.css").status_code == 404
