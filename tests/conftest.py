import os
import re
import tempfile

# Configure before fedibbs is imported anywhere.
_tmp = tempfile.mkdtemp(prefix="fedibbs-test-")
os.environ["FEDIBBS_CONFIG"] = os.path.join(_tmp, "no-config.toml")  # ignore any real config.toml
os.environ["FEDIBBS_DB"] = os.path.join(_tmp, "test.db")
os.environ["FEDIBBS_BASE_URL"] = "http://testserver"
os.environ["FEDIBBS_DELIVERY"] = "0"
os.environ["FEDIBBS_SECRET"] = "test-secret"
os.environ["FEDIBBS_CAPTCHA"] = "0"  # tests that need it turn it back on
os.environ["FEDIBBS_DISCOVERY"] = "0"  # no network crawling; test_network_directory calls the crawler itself
os.environ["FEDIBBS_LINK_PREVIEWS"] = "0"  # no outside fetches; test_link_previews turns it on

import pytest  # noqa: E402

CSRF_RE = re.compile(r'name="csrf" value="([^"]+)"')


def csrf_of(html: str) -> str:
    m = CSRF_RE.search(html)
    assert m, "no csrf token in page"
    return m.group(1)


@pytest.fixture(autouse=True)
def _reset_login_limits():
    from fedibbs import ratelimit
    ratelimit.account_failures.clear()
    ratelimit.address_failures.clear()
    ratelimit.discover_fetches_anon.clear()
    ratelimit.discover_fetches_user.clear()
    ratelimit.refreshes_user.clear()
    ratelimit.refreshes_guest.clear()
    ratelimit.refreshes_shared.clear()
    ratelimit.guest_views.clear()
    yield


@pytest.fixture(scope="session")
def app():
    from fedibbs.app import app as fastapi_app
    return fastapi_app


@pytest.fixture
def make_client(app):
    from fastapi.testclient import TestClient

    clients = []

    def factory():
        c = TestClient(app, follow_redirects=False)
        c.__enter__()
        clients.append(c)
        return c

    yield factory
    for c in clients:
        c.__exit__(None, None, None)


def register(client, username, password="password123"):
    token = csrf_of(client.get("/register").text)
    r = client.post("/register", data={"username": username, "password": password, "csrf": token})
    assert r.status_code == 303, r.text
    return csrf_of(client.get("/").text)
