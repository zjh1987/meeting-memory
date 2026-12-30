from fastapi.testclient import TestClient

from app.main import create_app
from app.storage import db, meeting_repo


def _client(cfg):
    app = create_app(cfg, start_threads=False)
    client = TestClient(app)
    client.__enter__()
    client.post("/login", data={"username": "admin", "password": "test-pass"})
    return client


def test_upload_creates_uploading_meeting(cfg):
    client = _client(cfg)
    try:
        resp = client.post(
            "/api/meetings",
            files={"file": ("a.m4a", b"fake-bytes", "audio/mp4")},
            data={"title": "测试会", "project_name": "项目A"},
        )
        assert resp.status_code == 200
        uid = resp.json()["uid"]
        conn = db.connect(cfg.db_path)
        try:
            m = meeting_repo.get_by_uid(conn, uid)
        finally:
            conn.close()
        assert m["status"] == "uploading"
        assert m["title"] == "测试会"
        assert (cfg.inbox_dir / m["audio_filename"]).exists()
        assert not list(cfg.inbox_dir.glob("*.part"))
    finally:
        client.__exit__(None, None, None)


def test_upload_rejects_bad_suffix_and_missing_project(cfg):
    client = _client(cfg)
    try:
        bad = client.post("/api/meetings",
                          files={"file": ("a.txt", b"x", "text/plain")},
                          data={"project_name": "项目A"})
        assert bad.status_code == 400
        no_project = client.post("/api/meetings",
                                 files={"file": ("a.m4a", b"x", "audio/mp4")})
        assert no_project.status_code == 400
        assert no_project.json()["error"]["code"] == "upload_invalid"
    finally:
        client.__exit__(None, None, None)


def test_upload_rejects_empty_file(cfg):
    client = _client(cfg)
    try:
        resp = client.post(
            "/api/meetings",
            files={"file": ("a.m4a", b"", "audio/mp4")},
            data={"title": "空文件", "project_name": "项目A"},
        )
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "upload_invalid"
        assert not list(cfg.inbox_dir.iterdir())
    finally:
        client.__exit__(None, None, None)


def test_upload_long_chinese_title_filename_within_limit(cfg):
    client = _client(cfg)
    try:
        resp = client.post(
            "/api/meetings",
            files={"file": ("a.m4a", b"fake-bytes", "audio/mp4")},
            data={"title": "长" * 100, "project_name": "项目A"},
        )
        assert resp.status_code == 200
        audio = [p for p in cfg.inbox_dir.iterdir() if p.suffix.lower() == ".m4a"]
        assert len(audio) == 1
        assert len(audio[0].name.encode("utf-8")) <= 255
    finally:
        client.__exit__(None, None, None)


def test_upload_accepts_recorded_at(cfg):
    client = _client(cfg)
    try:
        resp = client.post(
            "/api/meetings",
            files={"file": ("a.wav", b"fake-bytes", "audio/wav")},
            data={"title": "补传会议", "project_name": "项目A",
                  "recorded_at": "2026-11-20 09:30:00"},
        )
        assert resp.status_code == 200
        uid = resp.json()["uid"]
        conn = db.connect(cfg.db_path)
        try:
            m = meeting_repo.get_by_uid(conn, uid)
        finally:
            conn.close()
        assert m["recorded_at"] == "2026-11-20 09:30:00"
    finally:
        client.__exit__(None, None, None)


def test_upload_rejects_invalid_recorded_at(cfg):
    client = _client(cfg)
    try:
        resp = client.post(
            "/api/meetings",
            files={"file": ("a.wav", b"fake-bytes", "audio/wav")},
            data={"project_name": "项目A", "recorded_at": "2026/11/20"},
        )
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "upload_invalid"
        assert not list(cfg.inbox_dir.iterdir())
    finally:
        client.__exit__(None, None, None)


def test_upload_sets_owner_and_auto_title(cfg):
    client = _client(cfg)
    try:
        conn = db.connect(cfg.db_path)
        try:
            admin_id = conn.execute(
                "SELECT id FROM app_user WHERE username='admin'"
            ).fetchone()["id"]
        finally:
            conn.close()

        def upload(title=None):
            data = {"project_name": "项目A"}
            if title is not None:
                data["title"] = title
            resp = client.post(
                "/api/meetings",
                files={"file": ("a.m4a", b"fake-bytes", "audio/mp4")},
                data=data)
            assert resp.status_code == 200
            conn = db.connect(cfg.db_path)
            try:
                return meeting_repo.get_by_uid(conn, resp.json()["uid"])
            finally:
                conn.close()

        blank = upload()
        assert blank["owner_id"] == admin_id
        assert blank["title_auto"] == 1
        assert blank["title"].startswith("a")

        explicit = upload("明确的会议名")
        assert explicit["title_auto"] == 0
        assert explicit["title"] == "明确的会议名"

        android_default = upload("11月24日 10:30 录音")
        assert android_default["title_auto"] == 1
    finally:
        client.__exit__(None, None, None)


def test_projects_endpoint(cfg):
    client = _client(cfg)
    try:
        resp = client.get("/api/projects")
        names = [p["name"] for p in resp.json()["items"]]
        assert "未归类" in names
    finally:
        client.__exit__(None, None, None)


