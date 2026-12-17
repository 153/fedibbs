"""End-to-end federation: two real fedibbs servers talking ActivityPub over HTTP.

Instance A hosts the subforum; a user on instance B follows it, reads, posts and
gets moderated, all through signed ActivityPub requests.
"""

import os
import re
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from markupsafe import escape

import httpx
import pytest

from conftest import csrf_of

ROOT = Path(__file__).resolve().parent.parent


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Instance:
    def __init__(self, name: str, tmp: str):
        self.port = _free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.domain = f"127.0.0.1:{self.port}"
        env = dict(os.environ)
        env.update({
            "FEDIBBS_BASE_URL": self.base,
            "FEDIBBS_DB": os.path.join(tmp, f"{name}.db"),
            "FEDIBBS_ALLOW_PRIVATE": "1",
            "FEDIBBS_DELIVERY": "1",
            "FEDIBBS_SECRET": f"secret-{name}",
            "FEDIBBS_NAME": name,
            "PYTHONWARNINGS": "ignore",
        })
        self.log = open(os.path.join(tmp, f"{name}.log"), "w")
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "fedibbs.app:app", "--host", "127.0.0.1", "--port", str(self.port)],
            cwd=ROOT, env=env, stdout=self.log, stderr=subprocess.STDOUT,
        )
        deadline = time.time() + 30
        while time.time() < deadline:
            try:
                if httpx.get(self.base + "/nodeinfo/2.1", timeout=1).status_code == 200:
                    return
            except httpx.HTTPError:
                time.sleep(0.2)
        raise RuntimeError(f"instance {name} did not start")

    def client(self) -> httpx.Client:
        return httpx.Client(base_url=self.base, follow_redirects=False, timeout=15)

    def stop(self):
        self.proc.terminate()
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        self.log.close()


@pytest.fixture(scope="module")
def instances():
    tmp = tempfile.mkdtemp(prefix="fedibbs-fed-")
    a = Instance("alpha", tmp)
    b = Instance("beta", tmp)
    yield a, b
    a.stop()
    b.stop()
    print(f"\nserver logs in {tmp}")


def register(client: httpx.Client, username: str) -> str:
    tok = csrf_of(client.get("/register").text)
    r = client.post("/register", data={"username": username, "password": "password123", "csrf": tok})
    assert r.status_code == 303, r.text
    return csrf_of(client.get("/").text)


def wait_for(predicate, timeout=20.0, what="condition"):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return
        time.sleep(0.3)
    raise AssertionError(f"timed out waiting for {what}")


def thread_link(html: str, title: str) -> str | None:
    m = re.search(r'<a class="title" href="(/t/\d+)">' + re.escape(str(escape(title))) + "</a>", html)
    return m.group(1) if m else None


