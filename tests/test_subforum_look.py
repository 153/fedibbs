"""Subforum logos and moderators' own CSS."""

import io

import pytest

from conftest import register
from test_polls import _uid
from test_subforum_nesting import _admin, _new_sf, _sf


def test_css_is_confined_to_the_content():
    from fedibbs.subforum_css import compile_css
    css = compile_css("""/* look */
:root { --bg: #eee; }
body main .post, .thread-row:is(.a, .b) > a { color: rgb(1, 2, 3) }
html[data-theme="dark"] .post { color: red; }
[data-theme=amber] { --bg: #000 }
@media (max-width: 600px) { h1, *  { margin: 0 } }
@keyframes spin { from { opacity: 0 } 50%, to { opacity: 1 } }
.x::before { content: "} url(x) /* not a comment */ {"; }
main.foo:hover { color: blue }""")
    for want in (".sf-style { --bg: #eee; }", ".sf-style .post, .sf-style .thread-row:is(.a, .b) > a {",
                 "[data-theme=dark] .sf-style .post {", "[data-theme=amber] .sf-style {", "from { opacity: 0 }",
                 ".sf-style h1, .sf-style * {", "50%, to {", 'content: "} url(x) /* not a comment */ {"',
                 ".sf-style.foo:hover {"):
        assert want in css, (want, css)
    assert "look" not in css
    assert compile_css("") == "\n"


@pytest.mark.parametrize("css", [
    "a { background: url(https://evil.example/x) }",
    "a { background: URL (x); b: u/**/rl(x) ; c: url(x) }",
    "a { background: \\75rl(x) }",
    'a { background: image-set("https://evil.example/x" 1x) }',
    'a { background: -webkit-image-set("x" 1x) }',
    '@import "https://evil.example/x.css";',
    "@font-face { font-family: x; src: local(x) }",
    "@charset 'x';",
    "a { color: red } } header.site { display: none }",
    "a { color: rgb(1 } header.site { display: none } b { x: ) }",
    "a { color: red; header.site & { display: none } }",
    "body:has(&) header { display: none }",
    "~ footer { display: none }",
    "[data-theme=dark] ~ footer { display: none }",
    "a, { color: red }",
    "a { color: red",
    'a { content: "x }',
    "/* a { }",
    "color: red;",
    "header",
    "@layer x { a { color: red } }",
    "@keyframes x { body { display: none } }",
    "a { } <!-- b { } -->",
    "@media print {" * 50 + "}" * 50,
    "a{}" * 10_000,
])
def test_css_that_is_refused(css):
    from fedibbs.subforum_css import CssError, compile_css
    with pytest.raises(CssError):
        compile_css(css)


def test_subforum_css_and_who_sees_it(make_client, monkeypatch):
    from fedibbs.config import settings
    n = _uid()
    a, m, guest = make_client(), make_client(), make_client()
    tok, mtok = _admin(a, f"lookadmin{n}"), register(m, f"lookmember{n}")
    name = f"look{n}"
    _new_sf(a, tok, name)
    t = a.post(f"/f/{name}/new", data={"title": "T", "body": "x", "csrf": tok}).headers["location"]
    assert "sf-style" not in guest.get(f"/f/{name}").text
    assert m.post(f"/f/{name}/mod/css", data={"css": "a{color:red}", "csrf": mtok}).status_code == 403
    r = a.post(f"/f/{name}/mod/css", data={"css": ".box { background: url(x) }", "csrf": tok})
    assert r.status_code == 400 and "url() isn&#39;t allowed" in r.text and ".box { background: url(x) }" in r.text
    a.post(f"/f/{name}/mod/css", data={"css": ".box { color: red }", "csrf": tok})
    for path in (f"/f/{name}", t):
        page = guest.get(path).text
        assert f'href="/f/{name}/style.css?v=' in page and 'class="sf-style"' in page
    css = guest.get(f"/f/{name}/style.css")
    assert css.headers["content-type"].startswith("text/css") and ".sf-style .box { color: red }" in css.text
    # The page where it's edited, and the rest of the site, never use it.
    assert "style.css?v=" in a.get(f"/f/{name}/mod").text and f"/f/{name}/style.css" not in a.get(f"/f/{name}/mod").text
    assert f"/f/{name}/style.css" not in guest.get("/").text
    # Readers and admins can turn it off.
    m.post("/settings/display", data={"plain_subforums": "true", "csrf": mtok})
    assert "sf-style" not in m.get(f"/f/{name}").text
    monkeypatch.setattr(settings, "subforum_css", False)
    assert "sf-style" not in guest.get(f"/f/{name}").text and guest.get(f"/f/{name}/style.css").status_code == 404


def test_subforum_logo(make_client):
    from PIL import Image
    n = _uid()
    a, m = make_client(), make_client()
    tok, mtok = _admin(a, f"logoadmin{n}"), register(m, f"logomember{n}")
    name = f"logo{n}"
    _new_sf(a, tok, name)
    png = io.BytesIO()
    Image.new("RGB", (300, 200), (0, 120, 255)).save(png, "PNG")
    files = {"logo": ("l.png", png.getvalue(), "image/png")}
    assert m.post(f"/f/{name}/mod/logo", data={"csrf": mtok}, files=files).status_code == 403
    a.post(f"/f/{name}/mod/logo", data={"csrf": tok}, files=files)
    url = _sf(name).logo_url
    assert url.startswith("/subforum-logos/")
    with Image.open(io.BytesIO(m.get(url).content)) as im:
        assert im.size == (128, 128)
    assert url in m.get(f"/f/{name}").text and url in m.get("/").text
    actor = m.get(f"/f/{name}", headers={"accept": "application/activity+json"}).json()
    assert actor["icon"]["url"].endswith(url) and actor["icon"]["url"].startswith("http")
    a.post(f"/f/{name}/mod/visibility", data={"visibility": "members", "csrf": tok})
    assert make_client().get(url).status_code == 404 and m.get(url).status_code == 200
    a.post(f"/f/{name}/mod/logo", data={"csrf": tok, "action": "remove"})
    assert _sf(name).logo_url is None and m.get(url).status_code == 404


def test_saving_settings_keeps_the_description(make_client):
    n = _uid()
    a = make_client()
    tok = _admin(a, f"descadmin{n}")
    name = f"desc{n}"
    a.post("/new-subforum", data={"name": name, "title": "D", "description": "All **about** it\n\n- one\n- two", "csrf": tok})
    before = _sf(name).description
    page = a.get(f"/f/{name}/mod").text
    assert "All **about** it" in page
    text = page.split('<textarea name="description"', 1)[1].split(">", 1)[1].split("</textarea>")[0]
    a.post(f"/f/{name}/mod/settings", data={"title": "New title", "description": text.replace("\n", "\r\n"), "csrf": tok})
    assert _sf(name).title == "New title" and _sf(name).description == before
    a.post(f"/f/{name}/mod/settings", data={"title": "D", "description": "", "csrf": tok})
    assert _sf(name).description == ""
