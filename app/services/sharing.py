"""纪要导出与只读分享：模块选择、签名链接与导出顺序。"""

import base64
import binascii
import hashlib
import hmac
import json
import re
import time
from datetime import datetime

from app.services.settings import SECTION_KEYS

STANDARD_MODULES = tuple(SECTION_KEYS)
EXTRA_MODULES = ("relations", "transcript")
CUSTOM_PREFIX = "custom:"
CUSTOM_KEY = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
SHARE_TTL_SECONDS = 7 * 86400

MODULE_LABELS = {
    "summary": "摘要",
    "topics": "议题",
    "decisions": "决定事项",
    "actions": "待办事项",
    "open_issues": "待定事项",
    "people": "参会人员",
    "relations": "与以往会议的关联",
    "transcript": "逐字稿",
}


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _clean_key(raw) -> str:
    key = str(raw or "").strip()
    if key in STANDARD_MODULES or key in EXTRA_MODULES:
        return key
    if key.startswith(CUSTOM_PREFIX):
        name = key[len(CUSTOM_PREFIX):]
        if CUSTOM_KEY.fullmatch(name):
            return key
    return ""


def normalize_modules(raw, available=None, default=True) -> list[str]:
    """把逗号串或数组整理成合法、去重的模块列表。"""
    if isinstance(raw, str):
        values = raw.split(",")
    elif isinstance(raw, (list, tuple, set)):
        values = list(raw)
    else:
        values = []
    selected: list[str] = []
    for value in values:
        key = _clean_key(value)
        if key and key not in selected:
            selected.append(key)
    if available is not None:
        allowed = set(available)
        selected = [key for key in selected if key in allowed]
        if not selected and default:
            selected = [key for key in available if key]
    return selected


def _has_content(ctx: dict, key: str) -> bool:
    minutes = ctx.get("minutes") or {}
    if key == "summary":
        return bool(str(minutes.get("summary") or "").strip())
    if key == "actions":
        return bool(ctx.get("actions"))
    return bool(minutes.get(key))


def available_modules(ctx: dict) -> list[dict]:
    """按模板统一顺序返回当前会议可导出的模块。"""
    tmpl = ctx.get("tmpl") or {}
    custom = ctx.get("custom_minutes") or {}
    custom_meta = {
        str(section.get("key") or ""): section
        for section in tmpl.get("custom_sections") or []
    }
    items: list[dict] = []
    for token in tmpl.get("sections") or []:
        if token in STANDARD_MODULES and _has_content(ctx, token):
            items.append({"key": token, "label": MODULE_LABELS[token]})
            continue
        if not token.startswith(CUSTOM_PREFIX):
            continue
        key = token[len(CUSTOM_PREFIX):]
        block = custom.get(key) or {}
        meta = custom_meta.get(key)
        if meta and block.get("items"):
            items.append({
                "key": token,
                "label": str(meta.get("title") or key),
            })
    if ctx.get("relations") or ctx.get("analysis"):
        items.append({"key": "relations",
                      "label": MODULE_LABELS["relations"]})
    if ctx.get("transcript"):
        items.append({"key": "transcript",
                      "label": MODULE_LABELS["transcript"]})
    return items


def build_export_sections(ctx: dict, selected: list[str]) -> list[str]:
    """按模板统一顺序生成实际渲染的模块序列，跳过空模块。"""
    chosen = set(selected)
    tmpl = ctx.get("tmpl") or {}
    custom = ctx.get("custom_minutes") or {}
    custom_meta = {
        str(section.get("key") or ""): section
        for section in tmpl.get("custom_sections") or []
    }
    order: list[str] = []
    for token in tmpl.get("sections") or []:
        if token in chosen and token in STANDARD_MODULES \
                and _has_content(ctx, token):
            order.append(token)
            continue
        if token not in chosen or not token.startswith(CUSTOM_PREFIX):
            continue
        key = token[len(CUSTOM_PREFIX):]
        block = custom.get(key) or {}
        if key in custom_meta and block.get("items"):
            order.append(token)
    if "relations" in chosen and (ctx.get("relations") or ctx.get("analysis")):
        order.append("relations")
    if "transcript" in chosen and ctx.get("transcript"):
        order.append("transcript")
    return order


def create_token(secret: str, meeting_uid: str, user_id: int,
                 modules: list[str], ttl: int = SHARE_TTL_SECONDS
                 ) -> tuple[str, str]:
    expires = int(time.time()) + max(int(ttl), 60)
    payload = {
        "m": str(meeting_uid),
        "u": int(user_id),
        "s": list(modules),
        "e": expires,
    }
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")
                     ).encode("utf-8")
    body = _b64(raw)
    signature = hmac.new(secret.encode("utf-8"), body.encode("ascii"),
                         hashlib.sha256).hexdigest()
    return f"{body}.{signature}", format_expires(expires)


def read_token(secret: str, token: str, now: int | None = None) -> dict | None:
    try:
        body, signature = token.rsplit(".", 1)
        expected = hmac.new(secret.encode("utf-8"), body.encode("ascii"),
                            hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature, expected):
            return None
        payload = json.loads(_unb64(body).decode("utf-8"))
        expires = int(payload.get("e") or 0)
        if expires <= (int(time.time()) if now is None else int(now)):
            return None
        meeting_uid = str(payload.get("m") or "")
        user_id = int(payload.get("u") or 0)
        modules = normalize_modules(payload.get("s"), default=False)
        if not meeting_uid or not user_id or not modules:
            return None
        return {
            "meeting_uid": meeting_uid,
            "user_id": user_id,
            "modules": modules,
            "expires": expires,
        }
    except (ValueError, TypeError, KeyError, json.JSONDecodeError,
            binascii.Error, UnicodeDecodeError):
        return None


def format_expires(timestamp: int) -> str:
    return datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d %H:%M")


def export_filename(title: str) -> str:
    clean = re.sub(r'[\\/:*?"<>|\r\n]+', "-", str(title or "")).strip(" .")
    clean = (clean or "会议纪要")[:60]
    return f"{clean}-会议纪要.html"
