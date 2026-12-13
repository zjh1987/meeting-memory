"""纪要完成通知：邮件 SMTP 与企业微信应用消息。

通知通过 notification_outbox 异步发送，不阻塞会议处理流水线。
"""

import html
import json
import os
import re
import smtplib
import threading
import time
import traceback
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from email.header import Header
from email.mime.text import MIMEText

from app.core.logging import log_event
from app.storage import db

CHANNELS = ("email", "wecom")
MAX_ATTEMPTS = 3
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
WECOM_RE = re.compile(r"^[A-Za-z0-9_.@-]{1,64}$")
TOKEN_LOCK = threading.Lock()
TOKEN_CACHE: dict[tuple[str, str], tuple[str, float]] = {}


class NotificationError(Exception):
    pass


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _raw(conn) -> dict[str, str]:
    try:
        rows = conn.execute("SELECT key, value FROM app_setting").fetchall()
    except Exception:
        return {}
    return {row["key"]: row["value"] for row in rows}


def _put(conn, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO app_setting (key, value, updated_at) VALUES (?,?,?)"
        " ON CONFLICT(key) DO UPDATE SET value=excluded.value,"
        " updated_at=excluded.updated_at",
        (key, value, _now()),
    )


def _env(name: str, default: str = "") -> str:
    return os.getenv(name, default)


def _bool(value) -> bool:
    return str(value).lower() in {"1", "true", "yes", "on"}


def _channels(raw) -> list[str]:
    if isinstance(raw, (list, tuple, set)):
        values = list(raw)
    else:
        values = str(raw or "").split(",")
    result = []
    for value in values:
        channel = str(value).strip().lower()
        if channel in CHANNELS and channel not in result:
            result.append(channel)
    return result


def get_settings(conn, mask: bool = True) -> dict:
    raw = _raw(conn)
    email_password = raw.get("notify.email.password",
                             _env("SMTP_PASSWORD"))
    wecom_secret = raw.get("notify.wecom.secret", _env("WECOM_SECRET"))
    try:
        port = int(raw.get("notify.email.port", _env("SMTP_PORT", "587")))
    except ValueError:
        port = 587
    data = {
        "public_base_url": raw.get(
            "notify.public_base_url", _env("PUBLIC_BASE_URL")
        ).rstrip("/"),
        "email": {
            "enabled": _bool(raw.get("notify.email.enabled",
                                     _env("SMTP_ENABLED", "0"))),
            "host": raw.get("notify.email.host", _env("SMTP_HOST")),
            "port": port,
            "user": raw.get("notify.email.user", _env("SMTP_USER")),
            "from_addr": raw.get("notify.email.from", _env("SMTP_FROM")),
            "tls": _bool(raw.get("notify.email.tls",
                                 _env("SMTP_TLS", "1"))),
            "password": email_password,
            "has_password": bool(email_password),
        },
        "wecom": {
            "enabled": _bool(raw.get("notify.wecom.enabled",
                                     _env("WECOM_ENABLED", "0"))),
            "corp_id": raw.get("notify.wecom.corp_id", _env("WECOM_CORP_ID")),
            "agent_id": raw.get("notify.wecom.agent_id", _env("WECOM_AGENT_ID")),
            "secret": wecom_secret,
            "has_secret": bool(wecom_secret),
            "base_url": raw.get(
                "notify.wecom.base_url",
                _env("WECOM_BASE_URL", "https://qyapi.weixin.qq.com"),
            ).rstrip("/"),
        },
    }
    if mask:
        data["email"]["password"] = "******" if email_password else ""
        data["wecom"]["secret"] = "******" if wecom_secret else ""
    return data


