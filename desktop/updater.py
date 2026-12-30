"""Windows 录音端自动更新：检查版本、下载校验并重启替换当前 exe。"""

import hashlib
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import requests
import urllib3

from api import friendly_network_error, normalize_base

APP_VERSION = "1.2.9"
VERSION = re.compile(r"^(\d+)\.(\d+)\.(\d+)")
CREATE_NO_WINDOW = 0x08000000


@dataclass
class UpdateInfo:
    version: str
    notes: str
    size: int
    sha256: str
    url: str


def version_tuple(text: str) -> tuple[int, int, int]:
    match = VERSION.match((text or "").strip())
    if not match:
        return (0, 0, 0)
    return tuple(int(part) for part in match.groups())


def is_newer(remote: str, current: str = APP_VERSION) -> bool:
    return version_tuple(remote) > version_tuple(current)


def current_version() -> str:
    return APP_VERSION


def supported() -> bool:
    return bool(getattr(sys, "frozen", False)) and os.name == "nt"


def check_for_update(base_url: str,
                     trust_self_signed: bool = False) -> UpdateInfo | None:
    base = normalize_base(base_url)
    if not base:
        raise ValueError("服务器地址不能为空")
    if trust_self_signed:
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    try:
        response = requests.get(base + "/api/app/windows/latest",
                                timeout=(8, 15),
                                verify=not trust_self_signed)
    except requests.RequestException as exc:
        raise RuntimeError(friendly_network_error(exc)) from exc
    if response.status_code == 404:
        return None
    if response.status_code >= 400:
        raise RuntimeError(f"服务器返回 {response.status_code}")
    try:
        data = response.json()
    except ValueError as exc:
        raise RuntimeError("服务器返回了无法识别的内容") from exc
    if not data.get("available"):
        return None
    version = str(data.get("version_name") or "")
    if not VERSION.match(version) or not is_newer(version):
        return None
    return UpdateInfo(
        version=version,
        notes=str(data.get("notes") or ""),
        size=int(data.get("size") or 0),
        sha256=str(data.get("sha256") or ""),
        url=str(data.get("url") or ""),
    )


def download_update(base_url: str, info: UpdateInfo,
                    progress: Callable[[int], None] | None = None,
                    trust_self_signed: bool = False) -> Path:
    target = (Path(tempfile.gettempdir())
              / f"MeetingMemoryRecorder-v{info.version}.exe")
    return download_to(base_url, info, target, progress, trust_self_signed)


def download_to(base_url: str, info: UpdateInfo, target: Path,
                progress: Callable[[int], None] | None = None,
                trust_self_signed: bool = False) -> Path:
    """下载更新包到指定位置（另存为），并校验 SHA-256。"""
    base = normalize_base(base_url)
    if not base or not info.url.startswith("/downloads/"):
        raise ValueError("更新地址不正确")
    target = Path(target)
    if target.suffix.lower() != ".exe":
        raise ValueError("保存文件名需以 .exe 结尾")
    if not target.parent.is_dir():
        raise ValueError("保存目录不存在")
    if trust_self_signed:
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    part = target.with_name(target.name + ".part")
    digest = hashlib.sha256()
    try:
        with requests.get(base + info.url, stream=True, timeout=(10, 600),
                          verify=not trust_self_signed) as response:
            response.raise_for_status()
            total = int(response.headers.get("content-length")
                        or info.size or 0)
            done = 0
            with part.open("wb") as handle:
                for chunk in response.iter_content(1024 * 256):
                    if not chunk:
                        continue
                    handle.write(chunk)
                    digest.update(chunk)
                    done += len(chunk)
                    if progress and total:
                        progress(min(int(done * 100 / total), 99))
        if info.sha256 and digest.hexdigest().lower() != info.sha256.lower():
            raise ValueError("更新包校验失败，请稍后重试")
        if progress:
            progress(100)
        os.replace(str(part), str(target))
    except requests.RequestException as exc:
        raise RuntimeError(friendly_network_error(exc)) from exc
    finally:
        part.unlink(missing_ok=True)
    return target


def apply_update(new_exe: Path) -> None:
    """用新版本 exe 自身完成替换：等待旧进程退出后覆盖并重启。

    不再依赖 PowerShell 脚本，避免执行策略、编码（中文路径）导致的静默失败。
    """
    if not supported():
        raise RuntimeError("只有打包后的 exe 支持自动更新")
    current = Path(sys.executable).resolve()
    new_exe = Path(new_exe).resolve()
    probe = current.parent / ".mm-update-probe"
    try:
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
    except OSError as exc:
        raise RuntimeError("当前程序目录不可写，请手动下载新版本") from exc
    try:
        subprocess.Popen(
            [str(new_exe), "--apply-update", str(new_exe), str(current),
             str(os.getpid())],
            cwd=str(current.parent),
            close_fds=True,
        )
        log_line(f"已启动更新程序，等待主程序退出：{new_exe.name}")
        logging.info("update scheduled: %s -> %s", new_exe, current)
        return
    except Exception:
        logging.exception("spawn updater failed, fallback to powershell")
    _apply_update_powershell(current, new_exe)


