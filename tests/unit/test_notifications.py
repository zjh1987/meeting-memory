import json

import pytest

from app.services import notifications
from app.services import users as user_service
from app.storage import db, meeting_repo, project_repo


def _seed(cfg):
    conn = db.connect(cfg.db_path)
    try:
        user = user_service.create_user(conn, {
            "username": "notify-user", "password": "notify-pass",
            "display_name": "通知用户", "role": "member",
        })
        conn.execute(
            "UPDATE app_user SET email=?, wecom_userid=? WHERE id=?",
            ("notify@example.com", "zhangsan", user["id"]))
        pid = project_repo.ensure_project(conn, "通知项目")
        mid = meeting_repo.create(
            conn, uid="notify-meeting", title="通知测试会", project_id=pid,
            recorded_at="2026-12-13 10:00:00", audio_filename="n.m4a",
            status="done", owner_id=user["id"])
        meeting_repo.update_fields(
            conn, mid,
            minutes=json.dumps({
                "summary": "通知摘要", "topics": [], "decisions": [],
                "actions": [], "open_issues": [], "people": [],
            }, ensure_ascii=False))
        meeting = meeting_repo.get_by_id(conn, mid)
        return user, meeting
    finally:
        conn.close()


def test_notification_settings_roundtrip_and_mask(cfg):
    conn = db.connect(cfg.db_path)
    try:
        saved = notifications.save_settings(conn, {
            "public_base_url": "https://meeting.example.com/",
            "email": {"enabled": False, "host": "smtp.example.com",
                      "port": 587, "user": "meeting@example.com",
                      "from_addr": "meeting@example.com", "tls": True,
                      "password": "smtp-pass"},
            "wecom": {"enabled": False, "corp_id": "ww1", "agent_id": "1001",
                      "secret": "wecom-secret",
                      "base_url": "https://qyapi.weixin.qq.com"},
        })
        assert saved["public_base_url"] == "https://meeting.example.com"
        assert saved["email"]["password"] == "******"
        assert saved["wecom"]["secret"] == "******"

        # 留空密码保持原值，不会被清空。
        notifications.save_settings(conn, {
            "public_base_url": "https://meeting.example.com",
            "email": {"enabled": False, "host": "smtp.example.com",
                      "port": 587, "user": "", "from_addr": "",
                      "tls": True, "password": ""},
            "wecom": {"enabled": False, "corp_id": "ww1", "agent_id": "1001",
                      "secret": "", "base_url": "https://qyapi.weixin.qq.com"},
        })
        secret = notifications.get_settings(conn, mask=False)
        assert secret["email"]["password"] == "smtp-pass"
        assert secret["wecom"]["secret"] == "wecom-secret"
    finally:
        conn.close()


def test_enqueue_creates_rows_and_skips_duplicates(cfg):
    user, meeting = _seed(cfg)
    conn = db.connect(cfg.db_path)
    try:
        assert notifications.enqueue_meeting(cfg, conn, meeting) == 2
        assert notifications.enqueue_meeting(cfg, conn, meeting) == 0
        rows = conn.execute(
            "SELECT channel, status FROM notification_outbox"
            " WHERE meeting_id=? ORDER BY channel", (meeting["id"],)
        ).fetchall()
        assert [row["channel"] for row in rows] == ["email", "wecom"]
        assert all(row["status"] == "pending" for row in rows)
    finally:
        conn.close()


def test_run_once_marks_notifications_sent(cfg, monkeypatch):
    user, meeting = _seed(cfg)
    conn = db.connect(cfg.db_path)
    try:
        notifications.save_settings(conn, {
            "public_base_url": "https://meeting.example.com",
            "email": {"enabled": False},
            "wecom": {"enabled": False},
        })
        notifications.enqueue_meeting(cfg, conn, meeting)
    finally:
        conn.close()

    calls = []
    monkeypatch.setattr(notifications, "_send_email",
                        lambda settings, to_addr, message: calls.append(
                            ("email", to_addr)))
    monkeypatch.setattr(notifications, "_send_wecom",
                        lambda settings, userid, message: calls.append(
                            ("wecom", userid)))
    assert notifications.run_once(cfg) == 2
    assert set(calls) == {("email", "notify@example.com"),
                          ("wecom", "zhangsan")}
    conn = db.connect(cfg.db_path)
    try:
        rows = conn.execute(
            "SELECT status FROM notification_outbox WHERE meeting_id=?",
            (meeting["id"],)).fetchall()
        assert [row["status"] for row in rows] == ["sent", "sent"]
    finally:
        conn.close()


def test_send_test_requires_contact(cfg):
    conn = db.connect(cfg.db_path)
    try:
        notifications.save_settings(conn, {
            "public_base_url": "https://meeting.example.com",
            "email": {"enabled": False},
            "wecom": {"enabled": False},
        })
        with pytest.raises(notifications.NotificationError):
            notifications.send_test(cfg, conn, "email", {"email": ""})
        with pytest.raises(notifications.NotificationError):
            notifications.send_test(cfg, conn, "wecom",
                                   {"wecom_userid": ""})
    finally:
        conn.close()


def test_message_requires_public_base_url(cfg):
    user, meeting = _seed(cfg)
    conn = db.connect(cfg.db_path)
    try:
        notifications.save_settings(conn, {
            "public_base_url": "",
            "email": {"enabled": False},
            "wecom": {"enabled": False},
        })
        notifications.enqueue_meeting(cfg, conn, meeting)
        assert notifications.run_once(cfg) == 0
        row = conn.execute(
            "SELECT status, error FROM notification_outbox LIMIT 1"
        ).fetchone()
        assert row["status"] == "pending"
        assert "系统访问地址" in row["error"]
    finally:
        conn.close()