def save_settings(conn, data: dict) -> dict:
    base_url = str(data.get("public_base_url") or "").strip().rstrip("/")
    if base_url and not base_url.startswith(("http://", "https://")):
        raise ValueError("系统访问地址必须以 http:// 或 https:// 开头")
    _put(conn, "notify.public_base_url", base_url)

    email = data.get("email") or {}
    host = str(email.get("host") or "").strip()
    port_raw = email.get("port", 587)
    try:
        port = int(port_raw)
    except (TypeError, ValueError) as exc:
        raise ValueError("SMTP 端口必须是数字") from exc
    if not 1 <= port <= 65535:
        raise ValueError("SMTP 端口不正确")
    from_addr = str(email.get("from_addr") or "").strip()
    user = str(email.get("user") or "").strip()
    enabled = _bool(email.get("enabled"))
    if enabled:
        if not host:
            raise ValueError("启用邮件通知时必须填写 SMTP 服务器")
        if not from_addr and not user:
            raise ValueError("启用邮件通知时必须填写发件地址")
        if from_addr and not EMAIL_RE.fullmatch(from_addr):
            raise ValueError("发件地址格式不正确")
    _put(conn, "notify.email.enabled", "1" if enabled else "0")
    _put(conn, "notify.email.host", host)
    _put(conn, "notify.email.port", str(port))
    _put(conn, "notify.email.user", user)
    _put(conn, "notify.email.from", from_addr)
    _put(conn, "notify.email.tls", "1" if _bool(email.get("tls")) else "0")
    if email.get("clear_password"):
        _put(conn, "notify.email.password", "")
    elif email.get("password") not in (None, "", "******"):
        _put(conn, "notify.email.password", str(email.get("password")))

    wecom = data.get("wecom") or {}
    corp_id = str(wecom.get("corp_id") or "").strip()
    agent_id = str(wecom.get("agent_id") or "").strip()
    wecom_enabled = _bool(wecom.get("enabled"))
    if wecom_enabled:
        if not corp_id or not agent_id:
            raise ValueError("启用企业微信时必须填写企业 ID 与应用 AgentId")
        if not _raw(conn).get("notify.wecom.secret") and not _env("WECOM_SECRET"):
            if wecom.get("secret") in (None, "", "******"):
                raise ValueError("启用企业微信时必须填写应用 Secret")
    _put(conn, "notify.wecom.enabled", "1" if wecom_enabled else "0")
    _put(conn, "notify.wecom.corp_id", corp_id)
    _put(conn, "notify.wecom.agent_id", agent_id)
    _put(conn, "notify.wecom.base_url",
         str(wecom.get("base_url") or "").strip().rstrip("/")
         or "https://qyapi.weixin.qq.com")
    if wecom.get("clear_secret"):
        _put(conn, "notify.wecom.secret", "")
    elif wecom.get("secret") not in (None, "", "******"):
        _put(conn, "notify.wecom.secret", str(wecom.get("secret")))
    return get_settings(conn, mask=True)


def list_contacts(conn) -> list[dict]:
    rows = conn.execute(
        "SELECT id, username, display_name, email, wecom_userid,"
        " notify_channels, notify_enabled FROM app_user ORDER BY id"
    ).fetchall()
    return [{
        "id": row["id"],
        "username": row["username"],
        "display_name": row["display_name"],
        "email": row["email"] or "",
        "wecom_userid": row["wecom_userid"] or "",
        "channels": _channels(row["notify_channels"]),
        "enabled": bool(row["notify_enabled"]),
    } for row in rows]


def save_contacts(conn, items) -> list[dict]:
    for item in items or []:
        try:
            user_id = int(item.get("id"))
        except (TypeError, ValueError):
            continue
        email = str(item.get("email") or "").strip()
        wecom_userid = str(item.get("wecom_userid") or "").strip()
        if email and not EMAIL_RE.fullmatch(email):
            raise ValueError(f"邮箱格式不正确：{email}")
        if wecom_userid and not WECOM_RE.fullmatch(wecom_userid):
            raise ValueError(f"企业微信 UserID 格式不正确：{wecom_userid}")
        channels = _channels(item.get("channels"))
        conn.execute(
            "UPDATE app_user SET email=?, wecom_userid=?, notify_channels=?,"
            " notify_enabled=?, updated_at=? WHERE id=?",
            (email, wecom_userid, ",".join(channels),
             1 if _bool(item.get("enabled", True)) else 0, _now(), user_id),
        )
    return list_contacts(conn)


def enqueue_meeting(cfg, conn, meeting: dict) -> int:
    """在纪要完成后为会议归属人写入待发送通知。"""
    owner_id = meeting.get("owner_id")
    if not owner_id or not meeting.get("minutes"):
        return 0
    user = conn.execute(
        "SELECT email, wecom_userid, notify_channels, notify_enabled"
        " FROM app_user WHERE id=?", (owner_id,)
    ).fetchone()
    if user is None or not user["notify_enabled"]:
        return 0
    channels = _channels(user["notify_channels"])
    if not channels:
        return 0
    now = _now()
    count = 0
    for channel in channels:
        if channel == "email" and not user["email"]:
            continue
        if channel == "wecom" and not user["wecom_userid"]:
            continue
        cur = conn.execute(
            "INSERT OR IGNORE INTO notification_outbox"
            " (user_id, meeting_id, channel, status, attempts, next_at,"
            " created_at) VALUES (?,?,?,?,0,?,?)",
            (owner_id, meeting["id"], channel, "pending", now, now),
        )
        count += max(cur.rowcount, 0)
    if count:
        log_event("info", "notification_enqueued",
                  uid=meeting["uid"], detail=f"{count} 条")
    return count