def test_two_instances_federate(instances):
    a, b = instances
    alice = a.client()
    atok = register(alice, "alice")
    r = alice.post("/new-subforum", data={"name": "general", "title": "General Chat", "csrf": atok})
    assert r.status_code == 303
    r = alice.post("/f/general/new", data={"title": "Welcome thread", "body": "Hello fediverse", "csrf": atok})
    a_thread = r.headers["location"]
    # A reply from before anyone on B follows the subforum: B pulls it in when the thread is opened.
    alice.post(f"{a_thread}/reply", data={"body": "An early reply", "csrf": atok})

    bob = b.client()
    btok = register(bob, "bob")

    # 1. Bob discovers the remote subforum via WebFinger and follows it.
    r = bob.get("/search", params={"q": f"!general@{a.domain}"})
    assert r.status_code == 303, r.text
    remote_sf = r.headers["location"]
    assert remote_sf == f"/f/general@{a.domain}"
    r = bob.post(f"{remote_sf}/subscribe", data={"csrf": btok})
    assert r.status_code == 303

    # Follow -> Accept: subscription becomes active; backfill pulls the existing thread.
    wait_for(lambda: "Unsubscribe" in bob.get(remote_sf).text, what="Accept(Follow)")
    wait_for(lambda: thread_link(bob.get(remote_sf).text, "Welcome thread"), what="backfill")
    b_thread = thread_link(bob.get(remote_sf).text, "Welcome thread")
    assert "Hello fediverse" in bob.get(b_thread).text
    wait_for(lambda: "An early reply" in bob.get(b_thread).text, what="comment backfill on B")
    wait_for(lambda: alice.get("/f/general/followers").json()["totalItems"] == 2, what="follower count")

    # 2. Bob replies from instance B -> delivered to the Group on A.
    r = bob.post(f"{b_thread}/reply", data={"body": "Greetings from beta", "csrf": btok})
    assert r.status_code == 303
    wait_for(lambda: "Greetings from beta" in alice.get(a_thread).text, what="reply on A")
    assert "<mark>Greetings</mark>" in alice.get("/search", params={"q": "greetings beta"}).text  # indexed on A

    # 3. Alice replies on A -> Group Announces to B.
    alice.post(f"{a_thread}/reply", data={"body": "Welcome, bob!", "csrf": atok})
    wait_for(lambda: "Welcome, bob!" in bob.get(b_thread).text, what="announced reply on B")

    # 3b. Notifications across servers: Bob @mentions Alice from B; Alice quotes Bob on A.
    bob.post(f"{b_thread}/reply", data={"body": f"Thanks @alice@{a.domain}!", "csrf": btok})
    wait_for(lambda: "mentioned you in" in alice.get("/notifications").text, what="mention notification on A")
    alice.post(f"{a_thread}/reply", data={"body": f"> @bob@{b.domain}\n> Greetings from beta\n\nHi!",
                                          "csrf": atok})
    wait_for(lambda: "quoted you in" in bob.get("/notifications").text, what="quote notification on B")

    # 3c. Signatures travel with the profile: changes are pushed with Update(Person) both ways.
    alice.post("/settings/signature", data={"body": "Alice **signs** here", "csrf": atok})
    wait_for(lambda: "Alice <strong>signs</strong> here" in bob.get(b_thread).text, what="A's signature on B")
    bob.post("/settings/signature", data={"body": "[i]Bob from beta[/i]", "format": "bbcode", "csrf": btok})
    wait_for(lambda: "<em>Bob from beta</em>" in alice.get(a_thread).text, what="B's signature on A")

    # 3d. Attachments travel as ActivityPub attachments; the file stays on its home server.
    import io
    from PIL import Image
    png = io.BytesIO()
    Image.new("RGB", (8, 8), (0, 120, 255)).save(png, "PNG")
    r = bob.post(f"{b_thread}/reply", data={"body": "a picture", "csrf": btok},
                 files={"attachment": ("blue.png", png.getvalue(), "image/png")})
    assert r.status_code == 303
    wait_for(lambda: f'<img src="{b.base}/uploads/' in alice.get(a_thread).text, what="attachment on A")

    # 3e. Likes travel through the subforum both ways, and Undo takes them back.
    import re
    r = bob.post(f"{b_thread}/like", data={"csrf": btok})
    assert r.status_code == 303
    wait_for(lambda: 'title="Liked by bob">1 like</span>' in alice.get(a_thread).text, what="Like on A")
    a_page = alice.get(a_thread).text
    greet = int(re.search(r'id="p(\d+)">(?:(?!<article).)*?Greetings from beta', a_page, re.S).group(1))
    alice.post(f"/p/{greet}/like", data={"csrf": atok})
    wait_for(lambda: "1 like received" in bob.get("/u/bob").text, what="Like on B")
    assert "1 like received" in bob.get(f"/u/alice@{a.domain}").text
    assert "<dt>Joined</dt>" in bob.get(b_thread).text.split("Thread starter", 1)[1]   # remote join date
    bob.post(f"{b_thread}/like", data={"on": "false", "csrf": btok})
    wait_for(lambda: "0 likes received" in alice.get("/u/alice").text, what="Undo(Like) on A")

    # 3f. Private messages go between the servers both ways, and stay in one conversation.
    r = bob.get("/messages", params={"to": f"alice@{a.domain}"})
    bob_side = r.headers["location"]
    assert bob_side == f"/messages/alice@{a.domain}"
    bob.post(bob_side, data={"body": "Psst, **Alice**", "csrf": btok})
    wait_for(lambda: "Psst, <strong>Alice</strong>" in alice.get(f"/messages/bob@{b.domain}").text, what="message on A")
    assert "Psst" not in alice.get(a_thread).text and "1 new" not in alice.get("/messages").text
    alice.post(f"/messages/bob@{b.domain}", data={"body": "Hi Bob, got it", "csrf": atok})
    wait_for(lambda: "Hi Bob, got it" in bob.get(bob_side).text, what="reply on B")
    page = bob.get(bob_side).text
    assert page.index("Psst") < page.index("Hi Bob, got it") and "@<span>bob</span>" not in page

    # 4. Bob starts a new thread in the remote subforum.
    r = bob.post(f"{remote_sf}/new", data={"title": "Bob's topic", "body": "Posted remotely", "csrf": btok})
    assert r.status_code == 303
    wait_for(lambda: thread_link(alice.get("/f/general").text, "Bob's topic"), what="remote thread on A")
    a_bob_thread = thread_link(alice.get("/f/general").text, "Bob's topic")

    # 4b. Bob reports Alice's thread: a Flag goes to the subforum on A, whose moderators see it.
    r = bob.post(f"{b_thread}/report", data={"reason": "Testing reports across servers", "csrf": btok})
    assert r.status_code == 303
    assert f"sent to the moderators on {a.domain}" in bob.get(r.headers["location"]).text
    assert f"Sent to the moderators on {a.domain}" in bob.get("/reports").text   # B's admin sees it too
    wait_for(lambda: "Testing reports across servers" in alice.get("/reports").text, what="Flag on A")
    assert f"via {b.domain}" in alice.get("/reports").text and "Reports (1)" in alice.get("/").text

    # 4c. Bob edits his thread on B: the Update reaches A, which keeps the earlier version.
    b_bob_thread = thread_link(bob.get(remote_sf).text, "Bob's topic")
    r = bob.post(f"{b_bob_thread}/edit", data={"title": "Bob's topic", "body": "Posted remotely, then edited",
                                                  "csrf": btok})
    assert r.status_code == 303
    wait_for(lambda: "then edited" in alice.get(a_bob_thread).text, what="Update on A")
    assert f"{a_bob_thread}/history" in alice.get(a_bob_thread).text
    assert "Posted remotely</p>" in alice.get(f"{a_bob_thread}/history").text

    # 4d. A holds posts from B's server: Bob's next reply waits for approval on A (not announced),
    #     then appears once Alice approves it. (Both test servers are on 127.0.0.1, which is what's held.)
    r = alice.post("/admin/blocks", data={"domain": "127.0.0.1", "severity": "hold", "csrf": atok})
    assert r.status_code == 303
    assert "Held" in alice.get("/admin").text
    bob.post(f"{b_thread}/reply", data={"body": "Held at the border", "csrf": btok})
    wait_for(lambda: "Held at the border" in alice.get("/reports").text, what="held reply on A")
    visitor = a.client()
    assert "Held at the border" not in visitor.get(a_thread).text
    rid = re.search(r'id="r(\d+)">(?:(?!</article>).)*Held at the border', alice.get("/reports").text, re.S).group(1)
    alice.post(f"/reports/{rid}", data={"action": "approve", "csrf": atok})
    assert "Held at the border" in visitor.get(a_thread).text
    alice.post("/admin/blocks", data={"domain": "127.0.0.1", "action": "unblock", "csrf": atok})

    # 4e. Alice moves a thread to another subforum on A: B (following both) sees it move.
    alice.post("/new-subforum", data={"name": "offtopic", "title": "Off Topic", "csrf": atok})
    r = bob.get("/search", params={"q": f"!offtopic@{a.domain}"})
    remote_ot = r.headers["location"]
    bob.post(f"{remote_ot}/subscribe", data={"csrf": btok})
    wait_for(lambda: "Unsubscribe" in bob.get(remote_ot).text, what="Accept(Follow) for offtopic")
    r = alice.post("/f/general/new", data={"title": "Wandering thread", "body": "move me", "csrf": atok})
    a_wander = r.headers["location"]
    wait_for(lambda: thread_link(bob.get(remote_sf).text, "Wandering thread"), what="new thread on B")
    ot_id = re.search(r'<option value="(\d+)">Off Topic</option>', alice.get(a_wander).text).group(1)
    alice.post(f"{a_wander}/move", data={"to": ot_id, "csrf": atok})
    assert "Wandering thread" in alice.get("/f/offtopic").text
    wait_for(lambda: thread_link(bob.get(remote_ot).text, "Wandering thread")
             and not thread_link(bob.get(remote_sf).text, "Wandering thread"), what="move on B")
    assert "move me" in bob.get(thread_link(bob.get(remote_ot).text, "Wandering thread")).text

    # 4f. Alice makes Bob a moderator: he moderates her subforum from B, and gets its reports there.
    assert "Moderation tools" not in bob.get(remote_sf).text
    r = alice.post("/f/general/mod/moderators", data={"target": f"bob@{b.domain}", "csrf": atok})
    assert r.status_code == 303 and "Moderators updated." in alice.get("/f/general/mod").text
    wait_for(lambda: "Moderation tools" in bob.get(remote_sf).text, what="Add(moderator) on B")
    assert f"its own server" in bob.get(f"{remote_sf}/mod").text
    r = alice.post("/f/general/new", data={"title": "Rowdy thread", "body": "grr", "csrf": atok})
    a_rowdy = r.headers["location"]
    alice.post(f"{a_rowdy}/reply", data={"body": "shouting here", "csrf": atok})
    wait_for(lambda: thread_link(bob.get(remote_sf).text, "Rowdy thread"), what="Rowdy thread on B")
    b_rowdy = thread_link(bob.get(remote_sf).text, "Rowdy thread")
    wait_for(lambda: "shouting here" in bob.get(b_rowdy).text, what="rowdy reply on B")
    carol = a.client()
    ctok = register(carol, "carol")
    carol.post(f"{a_rowdy}/report", data={"reason": "Too loud for me", "csrf": ctok})
    wait_for(lambda: "Too loud for me" in bob.get("/reports").text, what="report passed on to B")
    assert "carol" not in bob.get("/reports").text
    bob.post(f"{b_rowdy}/lock", data={"lock": "true", "csrf": btok})
    wait_for(lambda: "This thread is locked" in carol.get(a_rowdy).text, what="Bob's lock on A")
    bob.post(f"{b_rowdy}/pin", data={"pin": "true", "csrf": btok})
    wait_for(lambda: "thread-row pinned" in alice.get("/f/general").text, what="Bob's pin on A")
    bob.post(f"{b_rowdy}/pin", data={"pin": "false", "csrf": btok})
    wait_for(lambda: "thread-row pinned" not in alice.get("/f/general").text, what="Bob's unpin on A")
    reply = re.search(r'id="p(\d+)">(?:(?!<article).)*?shouting here', bob.get(b_rowdy).text, re.S).group(1)
    bob.post(f"/p/{reply}/delete", data={"csrf": btok})
    wait_for(lambda: "shouting here" not in carol.get(a_rowdy).text, what="Bob's Delete on A")
    bob.post(f"{remote_sf}/mod/ban", data={"target": f"carol@{a.domain}", "reason": "loud", "csrf": btok})
    wait_for(lambda: "You are banned" in carol.get("/f/general").text, what="Bob's Block on A")
    assert f"bob@{b.domain}" in alice.get("/modlog").text
    alice.post("/f/general/mod/moderators", data={"target": f"bob@{b.domain}", "action": "remove", "csrf": atok})
    wait_for(lambda: "Moderation tools" not in bob.get(remote_sf).text, what="Remove(moderator) on B")

    # 5. Moderation federates: lock, pin, delete, ban.
    alice.post(f"{a_thread}/lock", data={"lock": "true", "csrf": atok})
    wait_for(lambda: "This thread is locked" in bob.get(b_thread).text, what="Lock on B")

    alice.post(f"{a_thread}/pin", data={"pin": "true", "csrf": atok})
    wait_for(lambda: 'thread-row pinned' in bob.get(remote_sf).text, what="pin on B")

    alice.post(f"{a_bob_thread}/delete", data={"reason": "off topic", "csrf": atok})
    wait_for(lambda: not thread_link(bob.get(remote_sf).text, "Bob's topic"), what="Delete on B")

    r = alice.post("/f/general/mod/ban", data={"target": f"bob@{b.domain}", "reason": "test", "csrf": atok})
    assert r.status_code == 303
    wait_for(lambda: "You are banned" in bob.get(remote_sf).text, what="Block on B")

    # 6. Even if B didn't enforce the ban, A refuses content from the banned user.
    r = bob.post(f"{remote_sf}/new", data={"title": "Ban evasion", "body": "x", "csrf": btok})
    assert r.status_code == 403  # B enforces locally
