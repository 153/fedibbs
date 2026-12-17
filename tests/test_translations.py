"""The interface in other languages: choosing one, the translation files, and what must stay English."""
import json
import re

import pytest

from conftest import csrf_of, register
from fedibbs import i18n


def texts(code="de"):
    return [m for m in i18n._messages(code) if m.id]


def _forms(message):
    ids = [message.id] if isinstance(message.id, str) else list(message.id)
    strings = [message.string] if isinstance(message.string, str) else list(message.string)
    return ids, [s for s in strings if s]


def test_language_is_chosen_from_header_cookie_and_account(make_client):
    c = make_client()
    page = c.get("/login").text
    assert '<html lang="en"' in page and "Log in" in page and "js-text" not in page

    page = c.get("/login", headers={"accept-language": "xx, de-AT;q=0.8, en;q=0.5"}).text
    assert '<html lang="de"' in page and "Anmelden" in page
    assert c.get("/login", headers={"accept-language": "xx"}).text.count('<html lang="en"') == 1

    # The footer's switch: a cookie for visitors, which beats the browser.
    r = c.post("/language", data={"language": "de", "back": "/login", "csrf": csrf_of(page)})
    assert r.status_code == 303 and r.headers["location"] == "/login"
    page = c.get("/login", headers={"accept-language": "en"}).text
    assert '<html lang="de"' in page
    for back in ("//evil.example", "https://evil.example", "/\\evil.example"):
        r = c.post("/language", data={"language": "auto", "back": back, "csrf": csrf_of(page)})
        assert r.headers["location"] == "/"
    assert '<html lang="en"' in c.get("/login").text
    assert c.post("/language", data={"language": "xx", "csrf": csrf_of(page)}).status_code == 400

    # An account's setting beats both.
    token = register(c, "sprecher")
    c.post("/language", data={"language": "de", "back": "/", "csrf": token})
    page = c.get("/settings", headers={"accept-language": "en"}).text
    assert '<html lang="de"' in page and "Einstellungen" in page
    assert '<option value="de" lang="de" selected>Deutsch</option>' in page


def test_pages_scripts_and_errors_are_translated(make_client):
    c = make_client()
    token = register(c, "ueber")
    c.post("/new-subforum", data={"name": "sprachen", "title": "Sprachen & <b>mehr</b>", "csrf": token})
    thread = c.post("/f/sprachen/new", data={"title": "Hello %s 100%", "body": "Reply", "csrf": token}).headers["location"]
    c.post(f"{thread}/reply", data={"body": "Log in", "csrf": token})
    c.post("/language", data={"language": "de", "back": "/", "csrf": token})

    page = c.get(thread).text
    assert "Antwort schreiben" in page and "gerade eben" in page
    assert "Hello %s 100%" in page and "<p>Log in</p>" in page      # what people write stays as it is
    script = json.loads(re.search(r'<script type="application/json" id="js-text">(.*?)</script>', page, re.S)[1])
    assert script["Load more"] == "Mehr laden" and "Log in" not in script

    page = c.get("/f/sprachen/mod").text
    assert "Sprachen &amp; &lt;b&gt;mehr&lt;/b&gt; moderieren" in page and "<b>mehr</b>" not in page
    assert "Dieses Thema gibt es nicht." in c.get("/t/999999").text
    for path in ("/", "/f/sprachen", "/f/sprachen/new", "/settings", "/search?q=hello", "/discover", "/help/formatting", "/messages",
                 "/notifications", "/bookmarks", "/drafts", "/unread", "/reports", "/u/ueber", "/new-subforum", "/modlog"):
        r = c.get(path)
        assert r.status_code in (200, 403), path
        assert '<html lang="de"' in r.text, path


def test_what_is_kept_for_others_stays_english(make_client):
    c = make_client()
    token = register(c, "protokoll")
    c.post("/new-subforum", data={"name": "protokolle", "title": "Protokolle", "csrf": token})
    c.post("/language", data={"language": "de", "back": "/", "csrf": token})
    c.post("/f/protokolle/mod/slow-mode", data={"seconds": "60", "csrf": token})
    from sqlalchemy import select

    from fedibbs.db import SessionLocal
    from fedibbs.models import ModLogEntry
    with SessionLocal() as db:
        entry = db.scalars(select(ModLogEntry).order_by(ModLogEntry.id.desc())).first()
        assert entry.action == "slow_mode" and entry.reason == "One post every 1 minute per person."


def test_values_are_escaped_and_missing_texts_stay_english():
    from fedibbs.web.deps import templates
    with i18n.using("de"):
        t = templates.env.from_string("{{ _('Copy @%(handle)s', handle=h) }} {{ tr(h) }} {{ _('<b>No such text</b>') }}")
        assert t.render(h="<i>") == "@&lt;i&gt; kopieren &lt;i&gt; <b>No such text</b>"
        assert i18n.ngettext("%(num)s day ago", "%(num)s days ago", 1) == "vor 1 Tag"
        assert i18n.ngettext("%(num)s day ago", "%(num)s days ago", 3) == "vor 3 Tagen"
    assert i18n._("Log in") == "Log in"


def test_each_language_counts_its_own_way():
    def replies(code):
        with i18n.using(code):
            return [i18n.ngettext("%(num)s reply", "%(num)s replies", n) for n in (0, 1, 2)]
    assert replies("de") == ["0 Antworten", "1 Antwort", "2 Antworten"]
    assert replies("fr") == ["0 réponse", "1 réponse", "2 réponses"]
    assert replies("id") == ["0 balasan", "1 balasan", "2 balasan"]
    assert i18n.languages()["id"] == "Bahasa Indonesia"


@pytest.mark.parametrize("code", [c for c in i18n.languages() if c != i18n.SOURCE])
def test_translations_fit_their_texts(code):
    for m in texts(code):
        ids, strings = _forms(m)
        for s in strings:
            names = set(re.findall(r"%\((\w+)\)s", s))
            assert names == set(re.findall(r"%\((\w+)\)s", " ".join(ids))), s
            if names:
                assert s % {n: "x" for n in names}      # no stray % signs
            assert sorted(re.findall(r"<[^>!-]+>", s)) == sorted(re.findall(r"<[^>!-]+>", ids[-1])), s
            # Many are used inside title="…".
            assert '"' not in re.sub(r"<[^>]+>", "", s), s


def test_files_match_the_code():
    """If this fails, run: python -m fedibbs translations"""
    from fedibbs.translate import collect
    wanted = {m.id if isinstance(m.id, str) else tuple(m.id) for m in collect() if m.id}
    for code in i18n.languages():
        if code != i18n.SOURCE:
            assert {m.id if isinstance(m.id, str) else tuple(m.id) for m in texts(code)} == wanted