def _project_name(conn, project_id) -> str:
    if not project_id:
        return "未归类"
    row = conn.execute("SELECT name FROM project WHERE id=?",
                       (project_id,)).fetchone()
    return row["name"] if row else "未归类"


def _message(conn, row: dict, settings: dict) -> dict:
    if not settings["public_base_url"]:
        raise NotificationError("未配置系统访问地址，无法生成通知链接")
    try:
        minutes = json.loads(row["minutes"] or "{}")
    except (TypeError, ValueError):
        minutes = {}
    summary = str(minutes.get("summary") or "").strip()
    if len(summary) > 160:
        summary = summary[:157] + "…"
    open_count = conn.execute(
        "SELECT COUNT(*) AS n FROM action_item"
        " WHERE meeting_id=? AND status='open'", (row["meeting_id"],)
    ).fetchone()["n"]
    project = _project_name(conn, row["project_id"])
    title = f"会议纪要已生成：{row['title']}"
    link = f"{settings['public_base_url']}/m/{row['uid']}"
    lines = [
        f"项目：{project}",
        f"时间：{row['recorded_at']}",
        f"待办：{open_count} 项",
    ]
    if summary:
        lines.append(f"摘要：{summary}")
    text = "\n".join(lines)
    html_body = (
        '<div style="font:14px/1.7 -apple-system,BlinkMacSystemFont,'
        'Microsoft YaHei,Arial,sans-serif;color:#1f2937">'
        f'<h2 style="color:#1f3a5f;margin:0 0 12px">{html.escape(title)}</h2>'
        + "".join(f"<p style='margin:4px 0'>{html.escape(line)}</p>"
                  for line in lines)
        + f'<p style="margin:18px 0"><a href="{html.escape(link)}"'
        ' style="background:#1f3a5f;color:#fff;padding:9px 16px;'
        'border-radius:999px;text-decoration:none">查看会议纪要</a></p>'
        '<p style="color:#8a96a3;font-size:12px">由会议记忆自动发送</p></div>'
    )
    return {"title": title, "text": text, "html": html_body, "link": link}


def _send_email(settings: dict, to_addr: str, message: dict) -> None:
    conf = settings["email"]
    if not conf["enabled"]:
        raise NotificationError("邮件通知未启用")
    host = conf["host"]
    port = int(conf["port"])
    from_addr = conf["from_addr"] or conf["user"]
    if not host or not from_addr:
        raise NotificationError("SMTP 配置不完整")
    msg = MIMEText(message["html"], "html", "utf-8")
    msg["Subject"] = Header(message["title"], "utf-8")
    msg["From"] = from_addr
    msg["To"] = to_addr
    if port == 465:
        client = smtplib.SMTP_SSL(host, port, timeout=15)
    else:
        client = smtplib.SMTP(host, port, timeout=15)
        if conf["tls"]:
            client.starttls()
    try:
        if conf["user"]:
            client.login(conf["user"], conf["password"])
        client.sendmail(from_addr, [to_addr], msg.as_string())
    finally:
        try:
            client.quit()
        except Exception:
            pass


def _json_request(url: str, payload: dict | None = None) -> dict:
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(request, timeout=15) as response:
        return json.loads(response.read().decode("utf-8"))


def _wecom_token(conf: dict) -> str:
    key = (conf["corp_id"], conf["secret"])
    with TOKEN_LOCK:
        cached = TOKEN_CACHE.get(key)
        if cached and cached[1] > time.time():
            return cached[0]
    query = urllib.parse.urlencode({
        "corpid": conf["corp_id"], "corpsecret": conf["secret"]})
    data = _json_request(
        f"{conf['base_url']}/cgi-bin/gettoken?{query}")
    if int(data.get("errcode") or 0) != 0:
        raise NotificationError(
            f"企业微信获取 token 失败：{data.get('errmsg') or data}")
    token = str(data.get("access_token") or "")
    expires = int(data.get("expires_in") or 7200)
    if not token:
        raise NotificationError("企业微信未返回 access_token")
    with TOKEN_LOCK:
        TOKEN_CACHE[key] = (token, time.time() + max(expires - 120, 60))
    return token