def test_chunked_upload_creates_meeting(cfg):
    client = _client(cfg)
    upload_id = "0f8fad5b-d9cb-469f-a165-70867728950e"
    parts = [b"chunk-one-", b"chunk-two-", b"chunk-three"]
    try:
        for index, payload in enumerate(parts):
            resp = client.post(
                "/api/meetings/chunk",
                files={"file": ("blob", payload, "application/octet-stream")},
                data={"upload_id": upload_id, "index": index,
                      "total": len(parts), "filename": "长会议.wav"},
            )
            assert resp.status_code == 200, resp.text
            assert resp.json()["received"] == len(payload)

        done = client.post(
            "/api/meetings/complete",
            data={"upload_id": upload_id, "total": len(parts),
                  "filename": "长会议.wav", "title": "分片会议",
                  "project_name": "项目A",
                  "recorded_at": "2026-12-30 10:00:00"},
        )
        assert done.status_code == 200, done.text
        uid = done.json()["uid"]

        conn = db.connect(cfg.db_path)
        try:
            meeting = meeting_repo.get_by_uid(conn, uid)
        finally:
            conn.close()
        assert meeting["title"] == "分片会议"
        audio = cfg.inbox_dir / meeting["audio_filename"]
        assert audio.read_bytes() == b"".join(parts)
        assert not (cfg.inbox_dir / ".chunks" / upload_id).exists()
        assert not list(cfg.inbox_dir.glob("*.part"))
        assert not list(cfg.inbox_dir.glob(".merge-*"))
    finally:
        client.__exit__(None, None, None)


def test_chunked_upload_requires_all_parts(cfg):
    client = _client(cfg)
    upload_id = "1f8fad5b-d9cb-469f-a165-70867728950e"
    try:
        client.post(
            "/api/meetings/chunk",
            files={"file": ("blob", b"only-one", "application/octet-stream")},
            data={"upload_id": upload_id, "index": 0, "total": 2,
                  "filename": "a.wav"},
        )
        resp = client.post(
            "/api/meetings/complete",
            data={"upload_id": upload_id, "total": 2, "filename": "a.wav",
                  "project_name": "项目A"},
        )
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "upload_incomplete"
    finally:
        client.__exit__(None, None, None)


def test_chunked_upload_validates_id_and_index(cfg):
    client = _client(cfg)
    try:
        bad_id = client.post(
            "/api/meetings/chunk",
            files={"file": ("blob", b"x", "application/octet-stream")},
            data={"upload_id": "../evil", "index": 0, "total": 1,
                  "filename": "a.wav"},
        )
        assert bad_id.status_code == 400
        bad_index = client.post(
            "/api/meetings/chunk",
            files={"file": ("blob", b"x", "application/octet-stream")},
            data={"upload_id": "2f8fad5b-d9cb-469f-a165-70867728950e",
                  "index": 3, "total": 2, "filename": "a.wav"},
        )
        assert bad_index.status_code == 400
        assert not list(cfg.inbox_dir.iterdir())
    finally:
        client.__exit__(None, None, None)


def test_upload_reuses_uid_for_same_client_key(cfg):
    """客户端重试或切换线路重传时，不能生成重复会议。"""
    client = _client(cfg)
    try:
        first = client.post(
            "/api/meetings",
            files={"file": ("a.wav", b"fake-bytes", "audio/wav")},
            data={"title": "重试会议", "project_name": "项目A",
                  "client_key": "android-7-1767100000000"},
        )
        assert first.status_code == 200
        uid = first.json()["uid"]

        second = client.post(
            "/api/meetings",
            files={"file": ("a.wav", b"fake-bytes", "audio/wav")},
            data={"title": "重试会议", "project_name": "项目A",
                  "client_key": "android-7-1767100000000"},
        )
        assert second.status_code == 200
        assert second.json()["uid"] == uid

        conn = db.connect(cfg.db_path)
        try:
            count = conn.execute(
                "SELECT COUNT(*) FROM meeting").fetchone()[0]
        finally:
            conn.close()
        assert count == 1
        assert len([p for p in cfg.inbox_dir.iterdir()
                    if p.suffix.lower() == ".wav"]) == 1
    finally:
        client.__exit__(None, None, None)


def test_chunked_upload_reuses_uid_for_same_client_key(cfg):
    client = _client(cfg)
    try:
        uid = ""
        for attempt in range(2):
            upload_id = f"3f8fad5b-d9cb-469f-a165-7086772895{attempt:02d}"
            resp = client.post(
                "/api/meetings/chunk",
                files={"file": ("blob", b"chunk-data", "application/octet-stream")},
                data={"upload_id": upload_id, "index": 0, "total": 1,
                      "filename": "长会议.wav"},
            )
            assert resp.status_code == 200, resp.text
            done = client.post(
                "/api/meetings/complete",
                data={"upload_id": upload_id, "total": 1,
                      "filename": "长会议.wav", "title": "分片重试",
                      "project_name": "项目A",
                      "client_key": "android-9-1767100000001"},
            )
            assert done.status_code == 200, done.text
            if attempt == 0:
                uid = done.json()["uid"]
            else:
                assert done.json()["uid"] == uid
        conn = db.connect(cfg.db_path)
        try:
            assert conn.execute("SELECT COUNT(*) FROM meeting").fetchone()[0] == 1
        finally:
            conn.close()
    finally:
        client.__exit__(None, None, None)
