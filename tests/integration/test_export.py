import json

from fastapi.testclient import TestClient

from app.main import create_app
from app.services import meetings as meeting_service
from app.services import users as user_service
from app.storage import action_repo, db, meeting_repo, project_repo


def _seed(cfg):
    conn = db.connect(cfg.db_path)
    try:
        pid = project_repo.ensure_project(conn, "项目A")
        mid = meeting_repo.create(
            conn, uid="share-1", title="分享测试会", project_id=pid,
            recorded_at="2026-11-21 10:00:00", audio_filename="a.m4a",
            status="done")
        meeting_repo.update_fields(
            conn, mid,
            transcript=json.dumps([{
                "idx": 0, "start": 0, "end": 4, "speaker": "说话人1",
                "text": "独特逐字稿内容，用来验证导出模块。",
            }], ensure_ascii=False),
            minutes=json.dumps({
                "summary": "独特摘要内容。",
                "topics": [{"title": "独特议题标题", "points": [],
                            "segment_ids": [0]}],
                "decisions": [], "actions": [], "open_issues": [], "people": [],
            }, ensure_ascii=False))
        action_repo.replace(conn, mid, [{
            "owner": "说话人1", "task": "独特待办任务", "due": "本周",
            "quote": "我来整理清单", "segment_ids": [0],
        }])
    finally:
        conn.close()
    return "share-1"


def _client(cfg):
    client = TestClient(create_app(cfg, start_threads=False))
    client.__enter__()
    client.post("/login", data={"username": "admin", "password": "test-pass"})
    return client


def test_meeting_page_exposes_export_modules(cfg):
    _seed(cfg)
    client = _client(cfg)
    try:
        html = client.get("/m/share-1").text
        assert "导出 / 分享" in html
        assert 'id="export-modules"' in html
        assert 'value="transcript"' in html
    finally:
        client.__exit__(None, None, None)


def test_export_respects_selected_modules_and_download(cfg):
    _seed(cfg)
    client = _client(cfg)
    try:
        html = client.get(
            "/m/share-1/export?modules=summary,actions").text
        assert "独特摘要内容。" in html
        assert "独特待办任务" in html
        assert "独特议题标题" not in html
        assert "独特逐字稿内容" not in html

        resp = client.get(
            "/m/share-1/export?modules=summary&download=1")
        assert resp.status_code == 200
        assert "attachment" in resp.headers["content-disposition"]
        assert "filename*=UTF-8''" in resp.headers["content-disposition"]
        assert "独特摘要内容。" in resp.text
        assert "返回会议" not in resp.text
    finally:
        client.__exit__(None, None, None)


def test_share_link_is_read_only_and_requires_valid_token(cfg):
    _seed(cfg)
    client = _client(cfg)
    try:
        created = client.post(
            "/api/meetings/share-1/share",
            json={"modules": ["summary", "actions"]})
        assert created.status_code == 200
        data = created.json()
        assert data["path"].startswith("/share/")
        assert data["expires_at"]
    finally:
        client.__exit__(None, None, None)

    anonymous = TestClient(
        create_app(cfg, start_threads=False), follow_redirects=False)
    with anonymous:
        page = anonymous.get(data["path"])
        assert page.status_code == 200
        assert "独特摘要内容。" in page.text
        assert "独特待办任务" in page.text
        assert "独特议题标题" not in page.text
        assert page.headers["x-robots-tag"] == "noindex, nofollow"

        assert anonymous.get(data["path"] + "x").status_code == 404
        assert anonymous.get("/m/share-1/export").status_code == 302


def test_member_cannot_export_or_share_other_meeting(cfg):
    _seed(cfg)
    conn = db.connect(cfg.db_path)
    try:
        user_service.create_user(conn, {
            "username": "member-export", "password": "member-pass",
            "display_name": "成员", "role": "member",
        })
    finally:
        conn.close()
    client = TestClient(create_app(cfg, start_threads=False))
    client.__enter__()
    try:
        client.post("/login", data={
            "username": "member-export", "password": "member-pass"})
        assert client.get("/m/share-1/export").status_code == 404
        assert client.post(
            "/api/meetings/share-1/share",
            json={"modules": ["summary"]}).status_code == 404
    finally:
        client.__exit__(None, None, None)


def test_share_link_requires_access_to_meeting(cfg):
    _seed(cfg)
    client = _client(cfg)
    try:
        created = client.post(
            "/api/meetings/share-1/share", json={"modules": ["summary"]})
        path = created.json()["path"]
    finally:
        client.__exit__(None, None, None)

    # token 的签名仍然有效，但会议被删除后分享页应拒绝。
    meeting_service.delete_meeting(cfg, "share-1")
    anonymous = TestClient(
        create_app(cfg, start_threads=False), follow_redirects=False)
    with anonymous:
        assert anonymous.get(path).status_code == 404
