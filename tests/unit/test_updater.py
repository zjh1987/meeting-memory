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


def test_download_to_chosen_path(monkeypatch, tmp_path):
    """另存为：下载到用户选择的路径并校验。"""
    payload = b"new-exe"
    info = updater.UpdateInfo(
        version="1.2.8", notes="", size=len(payload),
        sha256=hashlib.sha256(payload).hexdigest(),
        url="/downloads/MeetingMemoryRecorder-v1.2.8.exe")
    monkeypatch.setattr(
        updater.requests, "get",
        lambda url, **kwargs: FakeResponse(chunks=[payload]))
    target = tmp_path / "我的下载" / "MeetingMemoryRecorder-v1.2.8.exe"
    target.parent.mkdir()

    saved = updater.download_to("http://example.com", info, target)

    assert saved == target
    assert target.read_bytes() == payload
    assert not target.with_name(target.name + ".part").exists()


def test_download_to_rejects_bad_name(tmp_path):
    info = updater.UpdateInfo(
        version="1.2.8", notes="", size=1, sha256="",
        url="/downloads/MeetingMemoryRecorder-v1.2.8.exe")
    with pytest.raises(ValueError):
        updater.download_to("http://example.com", info, tmp_path / "x.zip")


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


def test_apply_update_spawns_new_exe(monkeypatch, tmp_path):
    """优先用新版本 exe 自己完成替换，不再依赖 PowerShell。"""
    install_dir = tmp_path / "会议记忆录音端"
    install_dir.mkdir()
    current = install_dir / "MeetingMemoryRecorder.exe"
    current.write_bytes(b"old")
    new_exe = tmp_path / "MeetingMemoryRecorder-v9.9.9.exe"
    new_exe.write_bytes(b"new")
    calls = []

    monkeypatch.setattr(updater, "supported", lambda: True)
    monkeypatch.setattr(updater.sys, "executable", str(current))
    monkeypatch.setattr(updater, "log_line", lambda text: None)
    monkeypatch.setattr(updater.subprocess, "Popen",
                        lambda args, **kwargs: calls.append(args))

    updater.apply_update(new_exe)

    assert calls, "应该启动新版本 exe 作为更新程序"
    args = calls[0]
    assert args[0] == str(new_exe)
    assert args[1] == "--apply-update"
    assert args[2] == str(new_exe)
    assert args[3] == str(current)
    assert args[4].isdigit()


def test_powershell_fallback_script_has_bom(monkeypatch, tmp_path):
    """兜底脚本必须带 BOM，否则中文路径下 PowerShell 会按 GBK 解析导致替换失败。"""
    current = tmp_path / "会议记忆录音端" / "MeetingMemoryRecorder.exe"
    current.parent.mkdir()
    current.write_bytes(b"old")
    new_exe = tmp_path / "MeetingMemoryRecorder-v9.9.9.exe"
    new_exe.write_bytes(b"new")
    calls = []

    monkeypatch.setattr(updater.tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(updater.subprocess, "Popen",
                        lambda args, **kwargs: calls.append(args))

    updater._apply_update_powershell(current, new_exe)

    scripts = list(tmp_path.glob("meeting-memory-update-*.ps1"))
    assert len(scripts) == 1
    raw = scripts[0].read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")
    text = scripts[0].read_text(encoding="utf-8-sig")
    assert str(current) in text
    assert str(new_exe) in text
    assert calls and calls[0][0] == "powershell.exe"


def test_run_update_apply_replaces_and_restarts(monkeypatch, tmp_path):
    old_exe = tmp_path / "会议记忆录音端" / "MeetingMemoryRecorder.exe"
    old_exe.parent.mkdir()
    old_exe.write_bytes(b"old")
    new_exe = tmp_path / "MeetingMemoryRecorder-v9.9.9.exe"
    new_exe.write_bytes(b"new-build")
    started = []

    monkeypatch.setattr(updater, "log_line", lambda text: None)
    monkeypatch.setattr(updater, "_wait_for_exit", lambda pid: None)
    monkeypatch.setattr(updater.sys, "argv", [
        "MeetingMemoryRecorder.exe", "--apply-update",
        str(new_exe), str(old_exe), "1234"])
    monkeypatch.setattr(updater.subprocess, "Popen",
                        lambda args, **kwargs: started.append(args))

    code = updater.run_update_apply()

    assert code == 0
    assert old_exe.read_bytes() == b"new-build"
    assert started and started[-1][0] == str(old_exe)
