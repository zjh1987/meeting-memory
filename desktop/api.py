"""会议记忆服务端 API 客户端。"""

import os
import re
import uuid
from typing import Callable
from urllib.parse import urljoin, urlsplit

import requests
import urllib3


class ApiError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.message = message
        self.status = status


def normalize_base(raw: str) -> str:
    value = (raw or "").strip()
    if not value:
        return ""
    if not value.lower().startswith(("http://", "https://")):
        # 公网域名默认 HTTPS（反代常要求），内网 IP / 单机名 / 显式端口默认 HTTP。
        host = value.split("/", 1)[0]
        public = ("." in host and ":" not in host
                  and not re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", host))
        value = ("https://" if public else "http://") + value
    return value.rstrip("/")


def friendly_network_error(error: Exception) -> str:
    text = str(error)
    lower = text.lower()
    if "timed out" in lower or "timeout" in lower:
        return "连接服务器超时，请检查地址、端口和网络。"
    if "connection refused" in lower:
        return "服务器拒绝连接，请确认服务已启动且端口正确。"
    if "name or service not known" in lower or "getaddrinfo" in lower:
        return "找不到服务器地址，请检查服务器 IP 或域名。"
    if "ssl" in lower or "certificate" in lower:
        return "HTTPS 证书校验失败。若服务器使用自签证书，请勾选“信任自签证书”。"
    if "network is unreachable" in lower:
        return "当前网络不可达，请确认电脑与服务器在同一网络。"
    return text or "网络请求失败"


class ApiClient:
    def __init__(self, base_url: str, trust_self_signed: bool = False,
                 fallback_url: str = ""):
        self.base = normalize_base(base_url)
        if not self.base:
            raise ApiError("服务器地址不能为空")
        self.fallback = normalize_base(fallback_url)
        if self.fallback == self.base:
            self.fallback = ""
        self.active = self.base
        self.host = urlsplit(self.base).hostname or ""
        self.fallback_host = urlsplit(self.fallback).hostname or ""
        self.session = requests.Session()
        self.session.verify = not trust_self_signed
        if trust_self_signed:
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    def close(self) -> None:
        try:
            self.session.close()
        except Exception:
            pass

    @property
    def active_base(self) -> str:
        return self.active

    @property
    def active_host(self) -> str:
        return urlsplit(self.active).hostname or ""

    def prefer_host(self, host: str) -> None:
        """按上次成功登录的线路恢复当前地址。"""
        host = (host or "").strip().lower()
        if host and urlsplit(self.fallback).hostname == host:
            self.active = self.fallback

    def _alternate(self) -> str:
        if self.active == self.base:
            return self.fallback
        return self.base

    def _address_label(self, base: str) -> str:
        if self.fallback and base == self.fallback and base != self.base:
            return f"外网地址 {base}"
        if self.fallback and base == self.base:
            return f"内网地址 {base}"
        return f"服务器地址 {base}"

    def _post_login(self, base: str, username: str, password: str):
        """POST /login 并跟随跳转。

        只有跳回登录端点（反向代理 HTTP→HTTPS）时才保留表单重新提交；
        登录成功后的跳转（如 Location: /）按浏览器语义用 GET，
        否则会把账号密码 POST 到首页，得到 405 Method Not Allowed。
        """
        target = base
        form = {"username": username, "password": password}
        response = self.session.post(
            target + "/login", data=form, timeout=(6, 20),
            allow_redirects=False,
        )
        repost_allowed = True
        for _ in range(3):
            if response.status_code not in (301, 302, 303, 307, 308):
                break
            location = response.headers.get("Location", "")
            if not location:
                break
            next_url = urljoin(target + "/", location)
            try:
                parts = urlsplit(next_url)
            except ValueError:
                break
            if not parts.scheme or not parts.netloc:
                break
            target = f"{parts.scheme}://{parts.netloc}"
            if repost_allowed and (parts.path or "/").rstrip("/").endswith("/login"):
                repost_allowed = False
                response = self.session.post(
                    next_url, data=form, timeout=(6, 20),
                    allow_redirects=False,
                )
                continue
            response = self.session.get(next_url, timeout=(6, 20))
            break
        return response, target

    def _remember_cookie(self) -> None:
        value = self.cookie()
        if not value:
            return
        for host in {self.host, self.fallback_host}:
            if host:
                self.session.cookies.set("mm_session", value,
                                         domain=host, path="/")

    def login(self, username: str, password: str) -> None:
        candidates = [self.base]
        if self.fallback and self.fallback != self.base:
            candidates.append(self.fallback)
        failures: list[str] = []
        auth_failed = False
        rate_limited = False
        for base in candidates:
            label = self._address_label(base)
            try:
                response, effective = self._post_login(base, username, password)
            except requests.RequestException as exc:
                failures.append(f"{label}：{friendly_network_error(exc)}")
                continue
            if response.status_code == 401:
                # 内网地址也可能被别的设备占用而返回 401，继续尝试另一条线路。
                auth_failed = True
                failures.append(f"{label}：账号或密码不正确")
                continue
            if response.status_code == 429:
                rate_limited = True
                failures.append(f"{label}：登录尝试过于频繁")
                continue
            if response.status_code in (404, 405):
                failures.append(
                    f"{label}：该地址不是会议记忆服务（HTTP "
                    f"{response.status_code}），请检查是否填成了其他应用")
                continue
            if response.status_code >= 400:
                failures.append(
                    f"{label}：{self._error_message(response)}")
                continue
            if not self.session.cookies.get("mm_session"):
                failures.append(f"{label}：服务器没有返回登录会话")
                continue
            try:
                probe = self.session.get(effective + "/api/projects",
                                         timeout=(6, 20))
            except requests.RequestException as exc:
                self.session.cookies.clear()
                failures.append(f"{label}：{friendly_network_error(exc)}")
                continue
            if probe.status_code == 401:
                self.session.cookies.clear()
                failures.append(f"{label}：登录后校验失败")
                continue
            if probe.status_code >= 400:
                self.session.cookies.clear()
                failures.append(f"{label}：服务器返回 {probe.status_code}")
                continue
            self.active = effective
            self._remember_cookie()
            return
        if auth_failed:
            raise ApiError("账号或密码不正确", 401)
        if rate_limited:
            raise ApiError("登录尝试过于频繁，请稍后再试", 429)
        raise ApiError("；".join(failures) or "无法连接服务器")

    def me(self) -> dict:
        return self._get("/api/me")

    def projects(self) -> list[dict]:
        return self._get("/api/projects").get("items", [])

    def templates(self) -> list[dict]:
        return self._get("/api/templates").get("items", [])

    def status(self, uid: str) -> dict:
        return self._get(f"/api/meetings/{uid}/status")

    def passage(self) -> dict:
        return self._get("/api/speakers/passage")

    CHUNK_SIZE = 4 * 1024 * 1024
    CHUNK_THRESHOLD = 32 * 1024 * 1024

    def upload(self, path: str, fields: dict,
               progress: Callable[[int], None] | None = None) -> dict:
        total = os.path.getsize(path)
        if total > self.CHUNK_THRESHOLD:
            return self._upload_chunked(path, fields, progress, total)

        def attempt() -> requests.Response:
            reader = _ProgressReader(path, total, progress)
            try:
                return self.session.post(
                    self.active + "/api/meetings",
                    data={key: str(value) for key, value in fields.items()},
                    files={"file": (os.path.basename(path), reader,
                                    "audio/wav")},
                    timeout=(10, 7200),
                )
            finally:
                reader.close()

        response = self._send(attempt)
        return self._upload_result(response)

    def _upload_chunked(self, path: str, fields: dict,
                        progress: Callable[[int], None] | None,
                        total: int) -> dict:
        """大文件分片上传：网关（如 Cloudflare）限制单次请求体 100 MB。"""
        upload_id = str(uuid.uuid4())
        count = (total + self.CHUNK_SIZE - 1) // self.CHUNK_SIZE
        filename = os.path.basename(path)
        sent = 0
        with open(path, "rb") as handle:
            for index in range(count):
                data = handle.read(self.CHUNK_SIZE)
                if not data:
                    break
                form = {"upload_id": upload_id, "index": index,
                        "total": count, "filename": filename}

                def attempt(payload=data, meta=form) -> requests.Response:
                    return self.session.post(
                        self.active + "/api/meetings/chunk",
                        data={k: str(v) for k, v in meta.items()},
                        files={"file": (filename, payload,
                                        "application/octet-stream")},
                        timeout=(10, 300),
                    )

                last_error = None
                for _ in range(3):
                    try:
                        response = self._send(attempt)
                    except ApiError as exc:
                        last_error = exc
                        continue
                    if response.status_code == 401:
                        raise ApiError("登录已过期，请重新登录", 401)
                    if response.status_code < 400:
                        break
                    last_error = ApiError(self._error_message(response),
                                          response.status_code)
                else:
                    raise last_error or ApiError("分片上传失败")
                sent += len(data)
                if progress:
                    progress(min(int(sent * 100 / max(total, 1)), 99))

        def complete() -> requests.Response:
            body = {key: str(value) for key, value in fields.items()}
            body.update({"upload_id": upload_id, "total": count,
                         "filename": filename})
            return self.session.post(self.active + "/api/meetings/complete",
                                     data=body, timeout=(10, 600))

        response = self._send(complete)
        if progress:
            progress(100)
        return self._upload_result(response)

    def _send(self, attempt) -> requests.Response:
        try:
            return attempt()
        except requests.RequestException as exc:
            alternate = self._alternate()
            if not alternate:
                raise ApiError(friendly_network_error(exc)) from exc
            self.active = alternate
            try:
                return attempt()
            except requests.RequestException as retry_exc:
                raise ApiError(
                    friendly_network_error(retry_exc)) from retry_exc

    def _upload_result(self, response: requests.Response) -> dict:
        if response.status_code == 401:
            raise ApiError("登录已过期，请重新登录", 401)
        if response.status_code >= 400:
            raise ApiError(self._error_message(response), response.status_code)
        try:
            data = response.json()
        except ValueError as exc:
            raise ApiError("服务器返回了无法识别的内容") from exc
        if not data.get("uid"):
            raise ApiError("上传失败：服务器没有返回会议编号")
        return data

    def upload_voiceprint(self, name: str, path: str) -> dict:
        def attempt() -> requests.Response:
            with open(path, "rb") as handle:
                return self.session.post(
                    self.active + "/api/speakers",
                    data={"name": name},
                    files={"samples": (os.path.basename(path), handle,
                                       "audio/wav")},
                    timeout=(10, 300),
                )

        try:
            response = attempt()
        except requests.RequestException as exc:
            alternate = self._alternate()
            if not alternate:
                raise ApiError(friendly_network_error(exc)) from exc
            self.active = alternate
            try:
                response = attempt()
            except requests.RequestException as retry_exc:
                raise ApiError(friendly_network_error(retry_exc)) from retry_exc
        if response.status_code == 401:
            raise ApiError("登录已过期，请重新登录", 401)
        if response.status_code >= 400:
            raise ApiError(self._error_message(response), response.status_code)
        try:
            return response.json()
        except ValueError as exc:
            raise ApiError("服务器返回了无法识别的内容") from exc

    _FAILOVER_STATUS = {401, 502, 503, 504}

    def _get(self, path: str) -> dict:
        bases = [self.active]
        alternate = self._alternate()
        if alternate:
            bases.append(alternate)
        last_error: ApiError | None = None
        for base in bases:
            try:
                response = self.session.get(base + path, timeout=(8, 30))
            except requests.RequestException as exc:
                last_error = ApiError(friendly_network_error(exc))
                continue
            if response.status_code == 401:
                last_error = ApiError("登录已过期，请重新登录", 401)
                continue
            if response.status_code >= 400:
                last_error = ApiError(self._error_message(response),
                                      response.status_code)
                if response.status_code in self._FAILOVER_STATUS:
                    continue
                raise last_error
            try:
                data = response.json()
            except ValueError:
                last_error = ApiError("服务器返回了无法识别的内容")
                continue
            self.active = base
            return data
        raise last_error or ApiError("无法连接服务器")

    def cookie(self) -> str:
        try:
            return self.session.cookies.get("mm_session") or ""
        except requests.cookies.CookieConflictError:
            for cookie in self.session.cookies:
                if cookie.name == "mm_session":
                    return cookie.value
            return ""

    def set_cookie(self, value: str, host: str) -> None:
        if not value:
            return
        for domain in {self.host, self.fallback_host, host}:
            if domain:
                self.session.cookies.set("mm_session", value,
                                         domain=domain, path="/")

    @staticmethod
    def _error_message(response: requests.Response) -> str:
        try:
            data = response.json()
            message = (data.get("error") or {}).get("message")
            if message:
                return str(message)
        except ValueError:
            pass
        return f"服务器返回 {response.status_code}"


class _ProgressReader:
    """给 requests 提供可读的文件包装，同时回报上传进度。"""

    def __init__(self, path: str, total: int,
                 callback: Callable[[int], None] | None):
        self._file = open(path, "rb")
        self._total = max(total, 1)
        self._sent = 0
        self._callback = callback
        self._last = -1

    def __len__(self) -> int:
        return self._total

    def read(self, size: int = -1) -> bytes:
        chunk = self._file.read(size)
        if chunk:
            self._sent += len(chunk)
            percent = min(int(self._sent * 100 / self._total), 100)
            if percent != self._last:
                self._last = percent
                if self._callback:
                    self._callback(percent)
        return chunk

    def close(self) -> None:
        try:
            self._file.close()
        except Exception:
            pass
