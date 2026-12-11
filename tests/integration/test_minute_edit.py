import json
from datetime import datetime

from fastapi.testclient import TestClient

from app.main import create_app
from app.services import settings as settings_service
from app.storage import action_repo, db, meeting_repo, project_repo


def _client(cfg):
    client = TestClient(create_app(cfg, start_threads=False))
    client.post("/login", data={"username": "admin", "password": "test-pass"})
    return client


def _seed(cfg, uid="edit-1", owner_id=None):
    conn = db.connect(cfg.db_path)
    try:
        pid = project_repo.ensure_project(conn, "项目A")
        meeting_repo.create(
            conn, uid=uid, title="编辑测试", project_id=pid,
            recorded_at="2026-12-12 10:00:00", audio_filename=f"{uid}.m4a",
            status="done", owner_id=owner_id)
        mid = meeting_repo.get_by_uid(conn, uid)["id"]
        minutes = {
            "title": "编辑测试",
            "summary": "原摘要",
            "topics": [{"title": "进度", "points": ["推进中"],
                        "segment_ids": [0]}],
            "decisions": [], "actions": [], "open_issues": [], "people": [],
            "custom_sections": [],
        }
        meeting_repo.update_fields(
            conn, mid,
            minutes=json.dumps(minutes, ensure_ascii=False),
            transcript=json.dumps([{
                "idx": 0, "start": 0, "end": 3, "speaker": "张敏",
                "text": "讨论进度。"}], ensure_ascii=False))
        action_repo.replace(conn, mid, [{
            "owner": "张敏", "task": "整理清单", "due": "本月底",
            "quote": "我整理", "segment_ids": [0]}])
        return mid
    finally:
        conn.close()


def _payload():
    return {
        "summary": "人工修订后的摘要",
        "topics": [{"title": "进度", "points": ["已完成 80%"],
                    "segment_ids": [0]}],
        "decisions": [{"text": "月底上线", "quote": "月底上线",
                       "segment_ids": [0]}],
        "actions": [{"owner": "李工", "task": "提交测试报告", "due": "周五",
                     "quote": "周五行", "status": "done",
                     "segment_ids": [0]}],
        "open_issues": [{"text": "预算未定", "reason": "待审批",
                         "quote": "预算待定", "segment_ids": [0]}],
        "people": [{"name": "张敏", "role": "产品"}],
        "custom_sections": [{
            "key": "risks", "title": "风险",
            "items": [{"text": "接口不稳定", "quote": "接口不稳定",
                       "segment_ids": [0]}],
        }],
    }


def test_admin_can_edit_minutes_and_archive(cfg):
    mid = _seed(cfg)
    client = _client(cfg)
    resp = client.post("/api/meetings/edit-1/minutes", json=_payload())
    assert resp.status_code == 200, resp.text
    assert resp.json()["actions"] == 1

    conn = db.connect(cfg.db_path)
    try:
        row = meeting_repo.get_by_uid(conn, "edit-1")
        minutes = json.loads(row["minutes"])
        actions = action_repo.list_for(conn, mid)
    finally:
        conn.close()
    assert minutes["summary"] == "人工修订后的摘要"
    assert minutes["topics"][0]["points"] == ["已完成 80%"]
    assert minutes["open_issues"][0]["reason"] == "待审批"
    assert row["minutes_edited_at"]
    assert actions[0]["task"] == "提交测试报告"
    assert actions[0]["status"] == "done"

    page = client.get("/m/edit-1")
    assert "人工修订后的摘要" in page.text
    assert "人工修订于" in page.text
    archive = (cfg.site_dir / "2026" / "12" / "12" / "edit-1" / "index.html")
    assert archive.is_file()
    assert "人工修订后的摘要" in archive.read_text(encoding="utf-8")


def test_action_status_can_be_changed(cfg):
    mid = _seed(cfg)
    conn = db.connect(cfg.db_path)
    try:
        action_id = action_repo.list_for(conn, mid)[0]["id"]
    finally:
        conn.close()
    client = _client(cfg)
    resp = client.post(f"/api/meetings/edit-1/actions/{action_id}",
                       json={"status": "cancelled"})
    assert resp.status_code == 200
    conn = db.connect(cfg.db_path)
    try:
        assert action_repo.list_for(conn, mid)[0]["status"] == "cancelled"
    finally:
        conn.close()
    assert client.post(f"/api/meetings/edit-1/actions/{action_id}",
                       json={"status": "bad"}).status_code == 400


def test_member_can_edit_only_own_minutes(cfg):
    admin = _client(cfg)
    created = admin.post("/api/admin/users", json={
        "username": "editmember", "display_name": "编辑成员",
        "password": "member-pass", "role": "member"})
    assert created.status_code == 200
    conn = db.connect(cfg.db_path)
    try:
        user_id = created.json()["user"]["id"]
    finally:
        conn.close()
    _seed(cfg, uid="own-1", owner_id=user_id)

    member = TestClient(create_app(cfg, start_threads=False))
    member.post("/login", data={"username": "editmember",
                                "password": "member-pass"})
    own = member.get("/m/own-1/edit")
    assert own.status_code == 200
    assert member.post("/api/meetings/own-1/minutes",
                       json=_payload()).status_code == 200
    assert member.get("/m/edit-1/edit").status_code == 404
    assert member.post("/api/meetings/edit-1/minutes",
                       json=_payload()).status_code == 404


def test_refresh_relations_uses_smart_mode(cfg, monkeypatch):
    warnings = _seed(cfg, uid="prev-1")
    _seed(cfg, uid="edit-1")
    conn = db.connect(cfg.db_path)
    try:
        settings_service.save_relations(conn, {
            "enabled": True, "mode": "tracking", "window_days": 365,
            "max_previous": 10, "topic_threshold": 0.6,
            "task_threshold": 0.5, "hint": ""})
    finally:
        conn.close()

    def fake_analysis(*args, **kwargs):
        return {
            "mode": "tracking",
            "summary": "上次待办仍未处理",
            "items": [{
                "kind": "action", "status": "unhandled",
                "text": "整理清单", "owner": "张敏", "due": "",
                "source_uid": "prev-1", "source_title": "编辑测试",
                "source_time": "2026-12-12 10:00:00",
                "evidence": "", "note": "本次未提及",
            }],
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }

    monkeypatch.setattr(
        "app.services.minute_edit.relations.build_analysis", fake_analysis)
    client = _client(cfg)
    resp = client.post("/api/meetings/edit-1/relations/refresh")
    assert resp.status_code == 200, resp.text
    assert resp.json()["analysis_items"] == 1

    conn = db.connect(cfg.db_path)
    try:
        row = meeting_repo.get_by_uid(conn, "edit-1")
        analysis = json.loads(row["relation_analysis"])
    finally:
        conn.close()
    assert analysis["summary"] == "上次待办仍未处理"

    page = client.get("/m/edit-1")
    assert "智能分析" in page.text
    assert "上次待办仍未处理" in page.text
    assert "未处理" in page.text