def run_update_apply() -> int:
    """新版本 exe 以 --apply-update 启动时的入口：等待旧进程退出、覆盖并重启。"""
    try:
        index = sys.argv.index("--apply-update")
        new_exe = Path(sys.argv[index + 1]).resolve()
        old_exe = Path(sys.argv[index + 2]).resolve()
        pid = int(sys.argv[index + 3])
    except (ValueError, IndexError):
        return 2
    log_line(f"开始应用更新：{new_exe.name} -> {old_exe}")
    _wait_for_exit(pid)
    if _replace_file(new_exe, old_exe):
        log_line(f"更新成功，已替换 {old_exe}")
        result = 0
    else:
        log_line(f"更新失败：无法覆盖 {old_exe}，可能被占用或没有写权限")
        result = 1
    try:
        subprocess.Popen([str(old_exe)], cwd=str(old_exe.parent),
                         close_fds=True)
    except Exception as exc:
        log_line(f"重启失败：{exc}")
    return result


def _wait_for_exit(pid: int, timeout_sec: int = 180) -> None:
    if os.name != "nt":
        return
    try:
        import ctypes
        synchronize = 0x00100000
        handle = ctypes.windll.kernel32.OpenProcess(
            synchronize, False, pid)
        if not handle:
            return
        try:
            ctypes.windll.kernel32.WaitForSingleObject(
                handle, timeout_sec * 1000)
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    except Exception:
        logging.exception("wait for exit failed")


def _replace_file(new_exe: Path, old_exe: Path,
                  timeout_sec: int = 90) -> bool:
    deadline = time.time() + timeout_sec
    while True:
        try:
            shutil.copyfile(new_exe, old_exe)
            return True
        except OSError:
            if time.time() >= deadline:
                return False
            time.sleep(0.5)


def log_path() -> Path:
    try:
        from config import logs_dir
        return logs_dir() / "update.log"
    except Exception:
        return Path(tempfile.gettempdir()) / "meeting-memory-update.log"


def log_line(text: str) -> None:
    try:
        path = log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(time.strftime("%Y-%m-%d %H:%M:%S ") + text + "\n")
    except OSError:
        pass


def _apply_update_powershell(current: Path, new_exe: Path) -> None:
    """备选方案：新 exe 无法启动时，退回 PowerShell 脚本替换。"""
    log = Path(tempfile.gettempdir()) / "meeting-memory-update.log"
    script = (Path(tempfile.gettempdir())
              / f"meeting-memory-update-{os.getpid()}.ps1")
    # 必须带 UTF-8 BOM：Windows PowerShell 5 会把无 BOM 的脚本按 GBK 解析，
    # 安装目录含中文时路径会乱码，替换静默失败、重启回旧版本。
    script.write_text(_script(current, new_exe, log, os.getpid()),
                      encoding="utf-8-sig")
    subprocess.Popen(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
         "-WindowStyle", "Hidden", "-File", str(script)],
        creationflags=CREATE_NO_WINDOW,
        close_fds=True,
    )
    logging.info("update scheduled via powershell: %s -> %s", new_exe, current)


def _ps(value: Path | str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def _script(current: Path, new_exe: Path, log: Path, pid: int) -> str:
    return f"""$ErrorActionPreference = 'SilentlyContinue'
$pidToWait = {pid}
$new = {_ps(new_exe)}
$old = {_ps(current)}
$log = {_ps(log)}
function Write-Log([string]$text) {{
    "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') $text" |
        Out-File -FilePath $log -Append -Encoding utf8
}}
for ($i = 0; $i -lt 240; $i++) {{
    if (-not (Get-Process -Id $pidToWait -ErrorAction SilentlyContinue)) {{ break }}
    Start-Sleep -Milliseconds 500
}}
$copied = $false
for ($i = 0; $i -lt 120; $i++) {{
    try {{
        Copy-Item -LiteralPath $new -Destination $old -Force -ErrorAction Stop
        $copied = $true
        break
    }} catch {{
        Start-Sleep -Milliseconds 500
    }}
}}
if ($copied) {{
    Remove-Item -LiteralPath $new -Force
    Write-Log "update ok: $old"
}} else {{
    Write-Log "update failed: cannot replace $old"
}}
Start-Process -FilePath $old -WorkingDirectory (Split-Path -Parent $old)
Remove-Item -LiteralPath $MyInvocation.MyCommand.Path -Force
"""
