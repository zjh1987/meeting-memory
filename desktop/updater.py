"""Windows 录音端自动更新：检查版本、下载校验并重启替换当前 exe。"""

import hashlib
import logging
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import requests
import urllib3

from api import friendly_network_error, normalize_base

APP_VERSION = "1.2.6"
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
    base = normalize_base(base_url)
    if not base or not info.url.startswith("/downloads/"):
        raise ValueError("更新地址不正确")
    if trust_self_signed:
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    target = (Path(tempfile.gettempdir())
              / f"MeetingMemoryRecorder-v{info.version}.exe")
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
    """启动后台脚本：等待本进程退出、替换 exe 并重新启动。"""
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
    logging.info("update scheduled: %s -> %s", new_exe, current)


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
