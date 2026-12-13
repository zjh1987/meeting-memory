import json
from dataclasses import replace

from fastapi.testclient import TestClient

from app.main import create_app
from app.pipeline import transcribe
from app.providers.errors import ProviderError
from app.storage import db, meeting_repo, project_repo, relation_repo
from app.services import settings as settings_service


def _client(cfg):
    app = create_app(cfg, start_threads=False)
    client = TestClient(app)
    client.post("/login", data={"username": "admin", "password": "test-pass"})
    return client


def test_admin_settings_and_secrets(cfg):
    conn = db.connect(cfg.db_path)
    try:
        settings_service.save_llm(conn, {
            "provider": "openai", "base_url": "http://127.0.0.1:9000/v1",
            "model": "local-model", "api_key": "sk-secret-123456", "temperature": 0.2})
    finally:
        conn.close()
    client = _client(cfg)
    data = client.get("/api/admin/settings").json()
    assert data["llm"]["model"] == "local-model"
    assert data["llm"]["has_key"] is True
    assert "sk-secret-123456" not in json.dumps(data)
    assert data["llm"]["masked_key"].startswith("sk-")
    assert {m["key"] for m in data["asr"]["models"]} == {"asr", "vad", "punc", "spk"}
    page = client.get("/admin")
    assert page.status_code == 200
    assert 'id="llm-profiles"' in page.text


def test_admin_hotwords_and_templates(cfg):
    client = _client(cfg)
    resp = client.put("/api/admin/hotwords",
                      json={"items": ["张敏", "数据同步", "张敏", ""]})
    assert resp.status_code == 200
    assert resp.json()["count"] == 2
    assert cfg.hotword_file.read_text(encoding="utf-8").split() == ["张敏", "数据同步"]

    resp = client.post("/api/admin/templates", json={
        "key": "weekly", "name": "周会",
        "scene": "周会", "description": "固定周会",
        "sections": ["summary", "actions"], "hint": "重点提炼下周计划",
        "custom_sections": [{"key": "risks", "title": "风险与依赖",
                             "instruction": "列出风险"}]})
    assert resp.status_code == 200
    saved = resp.json()["template"]
    assert saved["custom_sections"][0]["title"] == "风险与依赖"
    assert saved["sections"] == ["summary", "actions", "custom:risks"]
    keys = {t["key"] for t in client.get("/api/admin/templates").json()["items"]}
    assert {"standard", "weekly"} <= keys

    resp = client.post("/api/admin/templates", json={
        "key": "bad key", "name": "x", "sections": ["summary"], "hint": ""})
    assert resp.status_code == 400


def test_notification_settings_and_contacts(cfg):
    client = _client(cfg)
    current = client.get("/api/admin/users").json()["current"]
    settings = client.post("/api/admin/notifications", json={
        "public_base_url": "https://meeting.example.com/",
        "email": {"enabled": False, "host": "", "port": 587,
                  "user": "", "from_addr": "", "tls": True,
                  "password": ""},
        "wecom": {"enabled": False, "corp_id": "", "agent_id": "",
                  "secret": "", "base_url": "https://qyapi.weixin.qq.com"},
    })
    assert settings.status_code == 200
    assert settings.json()["settings"]["public_base_url"] == (
        "https://meeting.example.com")

    saved = client.post("/api/admin/notifications/contacts", json={
        "contacts": [{
            "id": current, "email": "admin@example.com",
            "wecom_userid": "admin-wecom",
            "channels": ["email", "wecom"], "enabled": True,
        }]})
    assert saved.status_code == 200
    contact = next(item for item in saved.json()["contacts"]
                   if item["id"] == current)
    assert contact["email"] == "admin@example.com"
    assert contact["channels"] == ["email", "wecom"]

    bad = client.post("/api/admin/notifications/contacts", json={
        "contacts": [{"id": current, "email": "not-an-email",
                      "wecom_userid": "", "channels": ["email"],
                      "enabled": True}]})
    assert bad.status_code == 400


