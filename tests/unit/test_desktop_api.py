import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DESKTOP = ROOT / "desktop"
if str(DESKTOP) not in sys.path:
    sys.path.insert(0, str(DESKTOP))

import api  # noqa: E402


class FakeResponse:
    def __init__(self, status, location="", payload=None):
        self.status_code = status
        self.headers = {"Location": location} if location else {}
        self._payload = payload or {}

    def json(self):
        return self._payload


class FakeSession:
    def __init__(self):
        self.calls = []

    def post(self, url, data=None, timeout=None, allow_redirects=True):
        self.calls.append({"url": url, "data": data,
                           "allow_redirects": allow_redirects})
        if url.startswith("http://"):
            return FakeResponse(302, "https://example.com/login")
        return FakeResponse(200)


def test_normalize_base_scheme():
    assert api.normalize_base("meeting.zbdl.eu.cc") == \
        "https://meeting.zbdl.eu.cc"
    assert api.normalize_base("192.168.110.14:8000") == \
        "http://192.168.110.14:8000"
    assert api.normalize_base("nas:8000") == "http://nas:8000"
    assert api.normalize_base("https://example.com/") == "https://example.com"
    assert api.normalize_base("") == ""


def test_login_post_follows_redirect_keeping_form():
    client = api.ApiClient("http://example.com", False, "")
    session = FakeSession()
    client.session = session

    response, effective = client._post_login(
        "http://example.com", "alice", "secret")

    assert response.status_code == 200
    assert effective == "https://example.com"
    assert [call["url"] for call in session.calls] == [
        "http://example.com/login", "https://example.com/login"]
    assert session.calls[0]["allow_redirects"] is False
    assert session.calls[1]["data"] == {
        "username": "alice", "password": "secret"}