def _send_wecom(settings: dict, userid: str, message: dict) -> None:
    conf = settings["wecom"]
    if not conf["enabled"]:
        raise NotificationError("企业微信通知未启用")
    if not conf["corp_id"] or not conf["agent_id"] or not conf["secret"]:
        raise NotificationError("企业微信配置不完整")
    description = message["text"].replace("\n", "<br>")
    if len(description) > 480:
        description = description[:477] + "…"
    payload = {
        "touser": userid,
        "msgtype": "textcard",
        "agentid": int(conf["agent_id"]),
        "textcard": {
            "title": message["title"][:64],
            "description": description,
            "url": message["link"],
            "btntxt": "查看纪要",
        },
    }
    for attempt in range(2):
        token = _wecom_token(conf)
        url = (f"{conf['base_url']}/cgi-bin/message/send?"
               + urllib.parse.urlencode({"access_token": token}))
        data = _json_request(url, payload)
        errcode = int(data.get("errcode") or 0)
        if errcode == 0:
            return
        if errcode in {40014, 42001} and attempt == 0:
            with TOKEN_LOCK:
                TOKEN_CACHE.pop((conf["corp_id"], conf["secret"]), None)
            continue
        raise NotificationError(
            f"企业微信发送失败：{data.get('errmsg') or errcode}")


def send_test(cfg, conn, channel: str, user: dict) -> str:
    settings = get_settings(conn, mask=False)
    message = {
        "title": "会议记忆通知测试",
        "text": ("这是一条测试通知。\n"
                 "收到后说明邮件或企业微信通道配置可用。"),
        "html": ("<p>这是一条测试通知。</p><p>收到后说明邮件通道"
                 "配置可用。</p>"),
        "link": settings["public_base_url"] + "/",
    }
    if channel == "email":
        if not user.get("email"):
            raise NotificationError("当前账号未填写邮箱")
        _send_email(settings, user["email"], message)
        return f"测试邮件已发送至 {user['email']}"
    if channel == "wecom":
        if not user.get("wecom_userid"):
            raise NotificationError("当前账号未填写企业微信 UserID")
        _send_wecom(settings, user["wecom_userid"], message)
        return f"测试消息已发送至 {user['wecom_userid']}"
    raise NotificationError("不支持的通知通道")


def run_once(cfg) -> int:
    conn = db.connect(cfg.db_path)
    sent = 0
    try:
        rows = conn.execute(
            "SELECT o.*, u.email, u.wecom_userid, u.display_name,"
            " m.uid, m.title, m.minutes, m.recorded_at, m.project_id"
            " FROM notification_outbox o"
            " JOIN app_user u ON u.id=o.user_id"
            " JOIN meeting m ON m.id=o.meeting_id"
            " WHERE o.status='pending' AND o.next_at<=?"
            " ORDER BY o.id LIMIT 20", (_now(),)
        ).fetchall()
        if not rows:
            return 0
        settings = get_settings(conn, mask=False)
        for row in rows:
            try:
                message = _message(conn, dict(row), settings)
                if row["channel"] == "email":
                    _send_email(settings, row["email"], message)
                else:
                    _send_wecom(settings, row["wecom_userid"], message)
                conn.execute(
                    "UPDATE notification_outbox SET status='sent',"
                    " sent_at=?, error=NULL WHERE id=?", (_now(), row["id"]))
                sent += 1
                log_event("info", "notification_sent",
                          uid=row["uid"], detail=row["channel"])
            except Exception as exc:
                attempts = int(row["attempts"] or 0) + 1
                error = str(exc)[:500]
                if attempts >= MAX_ATTEMPTS:
                    conn.execute(
                        "UPDATE notification_outbox SET status='failed',"
                        " attempts=?, error=? WHERE id=?",
                        (attempts, error, row["id"]))
                else:
                    next_at = (datetime.now()
                               + timedelta(minutes=5 * attempts)
                               ).strftime("%Y-%m-%d %H:%M:%S")
                    conn.execute(
                        "UPDATE notification_outbox SET attempts=?,"
                        " next_at=?, error=? WHERE id=?",
                        (attempts, next_at, error, row["id"]))
                log_event("warn", "notification_failed",
                          uid=row["uid"], detail=f"{row['channel']}: {error}")
    finally:
        conn.close()
    return sent


def start(cfg, stop: threading.Event) -> threading.Thread:
    def loop() -> None:
        while not stop.is_set():
            try:
                run_once(cfg)
            except Exception:
                traceback.print_exc()
            stop.wait(10)

    thread = threading.Thread(target=loop, daemon=True, name="notifier")
    thread.start()
    return thread
