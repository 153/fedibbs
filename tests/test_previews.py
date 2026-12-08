"""Link previews: a card for a post's first outside link, with a locally served copy of its image."""

import io
import re

import pytest

from conftest import register


def _png(w, h, color=(200, 40, 40)):
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, "PNG")
    return buf.getvalue()


STORY = b"""<!doctype html><html><head>
<meta charset="utf-8">
<title>Ignored when og:title is there</title>
<meta property="og:title" content="A  big   story &amp; more">
<meta property="og:description" content="What happened, in short.">
<meta property="og:site_name" content="News Example">
<meta property="og:image" content="/img/lead.png">
</head><body><meta property="og:title" content="not this one"></body></html>"""

PAGES = {
    "https://news.example/story": ("text/html", STORY),
    "https://news.example/img/lead.png": ("image/png", _png(800, 400)),
    "https://bare.example/page": ("text/html", b"<html><head><title> Just a title </title></head></html>"),
    "https://empty.example/": ("text/html", b"<html><body>no head at all</body></html>"),
}


@pytest.fixture
def previews_on(monkeypatch):
    from fedibbs import previews
    from fedibbs.config import settings
    calls = []

    def fake_download(url, limit, types, truncate=False):
        calls.append(url)
        if url not in PAGES:
            raise previews.PreviewError("HTTP 404")
        ctype, body = PAGES[url]
        if not any(ctype.startswith(t) for t in types):
            raise previews.PreviewError("wrong type")
        return url, None, body

    monkeypatch.setattr(settings, "link_previews", True)
    monkeypatch.setattr(previews, "SYNC", True)
    monkeypatch.setattr(previews, "download", fake_download)
    return calls


def _card(html):
    m = re.search(r'<a class="link-card[^"]*" href="([^"]+)".*?</a>', html, re.S)
    return m and m.group(0)


def test_preview_card_for_first_link(make_client, previews_on):
    c = make_client()
    tok = register(c, "linker")
    c.post("/new-subforum", data={"name": "links", "title": "Links", "csrf": tok})
    r = c.post("/f/links/new", data={"title": "Look", "csrf": tok,
                                     "body": "Read [this](https://news.example/story#top) first."})
    thread = r.headers["location"].split("#")[0]
    page = c.get(thread).text
    card = _card(page)
    assert card and 'href="https://news.example/story"' in card
    assert "A big story &amp; more" in card and "What happened, in short." in card and "News Example" in card
    img = re.search(r'src="(/link-previews/\d+/image)"', card).group(1)
    r = c.get(img)
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"
    from PIL import Image
    assert max(Image.open(io.BytesIO(r.content)).size) <= 640      # shrunk copy, not the original
    assert previews_on.count("https://news.example/story") == 1

    # A reply linking the same page shares the preview: no second fetch.
    c.post(f"{thread}/reply", data={"body": "Also https://news.example/story", "csrf": tok})
    assert previews_on.count("https://news.example/story") == 1
    assert c.get(thread).text.count('<a class="link-card') == 2

    # Links inside quotes, mentions and YouTube links don't get cards.
    c.post(f"{thread}/reply", data={"csrf": tok, "body":
           "> [quoted](https://bare.example/page)\n\nhttps://www.youtube.com/watch?v=dQw4w9WgXcQ"})
    assert c.get(thread).text.count('<a class="link-card') == 2
    assert "https://bare.example/page" not in previews_on

    # Editing to another link changes the card; a page without a title gets none.
    tid = thread.rsplit("/", 1)[1]
    c.post(f"/t/{tid}/edit", data={"title": "Look", "body": "Now https://bare.example/page", "csrf": tok})
    card = _card(c.get(thread).text)
    assert "Just a title" in card and "bare.example" in card and "<img" not in card
    c.post(f"/t/{tid}/edit", data={"title": "Look", "body": "Now https://empty.example/", "csrf": tok})
    page = c.get(thread).text
    assert "Just a title" not in page and "https://empty.example/" in previews_on
    assert page.count('<a class="link-card') == 1          # just the reply's

    # Turned off: no cards, and nothing new is fetched.
    from fedibbs.config import settings
    settings.link_previews = False
    assert '<a class="link-card' not in c.get(thread).text
    c.post(f"{thread}/reply", data={"body": "https://elsewhere.example/x", "csrf": tok})
    assert "https://elsewhere.example/x" not in previews_on


def test_parse_page_and_thumbnail():
    from fedibbs import previews
    meta = previews.parse_page("<head><title>Caf\xe9</title><meta name=description content=' a  b '>".encode("latin-1"),
                               "iso-8859-1")
    assert meta["title"] == "Café" and meta["description"] == "a b" and meta["image"] is None
    meta = previews.parse_page(b'<meta name="twitter:title" content="T"><meta name="twitter:image" content="x.png">')
    assert meta["title"] == "T" and meta["image"] == "x.png"
    assert len(previews.parse_page(b"<title>" + b"x" * 1000 + b"</title>")["title"]) == 300

    data, kind = previews.thumbnail(_png(1600, 900))
    assert kind == "image/jpeg"
    with pytest.raises(previews.PreviewError):
        previews.thumbnail(_png(16, 16))          # an icon or tracking pixel
    with pytest.raises(previews.PreviewError):
        previews.thumbnail(b"<svg></svg>")


def test_download_refuses_private_addresses():
    from fedibbs import previews
    for url in ("https://127.0.0.1/", "https://10.0.0.1/page", "http://news.example/", "file:///etc/passwd"):
        with pytest.raises(previews.PreviewError):
            previews.download(url, 1000, previews.HTML_TYPES, truncate=True)


def test_bare_addresses_become_links():
    from fedibbs.content import render
    assert render("See https://news.example/story.") == (
        '<p>See <a href="https://news.example/story" rel="nofollow noopener noreferrer">'
        'https://news.example/story</a>.</p>')
    assert 'href="https://en.wikipedia.org/wiki/Foo_(bar)"' in render("(https://en.wikipedia.org/wiki/Foo_(bar))")
    assert 'href="https://x.org/?a=1&amp;b=2"' in render("https://x.org/?a=1&b=2, then")
    # Not inside code, and existing links stay as they are.
    assert "<a" not in render("`https://code.example/`")
    assert render("[x](https://y.example/)").count("<a ") == 1
    assert render("[url]https://a.example/[/url] https://b.example/", "bbcode").count("<a ") == 2
    assert "onmouseover" not in render('https://x.org/"onmouseover="y').split("</a>")[0]
