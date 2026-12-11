import json
from datetime import datetime, timedelta

from app.pipeline import maintainer, worker
from app.providers.errors import ProviderError
from app.storage import action_repo, db, meeting_repo, project_repo


def _pending(cfg):
    conn = db.connect(cfg.db_path)
    try:
        pid = project_repo.ensure_project(conn, "项目A")
        mid = meeting_repo.create(
            conn, uid="u1", title="测试会", project_id=pid,
            recorded_at="2026-11-21 10:00:00", audio_filename="u1__测试会.m4a")
    finally:
        conn.close()
    (cfg.ready_dir / "u1__测试会.m4a").write_bytes(b"audio")
    return mid


def test_process_once_completes_pipeline(cfg):
    mid = _pending(cfg)
    assert worker.process_once(cfg) is True
    conn = db.connect(cfg.db_path)
    try:
        m = meeting_repo.get_by_id(conn, mid)
        assert m["status"] == "done"
        assert json.loads(m["minutes"])["summary"]
        assert action_repo.list_for(conn, mid)
    finally:
        conn.close()
    assert (cfg.archive_dir / "u1__测试会.m4a").exists()
    assert list(cfg.site_dir.rglob("index.html"))


def test_auto_title_is_generated_from_minutes(cfg):
    conn = db.connect(cfg.db_path)
    try:
        pid = project_repo.ensure_project(conn, "项目A")
        mid = meeting_repo.create(
            conn, uid="auto-title", title="11月21日 10:00 录音",
            project_id=pid, recorded_at="2026-11-21 10:00:00",
            audio_filename="auto__录音.m4a", title_auto=1)
    finally:
        conn.close()
    (cfg.ready_dir / "auto__录音.m4a").write_bytes(b"audio")

    assert worker.process_once(cfg) is True
    conn = db.connect(cfg.db_path)
    try:
        m = meeting_repo.get_by_id(conn, mid)
        assert m["title"] != "11月21日 10:00 录音"
        assert 0 < len(m["title"]) <= 20
        assert m["title_auto"] == 1
    finally:
        conn.close()


def test_process_once_returns_false_when_empty(cfg):
    assert worker.process_once(cfg) is False


def test_short_transcript_discards_meeting(cfg, monkeypatch):
    mid = _pending(cfg)
    monkeypatch.setattr(
        "app.pipeline.transcribe.run",
        lambda *args, **kwargs: ([
            {"idx": 0, "start": 0.0, "end": 2.0, "speaker": "S1",
             "text": "嗯嗯，好的，谢谢。"},
        ], {}),
    )
    assert worker.process_once(cfg) is True
    conn = db.connect(cfg.db_path)
    try:
        assert meeting_repo.get_by_id(conn, mid) is None
        assert conn.execute(
            "SELECT COUNT(*) AS n FROM action_item WHERE meeting_id=?",
            (mid,)).fetchone()["n"] == 0
        assert conn.execute(
            "SELECT COUNT(*) AS n FROM relation"
            " WHERE meeting_id=? OR target_id=?", (mid, mid)
        ).fetchone()["n"] == 0
    finally:
        conn.close()
    assert not (cfg.ready_dir / "u1__测试会.m4a").exists()
    assert not (cfg.archive_dir / "u1__测试会.m4a").exists()


def test_existing_short_transcript_is_discarded(cfg, monkeypatch):
    mid = _pending(cfg)
    conn = db.connect(cfg.db_path)
    try:
        meeting_repo.update_fields(
            conn, mid, transcript=json.dumps(
                [{"idx": 0, "speaker": "S1", "text": "好的"}],
                ensure_ascii=False))
    finally:
        conn.close()

    def should_not_run(*args, **kwargs):
        raise AssertionError("已有短逐字稿时不应重新转写")

    monkeypatch.setattr("app.pipeline.transcribe.run", should_not_run)
    assert worker.process_once(cfg) is True
    conn = db.connect(cfg.db_path)
    try:
        assert meeting_repo.get_by_id(conn, mid) is None
    finally:
        conn.close()
    assert not (cfg.ready_dir / "u1__测试会.m4a").exists()


def test_transient_error_is_requeued(cfg, monkeypatch):
    mid = _pending(cfg)

    def boom(cfg_arg, meeting, *args, **kwargs):
        raise ProviderError("asr_timeout", "超时", transient=True)

    monkeypatch.setattr("app.pipeline.transcribe.run", boom)
    assert worker.process_once(cfg) is True
    conn = db.connect(cfg.db_path)
    try:
        m = meeting_repo.get_by_id(conn, mid)
        assert m["status"] == "pending"
        assert m["retry_count"] == 1
        assert m["next_retry_at"] is not None
        assert m["error_code"] == "asr_timeout"
    finally:
        conn.close()


def test_reclaim_zombies(cfg):
    mid = _pending(cfg)
    conn = db.connect(cfg.db_path)
    try:
        old = (datetime.now() - timedelta(seconds=600)).strftime("%Y-%m-%d %H:%M:%S")
        meeting_repo.update_fields(conn, mid, status="transcribing",
                                   started_at=old, heartbeat_at=old)
    finally:
        conn.close()
    assert maintainer.reclaim_zombies(cfg) == 1
    conn = db.connect(cfg.db_path)
    try:
        m = meeting_repo.get_by_id(conn, mid)
        assert m["status"] == "pending"
        assert m["retry_count"] == 1
    finally:
        conn.close()


def test_reclaim_zombies_marks_exhausted_relating_as_failed(cfg):
    mid = _pending(cfg)
    conn = db.connect(cfg.db_path)
    try:
        old = (datetime.now() - timedelta(seconds=600)).strftime("%Y-%m-%d %H:%M:%S")
        meeting_repo.update_fields(conn, mid, status="relating", retry_count=3,
                                   started_at=old, heartbeat_at=old)
    finally:
        conn.close()
    assert maintainer.reclaim_zombies(cfg) == 1
    conn = db.connect(cfg.db_path)
    try:
        m = meeting_repo.get_by_id(conn, mid)
        assert m["status"] == "failed"
        assert m["error_code"] == "worker_timeout"
    finally:
        conn.close()
