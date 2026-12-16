import hashlib
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
DESKTOP = ROOT / "desktop"
if str(DESKTOP) not in sys.path:
    sys.path.insert(0, str(DESKTOP))

import updater  # noqa: E402


class FakeResponse:
    def __init__(self, payload=None, chunks=None, status=200):
        self.payload = payload or {}
        self.chunks = chunks or []
        self.status_code = status
        self.headers = {"content-length": str(sum(len(c) for c in self.chunks))}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def json(self):
        return self.payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def iter_content(self, size):
        for chunk in self.chunks:
            yield chunk


def test_version_compare():
    assert updater.version_tuple("1.2.0") == (1, 2, 0)
    assert updater.version_tuple("bad") == (0, 0, 0)
    assert updater.is_newer("1.2.1", "1.2.0")
    assert not updater.is_newer("1.2.0", "1.2.0")
    assert not updater.is_newer("1.1.9", "1.2.0")


def _next_version(text):
    parts = [int(part) for part in text.split(".")[:3]]
    parts[-1] += 1
    return ".".join(str(part) for part in parts)


def test_check_for_update(monkeypatch):
    captured = {}
    newer = _next_version(updater.current_version())

    def fake_get(url, **kwargs):
        captured["url"] = url
        return FakeResponse(payload={
            "available": True, "version_name": newer, "notes": "修复问题",
            "size": 12, "sha256": "abc", "url": "/downloads/new.exe"})

    monkeypatch.setattr(updater.requests, "get", fake_get)
    info = updater.check_for_update("http://example.com/", False)
    assert info is not None
    assert info.version == newer
    assert info.url == "/downloads/new.exe"
    assert captured["url"] == "http://example.com/api/app/windows/latest"


def test_check_for_update_ignores_same_version(monkeypatch):
    monkeypatch.setattr(
        updater.requests, "get",
        lambda url, **kwargs: FakeResponse(payload={
            "available": True, "version_name": updater.current_version()}))
    assert updater.check_for_update("http://example.com") is None


def test_download_update_verifies_sha256(monkeypatch, tmp_path):
    payload = b"fake-exe-bytes"
    info = updater.UpdateInfo(
        version="1.2.1", notes="", size=len(payload),
        sha256=hashlib.sha256(payload).hexdigest(),
        url="/downloads/MeetingMemoryRecorder-v1.2.1.exe")
    monkeypatch.setattr(updater.tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(
        updater.requests, "get",
        lambda url, **kwargs: FakeResponse(chunks=[payload[:4], payload[4:]]))
    seen = []
    path = updater.download_update("http://example.com", info, seen.append)
    assert path.read_bytes() == payload
    assert seen[-1] == 100
    assert not path.with_name(path.name + ".part").exists()


def test_download_update_rejects_bad_sha(monkeypatch, tmp_path):
    payload = b"damaged"
    info = updater.UpdateInfo(
        version="1.2.1", notes="", size=len(payload),
        sha256="0" * 64, url="/downloads/x.exe")
    monkeypatch.setattr(updater.tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(
        updater.requests, "get",
        lambda url, **kwargs: FakeResponse(chunks=[payload]))
    with pytest.raises(ValueError):
        updater.download_update("http://example.com", info)
    assert not (tmp_path / "MeetingMemoryRecorder-v1.2.1.exe.part").exists()
