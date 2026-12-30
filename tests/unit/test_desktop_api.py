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


class FakeHomeRedirectSession:
    """登录成功后服务端 302 到首页：不能再 POST 首页，否则得到 405。"""

    def __init__(self):
        self.calls = []

    def post(self, url, data=None, timeout=None, allow_redirects=True):
        self.calls.append(("POST", url))
        return FakeResponse(302, "/")

    def get(self, url, timeout=None):
        self.calls.append(("GET", url))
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


def test_login_follows_home_redirect_with_get():
    client = api.ApiClient("http://192.168.110.14:8000", False, "")
    session = FakeHomeRedirectSession()
    client.session = session

    response, effective = client._post_login(
        "http://192.168.110.14:8000", "alice", "secret")

    assert response.status_code == 200
    assert effective == "http://192.168.110.14:8000"
    assert session.calls == [
        ("POST", "http://192.168.110.14:8000/login"),
        ("GET", "http://192.168.110.14:8000/"),
    ]


class JsonResponse:
    def __init__(self, payload, status=200):
        self.status_code = status
        self._payload = payload

    def json(self):
        return self._payload


class FakeChunkSession:
    def __init__(self):
        self.calls = []

    def post(self, url, data=None, files=None, timeout=None, **kwargs):
        self.calls.append({"url": url, "data": dict(data or {}),
                           "files": files})
        if url.endswith("/api/meetings/chunk"):
            return JsonResponse({"ok": True})
        if url.endswith("/api/meetings/complete"):
            return JsonResponse({"uid": "u-1"})
        if url.endswith("/api/meetings"):
            return JsonResponse({"uid": "u-1"})
        return JsonResponse({})


def test_upload_uses_chunks_for_large_file(monkeypatch, tmp_path):
    monkeypatch.setattr(api.ApiClient, "CHUNK_SIZE", 512)
    monkeypatch.setattr(api.ApiClient, "CHUNK_THRESHOLD", 256)
    path = tmp_path / "长会议.wav"
    path.write_bytes(b"x" * 1200)
    client = api.ApiClient("http://192.168.110.14:8000", False, "")
    session = FakeChunkSession()
    client.session = session
    seen = []

    result = client.upload(str(path), {"title": "测试", "project_name": "项目A"},
                           seen.append)

    assert result["uid"] == "u-1"
    chunks = [c for c in session.calls
              if c["url"].endswith("/api/meetings/chunk")]
    assert [c["data"]["index"] for c in chunks] == ["0", "1", "2"]
    assert {c["data"]["total"] for c in chunks} == {"3"}
    assert len({c["data"]["upload_id"] for c in chunks}) == 1
    complete = session.calls[-1]
    assert complete["url"].endswith("/api/meetings/complete")
    assert complete["data"]["total"] == 3
    assert complete["data"]["filename"] == "长会议.wav"
    assert seen[-1] == 100


def test_upload_single_request_for_small_file(monkeypatch, tmp_path):
    monkeypatch.setattr(api.ApiClient, "CHUNK_THRESHOLD", 10 * 1024 * 1024)
    path = tmp_path / "small.wav"
    path.write_bytes(b"x" * 1000)
    client = api.ApiClient("http://192.168.110.14:8000", False, "")
    session = FakeChunkSession()
    client.session = session

    client.upload(str(path), {"title": "小", "project_name": "项目A"})

    assert len(session.calls) == 1
    assert session.calls[0]["url"].endswith("/api/meetings")
