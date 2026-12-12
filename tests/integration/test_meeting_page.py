import json

from fastapi.testclient import TestClient

from app.main import create_app
from app.services import settings as settings_service
from app.storage import (action_repo, db, meeting_repo, project_repo,
                         relation_repo)


def _seed(cfg, status="done", template_key="standard"):
    conn = db.connect(cfg.db_path)
    try:
        pid = project_repo.ensure_project(conn, "项目A")
        mid = meeting_repo.create(
            conn, uid="20261121-100000-abcd", title="三季度进度会",
            project_id=pid, recorded_at="2026-11-21 10:00:00",
            audio_filename="a.m4a", template_key=template_key, status=status)
        meeting_repo.update_fields(
            conn, mid,
            transcript=json.dumps([{"idx": 0, "start": 0, "end": 4,
                                    "speaker": "王总", "text": "今天过一下进度。"}],
                                  ensure_ascii=False),
            minutes=json.dumps({
                "summary": "本次会议讨论了进度。",
                "topics": [{"title": "进度", "points": [], "segment_ids": [0]}],
                "decisions": [], "actions": [], "open_issues": [], "people": [],
            }, ensure_ascii=False))
        action_repo.replace(conn, mid, [{
            "owner": "王总", "task": "整理问题清单", "due": "本周",
            "quote": "今天过一下进度。", "segment_ids": [0],
        }])
    finally:
        conn.close()
    return mid


def _client(cfg):
    client = TestClient(create_app(cfg, start_threads=False))
    client.__enter__()
    client.post("/login", data={"username": "admin", "password": "test-pass"})
    return client


def test_meeting_page_renders_minutes_and_transcript(cfg):
    _seed(cfg)
    client = _client(cfg)
    try:
        html = client.get("/m/20261121-100000-abcd").text
        assert "本次会议讨论了进度。" in html
        assert "今天过一下进度。" in html
        assert "返回列表" in html
    finally:
        client.__exit__(None, None, None)


def test_relations_section_is_collapsed(cfg):
    mid = _seed(cfg)
    conn = db.connect(cfg.db_path)
    try:
        pid = project_repo.ensure_project(conn, "项目A")
        previous = meeting_repo.create(
            conn, uid="20261120-100000-prev", title="上次进度会",
            project_id=pid, recorded_at="2026-11-20 10:00:00",
            audio_filename="prev.m4a", status="done")
        relation_repo.replace(conn, mid, [{
            "target_id": previous, "kind": "topic_repeat",
            "detail": "上次也讨论过进度", "quote": "进度"}])
    finally:
        conn.close()
    client = _client(cfg)
    try:
        html = client.get("/m/20261121-100000-abcd").text
        assert "与以往会议的关联（1 条）" in html
        assert html.count('<details class="transcript">') == 2
    finally:
        client.__exit__(None, None, None)


def test_minutes_follow_template_section_order(cfg):
    conn = db.connect(cfg.db_path)
    try:
        settings_service.save_template(conn, {
            "key": "ordered", "name": "顺序模板",
            "sections": ["actions", "summary", "topics"],
            "hint": "测试顺序", "custom_sections": [],
        })
    finally:
        conn.close()
    _seed(cfg, template_key="ordered")
    client = _client(cfg)
    try:
        html = client.get("/m/20261121-100000-abcd").text
        assert (html.index('<h2 class="section-title">待办事项</h2>')
                < html.index('<h2 class="section-title">摘要</h2>')
                < html.index('<h2 class="section-title">议题</h2>'))
    finally:
        client.__exit__(None, None, None)


def test_custom_section_can_be_rendered_between_fixed_sections(cfg):
    conn = db.connect(cfg.db_path)
    try:
        settings_service.save_template(conn, {
            "key": "mixed", "name": "混合顺序",
            "sections": ["actions", "custom:risks", "summary"],
            "hint": "测试混合顺序",
            "custom_sections": [{"key": "risks", "title": "风险与依赖",
                                 "instruction": "列出风险"}],
        })
    finally:
        conn.close()
    _seed(cfg, template_key="mixed")
    conn = db.connect(cfg.db_path)
    try:
        row = meeting_repo.get_by_uid(conn, "20261121-100000-abcd")
        minutes = json.loads(row["minutes"])
        minutes["custom_sections"] = [{
            "key": "risks", "title": "风险与依赖",
            "items": [{"text": "依赖外部接口", "quote": "今天过一下进度。",
                       "segment_ids": [0]}],
        }]
        meeting_repo.update_fields(
            conn, row["id"],
            minutes=json.dumps(minutes, ensure_ascii=False))
    finally:
        conn.close()
    client = _client(cfg)
    try:
        html = client.get("/m/20261121-100000-abcd").text
        assert (html.index('<h2 class="section-title">待办事项</h2>')
                < html.index('<h2 class="section-title">风险与依赖</h2>')
                < html.index('<h2 class="section-title">摘要</h2>'))
    finally:
        client.__exit__(None, None, None)


def test_meeting_page_404(cfg):
    client = _client(cfg)
    try:
        assert client.get("/m/not-exists").status_code == 404
    finally:
        client.__exit__(None, None, None)


def test_failed_meeting_shows_actionable_reason(cfg):
    mid = _seed(cfg, status="failed")
    conn = db.connect(cfg.db_path)
    try:
        meeting_repo.update_fields(
            conn, mid, error_code="asr_unavailable",
            error_msg="FunASR 识别失败：Cannot interpret 'torch.float32' as a data type")
    finally:
        conn.close()
    client = _client(cfg)
    try:
        html = client.get("/m/20261121-100000-abcd").text
        assert "处理失败" in html
        assert "说话人分离" in html
        assert "技术详情" in html
        assert "torch.float32" in html
        assert "页面每 3 秒自动刷新" not in html
        assert "setTimeout(() => location.reload(), 3000)" not in html
    finally:
        client.__exit__(None, None, None)


def test_retry_moves_failed_to_pending(cfg):
    _seed(cfg, status="failed")
    client = _client(cfg)
    try:
        resp = client.post("/api/meetings/20261121-100000-abcd/retry")
        assert resp.status_code == 200
        assert resp.json()["status"] == "pending"
    finally:
        client.__exit__(None, None, None)


def test_retry_rejects_completed_meeting(cfg):
    _seed(cfg, status="done")
    client = _client(cfg)
    try:
        resp = client.post("/api/meetings/20261121-100000-abcd/retry")
        assert resp.status_code == 409
        assert resp.json()["error"]["code"] == "invalid_state"
    finally:
        client.__exit__(None, None, None)