def test_template_supports_custom_section_in_layout(cfg):
    client = _client(cfg)
    resp = client.post("/api/admin/templates", json={
        "key": "mixed-sections", "name": "混合顺序",
        "scene": "自定义", "description": "固定与自定义模块混合排序",
        "sections": ["actions", "custom:risks", "summary"],
        "custom_sections": [{"key": "risks", "title": "风险与依赖",
                             "instruction": "列出风险"}],
        "hint": "测试",
    })
    assert resp.status_code == 200
    saved = resp.json()["template"]
    assert saved["sections"] == [
        "actions", "custom:risks", "summary"]


def test_explicit_layout_can_hide_all_custom_sections(cfg):
    client = _client(cfg)
    resp = client.post("/api/admin/templates", json={
        "key": "hidden-custom", "name": "隐藏自定义",
        "sections": ["summary"], "layout_mode": True,
        "custom_sections": [{"key": "risks", "title": "风险与依赖",
                             "instruction": "列出风险"}],
        "hint": "测试",
    })
    assert resp.status_code == 200
    assert resp.json()["template"]["sections"] == ["summary"]


def test_template_sections_keep_order_and_dedupe(cfg):
    client = _client(cfg)
    resp = client.post("/api/admin/templates", json={
        "key": "ordered-sections", "name": "顺序模板",
        "scene": "自定义", "description": "测试模块顺序",
        "sections": ["actions", "summary", "actions", "topics"],
        "hint": "测试",
    })
    assert resp.status_code == 200
    assert resp.json()["template"]["sections"] == [
        "actions", "summary", "topics"]


def test_template_order_and_default_upload(cfg):
    client = _client(cfg)
    items = client.get("/api/admin/templates").json()["items"]
    assert [item["key"] for item in items][:2] == ["standard", "weekly"]

    created = client.post("/api/admin/templates", json={
        "key": "custom-order", "name": "自定义排序",
        "scene": "自定义", "description": "测试排序",
        "sections": ["summary"], "hint": "测试"})
    assert created.status_code == 200
    assert created.json()["template"]["sort_order"] > 0

    moved = client.post("/api/admin/templates/standard/move",
                        json={"direction": "down"})
    assert moved.status_code == 200
    assert moved.json()["items"][0]["key"] == "weekly"

    upload = client.post(
        "/api/meetings",
        files={"file": ("a.wav", b"fake-audio", "audio/wav")},
        data={"project_name": "项目A"},
    )
    assert upload.status_code == 200
    conn = db.connect(cfg.db_path)
    try:
        row = meeting_repo.get_by_uid(conn, upload.json()["uid"])
    finally:
        conn.close()
    assert row["template_key"] == "weekly"


def test_close_meeting_excluded_from_relations(cfg):
    conn = db.connect(cfg.db_path)
    try:
        pid = project_repo.ensure_project(conn, "项目A")
        first = meeting_repo.create(
            conn, uid="u1", title="一", project_id=pid,
            recorded_at="2026-11-21 10:00:00", audio_filename="u1__a.m4a",
            status="done")
        second = meeting_repo.create(
            conn, uid="u2", title="二", project_id=pid,
            recorded_at="2026-11-21 11:00:00", audio_filename="u2__b.m4a",
            status="done")
    finally:
        conn.close()
    client = _client(cfg)
    assert client.post("/api/admin/meetings/u1/close",
                       json={"closed": True}).status_code == 200
    conn = db.connect(cfg.db_path)
    try:
        previous = meeting_repo.previous_done(conn, pid, second + 1)
        assert [m["uid"] for m in previous] == ["u2"]
    finally:
        conn.close()


