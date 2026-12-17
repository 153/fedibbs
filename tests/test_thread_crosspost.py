"""Posting a thread in another subforum too."""

import re

from conftest import register
from test_polls import _uid
from test_subforum_nesting import _admin, _new_sf, _sf


def _thread(c, tok, sf, title, body="x", **extra):
    r = c.post(f"/f/{sf}/new", data={"title": title, "body": body, "csrf": tok, **extra})
    return int(r.headers["location"].rsplit("/", 1)[1])


def _field(page, name):
    import html
    m = re.search(rf'<textarea[^>]*name="{name}"[^>]*>(.*?)</textarea>', page, re.S)
    return html.unescape(m.group(1)).strip()


def test_crosspost(make_client):
    n = _uid()
    a, m = make_client(), make_client()
    tok, mtok = _admin(a, f"xadmin{n}"), register(m, f"xmember{n}")
    for name in (f"xone{n}", f"xtwo{n}", f"xthree{n}", f"xclosed{n}"):
        _new_sf(a, tok, name)
    a.post(f"/f/xclosed{n}/mod/settings", data={"title": "Closed", "restricted": "true", "csrf": tok})
    t = _thread(a, tok, f"xone{n}", "Big [news] *now*", "Read **this**")

    page = m.get(f"/t/{t}/crosspost").text
    assert f"Xtwo{n}" in page and f'<option value="{_sf(f"xone{n}").id}"' not in page
    assert f'<option value="{_sf(f"xclosed{n}").id}"' not in page
    r = m.get(f"/t/{t}/crosspost", params={"to": _sf(f"xtwo{n}").id})
    assert r.headers["location"] == f"/f/xtwo{n}/new?crosspost={t}"
    form = m.get(r.headers["location"]).text
    body = _field(form, "body")
    assert "Crossposted from [" in body and f"> @xadmin{n}\n> Read **this**" in body and f'name="crosspost" value="{t}"' in form
    t2 = _thread(m, mtok, f"xtwo{n}", "Big news", body, crosspost=t)
    copy = m.get(f"/t/{t2}").text
    assert f'<a href="/t/{t}"' in copy and "Big [news] *now*</a>" in copy          # its link, to our own copy
    assert re.search(rf'Also posted in\s+<a href="/t/{t}">Xone{n}</a> \(0 replies\)', copy)
    assert re.search(rf'Also posted in\s+<a href="/t/{t2}">Xtwo{n}</a>', a.get(f"/t/{t}").text)
    assert "quoted you" in a.get("/notifications").text

    # A crosspost of a crosspost belongs with them all; your own text isn't quoted.
    own = _field(m.get(f"/f/xthree{n}/new", params={"crosspost": t2}).text, "body")
    assert own.count("Crossposted from") == 2 and "> Crossposted" not in own
    t3 = _thread(m, mtok, f"xthree{n}", "Big news again", "y", crosspost=t2)
    page = a.get(f"/t/{t}").text
    assert f"Xtwo{n}</a> (0 replies)," in page and f'<a href="/t/{t3}">' in page
    a.post(f"/t/{t}/delete", data={"csrf": tok})
    assert f'<a href="/t/{t}">Xone' not in m.get(f"/t/{t2}").text and f'<a href="/t/{t3}">' in m.get(f"/t/{t2}").text
    assert m.get(f"/t/{t}/crosspost").status_code in (404, 410)


def test_private_threads_cannot_be_crossposted(make_client):
    from fedibbs.db import SessionLocal
    from fedibbs.models import Thread
    n = _uid()
    a, m = make_client(), make_client()
    tok, mtok = _admin(a, f"xpadmin{n}"), register(m, f"xpmember{n}")
    a.post("/new-subforum", data={"name": f"xpriv{n}", "title": "Priv", "visibility": "members", "csrf": tok})
    _new_sf(a, tok, f"xpub{n}")
    t = _thread(a, tok, f"xpriv{n}", "Between us", "secret")
    assert "/crosspost" not in m.get(f"/t/{t}").text
    assert m.get(f"/t/{t}/crosspost").status_code == 403
    assert m.get(f"/f/xpub{n}/new", params={"crosspost": t}).status_code == 403
    assert m.post(f"/f/xpub{n}/new", data={"title": "x", "body": "y", "crosspost": t, "csrf": mtok}).status_code == 403
    # A public thread crossposted into a private subforum: guests aren't told where.
    pub = _thread(a, tok, f"xpub{n}", "Open", "z")
    copy = _thread(a, tok, f"xpriv{n}", "Open, privately", "z", crosspost=pub)
    with SessionLocal() as db:
        assert db.get(Thread, copy).crosspost_of_id == pub
    assert "Also posted in" in m.get(f"/t/{pub}").text
    assert "Also posted in" not in make_client().get(f"/t/{pub}").text


def test_merging_a_crosspost_into_its_original(make_client):
    n = _uid()
    a = make_client()
    tok = _admin(a, f"xmadmin{n}")
    _new_sf(a, tok, f"xma{n}")
    _new_sf(a, tok, f"xmb{n}")
    t = _thread(a, tok, f"xma{n}", "One")
    t2 = _thread(a, tok, f"xmb{n}", "Two", crosspost=t)
    a.post(f"/t/{t}/merge", data={"into": str(t2), "csrf": tok})
    assert "Also posted in" not in a.get(f"/t/{t2}").text