def test_regenerate_minutes_uses_selected_template(cfg):
    transcript = json.dumps([
        {"idx": 0, "start": 0.0, "end": 3.0, "speaker": "张敏",
         "text": "讨论一下项目进度。"}],
        ensure_ascii=False)
    conn = db.connect(cfg.db_path)
    try:
        pid = project_repo.ensure_project(conn, "项目A")
        meeting_repo.create(
            conn, uid="regen1", title="重新生成", project_id=pid,
            recorded_at="2026-12-11 10:00:00", audio_filename="regen1.m4a",
            template_key="standard", status="done")
        mid = meeting_repo.get_by_uid(conn, "regen1")["id"]
        meeting_repo.update_fields(
            conn, mid, transcript=transcript,
            minutes=json.dumps({"summary": "旧纪要"}, ensure_ascii=False))
        meeting_repo.create(
            conn, uid="regen2", title="非法模板", project_id=pid,
            recorded_at="2026-12-11 11:00:00", audio_filename="regen2.m4a",
            template_key="standard", status="done")
        mid2 = meeting_repo.get_by_uid(conn, "regen2")["id"]
        meeting_repo.update_fields(
            conn, mid2, transcript=transcript,
            minutes=json.dumps({"summary": "旧纪要"}, ensure_ascii=False))
    finally:
        conn.close()

    client = _client(cfg)
    page = client.get("/m/regen1")
    assert 'id="regen-modal"' in page.text
    assert 'id="regen-template"' in page.text
    resp = client.post("/api/admin/meetings/regen1/regenerate",
                       json={"template_key": "report"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["template_key"] == "report"
    conn = db.connect(cfg.db_path)
    try:
        row = meeting_repo.get_by_uid(conn, "regen1")
        assert row["status"] == "pending"
        assert row["template_key"] == "report"
        assert row["minutes"] is None
    finally:
        conn.close()

    bad = client.post("/api/admin/meetings/regen2/regenerate",
                      json={"template_key": "no-such-template"})
    assert bad.status_code == 409
    conn = db.connect(cfg.db_path)
    try:
        row = meeting_repo.get_by_uid(conn, "regen2")
        assert row["status"] == "done"
        assert row["template_key"] == "standard"
        assert row["minutes"] is not None
    finally:
        conn.close()


def test_relation_settings_roundtrip(cfg):
    client = _client(cfg)
    resp = client.post("/api/admin/relations", json={
        "enabled": True, "mode": "tracking", "window_days": 90,
        "max_previous": 6, "topic_threshold": 0.55, "task_threshold": 0.45,
        "hint": "预算, 费用\n交付, 上线"})
    assert resp.status_code == 200
    saved = resp.json()["settings"]
    assert saved["window_days"] == 90
    assert saved["mode"] == "tracking"
    assert saved["hint"].startswith("预算")
    settings = client.get("/api/admin/settings").json()
    assert settings["relations"]["max_previous"] == 6

    off = client.post("/api/admin/relations", json={
        "enabled": False, "mode": "off", "window_days": 90,
        "max_previous": 6, "topic_threshold": 0.55,
        "task_threshold": 0.45, "hint": ""})
    assert off.status_code == 200
    assert off.json()["settings"]["mode"] == "off"
    assert off.json()["settings"]["enabled"] is False

    custom = client.post("/api/admin/relations", json={
        "enabled": True, "mode": "custom", "window_days": 90,
        "max_previous": 6, "topic_threshold": 0.55,
        "task_threshold": 0.45, "hint": "",
        "analysis_prompt": "只关注预算与交付相关的历史待办"})
    assert custom.status_code == 200
    assert custom.json()["settings"]["mode"] == "custom"
    assert custom.json()["settings"]["analysis_prompt"].startswith("只关注预算")

    bad = client.post("/api/admin/relations", json={"window_days": 5000})
    assert bad.status_code == 400


def test_admin_project_management_and_reassign(cfg):
    client = _client(cfg)
    created = client.post("/api/admin/projects", json={"name": "项目甲"})
    assert created.status_code == 200
    pid = created.json()["project"]["id"]
    assert client.post("/api/admin/projects", json={"name": "项目甲"}).status_code == 400

    conn = db.connect(cfg.db_path)
    try:
        meeting_repo.create(
            conn, uid="p1", title="会议", project_id=pid,
            recorded_at="2026-11-21 10:00:00", audio_filename="p1.m4a",
            status="done")
    finally:
        conn.close()

    renamed = client.put(f"/api/admin/projects/{pid}", json={"name": "项目乙"})
    assert renamed.status_code == 200
    assert renamed.json()["project"]["name"] == "项目乙"
    items = {item["name"]: item
             for item in client.get("/api/admin/projects").json()["items"]}
    assert items["项目乙"]["meeting_count"] == 1

    target = client.post("/api/admin/projects", json={"name": "归集目标"})
    target_id = target.json()["project"]["id"]
    refused = client.delete(f"/api/admin/projects/{pid}")
    assert refused.status_code == 400
    moved = client.delete(f"/api/admin/projects/{pid}?move_to={target_id}")
    assert moved.status_code == 200
    assert moved.json()["moved"] == 1

    conn = db.connect(cfg.db_path)
    try:
        row = meeting_repo.get_by_uid(conn, "p1")
        assert row["project_id"] == target_id
    finally:
        conn.close()


def test_admin_can_move_single_meeting(cfg):
    client = _client(cfg)
    first = client.post("/api/admin/projects", json={"name": "甲"}).json()["project"]["id"]
    second = client.post("/api/admin/projects", json={"name": "乙"}).json()["project"]["id"]
    conn = db.connect(cfg.db_path)
    try:
        meeting_repo.create(
            conn, uid="m1", title="会议", project_id=first,
            recorded_at="2026-11-21 10:00:00", audio_filename="m1.m4a",
            status="done")
    finally:
        conn.close()
    resp = client.post("/api/admin/meetings/m1/project",
                       json={"project_id": second})
    assert resp.status_code == 200
    conn = db.connect(cfg.db_path)
    try:
        assert meeting_repo.get_by_uid(conn, "m1")["project_id"] == second
    finally:
        conn.close()


def test_admin_can_change_meeting_owner(cfg):
    client = _client(cfg)
    created = client.post("/api/admin/users", json={
        "username": "owner-member", "display_name": "归属成员",
        "password": "member-pass", "role": "member"})
    member_id = created.json()["user"]["id"]
    conn = db.connect(cfg.db_path)
    try:
        pid = project_repo.ensure_project(conn, "项目A")
        meeting_repo.create(
            conn, uid="m-owner", title="待归属会议", project_id=pid,
            recorded_at="2026-11-23 09:00:00", audio_filename="m-owner__a.m4a",
            status="done")
    finally:
        conn.close()

    resp = client.post("/api/admin/meetings/m-owner/owner",
                       json={"user_id": member_id})
    assert resp.status_code == 200
    conn = db.connect(cfg.db_path)
    try:
        assert meeting_repo.get_by_uid(conn, "m-owner")["owner_id"] == member_id
    finally:
        conn.close()

    member = TestClient(create_app(cfg, start_threads=False))
    member.post("/login", data={"username": "owner-member",
                                "password": "member-pass"})
    assert member.get("/m/m-owner").status_code == 200
    assert member.post("/api/admin/meetings/m-owner/owner",
                       json={"user_id": member_id}).status_code == 403

    cleared = client.post("/api/admin/meetings/m-owner/owner",
                          json={"user_id": None})
    assert cleared.status_code == 200
    assert member.get("/m/m-owner").status_code == 404


def _create_llm_profile(client, name, model, base_url, api_key="", activate=False):
    resp = client.post("/api/admin/llm/profiles", json={
        "name": name, "provider": "openai", "base_url": base_url,
        "model": model, "api_key": api_key, "temperature": 0.2,
        "activate": activate})
    assert resp.status_code == 200, resp.text
    return resp.json()["profile"]


def test_llm_profiles_crud_and_switch(cfg):
    client = _client(cfg)
    initial = client.get("/api/admin/settings").json()
    assert len(initial["llm_profiles"]) == 1
    assert initial["llm_active_id"] == initial["llm_profiles"][0]["id"]

    deepseek = _create_llm_profile(
        client, "DeepSeek 在线", "deepseek-chat",
        "https://api.deepseek.com/v1", "sk-deepseek-1234567890", activate=True)
    local = _create_llm_profile(
        client, "本地 Qwen", "qwen2.5-32b-instruct",
        "http://127.0.0.1:8000/v1")
    assert deepseek["active"] is True
    assert deepseek["has_key"] is True
    assert deepseek["api_key"] == ""
    assert "sk-deepseek-1234567890" not in json.dumps(deepseek)

    data = client.get("/api/admin/settings").json()
    assert data["llm_active_id"] == deepseek["id"]
    assert data["llm"]["model"] == "deepseek-chat"
    assert data["llm"]["profile_name"] == "DeepSeek 在线"
    assert [p["name"] for p in data["llm_profiles"]][-2:] == [
        "DeepSeek 在线", "本地 Qwen"]
    assert "sk-deepseek-1234567890" not in json.dumps(data)

    # 编辑时 API Key 留空表示保持原密钥
    edited = client.post("/api/admin/llm/profiles", json={
        "id": deepseek["id"], "name": "DeepSeek V3", "provider": "openai",
        "base_url": "https://api.deepseek.com/v1", "model": "deepseek-reasoner",
        "api_key": "", "temperature": 0.3}).json()["profile"]
    assert edited["name"] == "DeepSeek V3"
    assert edited["has_key"] is True
    assert edited["active"] is True

    switched = client.post("/api/admin/llm/active",
                           json={"id": local["id"]}).json()
    assert switched["profile"]["active"] is True
    data = client.get("/api/admin/settings").json()
    assert data["llm_active_id"] == local["id"]
    assert data["llm"]["model"] == "qwen2.5-32b-instruct"

    # 删除当前使用配置后自动回退到剩余配置
    assert client.delete(
        f"/api/admin/llm/profiles/{local['id']}").status_code == 200
    data = client.get("/api/admin/settings").json()
    assert all(p["id"] != local["id"] for p in data["llm_profiles"])
    assert data["llm_active_id"] == initial["llm_active_id"]

    assert client.delete(
        "/api/admin/llm/profiles/99999").status_code == 404
    assert client.post("/api/admin/llm/profiles", json={
        "name": "坏配置", "provider": "openai",
        "base_url": "api.example.com", "model": "x"}).status_code == 400
    assert client.post("/api/admin/llm/profiles", json={
        "name": "", "provider": "mock"}).status_code == 400
    assert client.post("/api/admin/test-llm",
                       json={"profile_id": 99999}).status_code == 404


def test_llm_profile_can_be_created_after_deleting_all(cfg):
    client = _client(cfg)
    data = client.get("/api/admin/settings").json()
    for profile in data["llm_profiles"]:
        assert client.delete(
            f"/api/admin/llm/profiles/{profile['id']}").status_code == 200
    data = client.get("/api/admin/settings").json()
    assert data["llm_profiles"] == []
    assert data["llm_active_id"] is None

    created = _create_llm_profile(
        client, "Ollama 本地", "qwen2.5:7b",
        "http://host.docker.internal:11434/v1")
    assert created["active"] is True
    data = client.get("/api/admin/settings").json()
    assert len(data["llm_profiles"]) == 1
    assert data["llm_active_id"] == created["id"]


def test_app_release_upload_and_public_download(cfg):
    client = _client(cfg)
    resp = client.post(
        "/api/admin/app-apk",
        files={"file": ("app.apk", b"fake-apk", "application/vnd.android.package-archive")},
        data={"version_code": "4", "version_name": "1.0.3", "notes": "测试版本"})
    assert resp.status_code == 200
    release = resp.json()["release"]
    assert release["version_code"] == 4

    info = client.get("/api/app/android/latest").json()
    assert info["available"] is True
    assert info["url"].endswith(".apk")
    download = client.get(info["url"])
    assert download.status_code == 200
    assert download.content == b"fake-apk"

    anonymous = TestClient(create_app(cfg, start_threads=False))
    assert anonymous.get("/api/app/android/latest").status_code == 200


def test_windows_release_upload_and_public_download(cfg):
    client = _client(cfg)
    assert client.get("/api/app/windows/latest").json() == {"available": False}

    resp = client.post(
        "/api/admin/app-windows",
        files={"file": ("MeetingMemoryRecorder.exe", b"fake-exe", "application/octet-stream")},
        data={"version_name": "1.2.0", "notes": "增加自动更新"})
    assert resp.status_code == 200, resp.text
    release = resp.json()["release"]
    assert release["version_name"] == "1.2.0"
    assert release["file"] == "MeetingMemoryRecorder-v1.2.0.exe"

    info = client.get("/api/app/windows/latest").json()
    assert info["available"] is True
    assert info["version_name"] == "1.2.0"
    assert info["url"].endswith("MeetingMemoryRecorder-v1.2.0.exe")
    download = client.get(info["url"])
    assert download.status_code == 200
    assert download.content == b"fake-exe"

    anonymous = TestClient(create_app(cfg, start_threads=False))
    assert anonymous.get("/api/app/windows/latest").status_code == 200

    bad = client.post(
        "/api/admin/app-windows",
        files={"file": ("x.exe", b"x", "application/octet-stream")},
        data={"version_name": "1.2"})
    assert bad.status_code == 400
    empty = client.post(
        "/api/admin/app-windows",
        files={"file": ("x.exe", b"", "application/octet-stream")},
        data={"version_name": "1.2.1"})
    assert empty.status_code == 400


def test_speaker_voiceprint_admin_api(cfg, monkeypatch):
    monkeypatch.setattr(
        "app.pipeline.media.to_wav",
        lambda source, target: (target.write_bytes(b"wav"), target)[1])
    monkeypatch.setattr("app.pipeline.media.wav_duration_sec",
                        lambda path: 6.0)
    monkeypatch.setattr("app.services.voiceprints.extract_embedding",
                        lambda *args, **kwargs: [1.0, 0.0, 0.0])
    client = _client(cfg)
    assert 'id="vp-list"' in client.get("/voiceprints").text

    created = client.post(
        "/api/speakers", data={"name": "张敏"},
        files=[("samples", ("a.wav", b"fake", "audio/wav"))])
    assert created.status_code == 200, created.text
    profile_id = created.json()["id"]

    listed = client.get("/api/speakers").json()
    assert listed["items"][0]["name"] == "张敏"
    assert listed["items"][0]["sample_count"] == 1
    assert listed["items"][0]["duration_sec"] == 6.0
    assert listed["threshold"] == 0.55

    duplicate = client.post(
        "/api/speakers", data={"name": "张敏"},
        files=[("samples", ("b.wav", b"fake", "audio/wav"))])
    assert duplicate.status_code == 200, duplicate.text
    assert duplicate.json()["created"] is False
    assert duplicate.json()["id"] == profile_id
    bad_ext = client.post(
        "/api/speakers", data={"name": "李工"},
        files=[("samples", ("b.txt", b"fake", "text/plain"))])
    assert bad_ext.status_code == 400

    assert client.put(f"/api/speakers/{profile_id}",
                      json={"name": "张敏（产品）"}).status_code == 200
    added = client.post(
        f"/api/speakers/{profile_id}/samples",
        files={"file": ("c.wav", b"fake", "audio/wav")})
    assert added.status_code == 200, added.text

    conn = db.connect(cfg.db_path)
    try:
        sample_ids = [row["id"] for row in conn.execute(
            "SELECT id FROM speaker_sample WHERE profile_id=?",
            (profile_id,)).fetchall()]
    finally:
        conn.close()
    assert len(sample_ids) == 3
    assert client.delete(
        f"/api/speakers/{profile_id}/samples/{sample_ids[0]}"
    ).status_code == 200

    saved = client.post("/api/speakers/settings",
                        json={"enabled": False, "threshold": 0.7})
    assert saved.status_code == 200
    assert saved.json() == {"ok": True, "enabled": False, "threshold": 0.7}

    assert client.delete(f"/api/speakers/{profile_id}").status_code == 200
    assert client.get("/api/speakers").json()["items"] == []


def test_member_can_enroll_and_manage_own_voiceprint(cfg, monkeypatch):
    monkeypatch.setattr(
        "app.pipeline.media.to_wav",
        lambda source, target: (target.write_bytes(b"wav"), target)[1])
    monkeypatch.setattr("app.pipeline.media.wav_duration_sec",
                        lambda path: 6.0)
    monkeypatch.setattr("app.services.voiceprints.extract_embedding",
                        lambda *args, **kwargs: [0.0, 1.0, 0.0])
    admin = _client(cfg)
    created_user = admin.post("/api/admin/users", json={
        "username": "member1", "display_name": "成员一",
        "password": "member-pass", "role": "member"})
    assert created_user.status_code == 200, created_user.text

    member = TestClient(create_app(cfg, start_threads=False))
    member.post("/login", data={"username": "member1",
                                "password": "member-pass"})
    assert member.get("/voiceprints").status_code == 200
    passage = member.get("/api/speakers/passage").json()
    assert passage["title"] and passage["text"]

    created = member.post(
        "/api/speakers", data={"name": "李工"},
        files=[("samples", ("a.wav", b"fake", "audio/wav"))])
    assert created.status_code == 200, created.text
    profile_id = created.json()["id"]
    item = member.get("/api/speakers").json()["items"][0]
    assert item["mine"] is True
    assert item["can_manage"] is True
    assert member.post("/api/speakers/settings",
                       json={"threshold": 0.6}).status_code == 403

    admin_profile = admin.post(
        "/api/speakers", data={"name": "张敏"},
        files=[("samples", ("b.wav", b"fake", "audio/wav"))]).json()["id"]
    assert member.put(f"/api/speakers/{admin_profile}",
                      json={"name": "冒充"}).status_code == 403
    assert member.delete(f"/api/speakers/{admin_profile}").status_code == 403
    assert member.post(
        f"/api/speakers/{admin_profile}/samples",
        files={"file": ("c.wav", b"fake", "audio/wav")}).status_code == 403
    assert member.post(
        "/api/speakers", data={"name": "张敏"},
        files=[("samples", ("d.wav", b"fake", "audio/wav"))]).status_code == 400

    assert admin.put(f"/api/speakers/{profile_id}",
                     json={"name": "李工（研发）"}).status_code == 200


def test_static_archive_is_served_inside_app(cfg):
    (cfg.site_dir / "index.html").write_text("<html>归档首页</html>",
                                             encoding="utf-8")
    client = _client(cfg)
    resp = client.get("/site/index.html")
    assert resp.status_code == 200
    assert "归档首页" in resp.text


def test_duration_limit_rejects_before_asr(cfg, monkeypatch, tmp_path):
    audio = cfg.ready_dir / "u9__长会议.m4a"
    audio.write_bytes(b"audio")
    wav = tmp_path / "long.wav"
    wav.write_bytes(b"fake")
    monkeypatch.setattr("app.pipeline.media.to_wav", lambda src, dst: wav)
    monkeypatch.setattr("app.pipeline.media.wav_duration_sec", lambda path: 120.0)
    monkeypatch.setattr("app.providers.asr_funasr.FunAsrProvider.transcribe",
                        lambda self, path: [])
    long_cfg = replace(cfg, asr_backend="funasr", max_duration_min=1)
    meeting = {"audio_filename": audio.name}
    try:
        transcribe.run(long_cfg, meeting, {"backend": "funasr"}, 1)
    except ProviderError as exc:
        assert exc.code == "audio_too_long"
        assert "超过上限" in exc.message
    else:
        raise AssertionError("超长音频应被拒绝")
