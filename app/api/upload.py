import re
import shutil
import sqlite3
import time
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, File, Form, Request, UploadFile

from app.api.errors import ApiError
from app.services import settings as settings_service
from app.storage import db, files, meeting_repo, project_repo

router = APIRouter(prefix="/api")

# Android 在用户未填标题时自动生成的时间名，视为“未编辑”，可由纪要自动命名。
AUTO_TITLE = re.compile(r"^\d{1,2}月\d{1,2}日\s+\d{1,2}:\d{2}\s*录音$")

# 大文件分片上传：Cloudflare 等反向代理对单次请求体有 100 MB 限制，
# 客户端按 4 MB 分片上传，服务端按 upload_id 暂存后合并。
CHUNK_DIR = ".chunks"
CHUNK_MAX_BYTES = 16 * 1024 * 1024
CHUNK_MAX_TOTAL = 400
UPLOAD_ID = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


@router.post("/meetings")
def upload(
    request: Request,
    file: UploadFile = File(...),
    title: str = Form(""),
    project_name: str = Form(""),
    template_key: str = Form(""),
    recorded_at: str = Form(""),
    client_key: str = Form(""),
):
    return _finish_upload(request, file.file, file.filename or "", title,
                          project_name, template_key, recorded_at, client_key)


@router.post("/meetings/chunk")
def upload_chunk(
    request: Request,
    upload_id: str = Form(...),
    index: int = Form(...),
    total: int = Form(...),
    file: UploadFile = File(...),
):
    cfg = request.app.state.cfg
    _check_chunk_args(upload_id, total)
    if index < 0 or index >= total:
        raise ApiError(400, "upload_invalid", "分片序号不正确")
    root = cfg.inbox_dir / CHUNK_DIR
    if index == 0:
        _cleanup_chunks(root)
    folder = root / upload_id
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{index:04d}.part"
    received = 0
    try:
        with target.open("wb") as out:
            while True:
                chunk = file.file.read(1 << 20)
                if not chunk:
                    break
                received += len(chunk)
                if received > CHUNK_MAX_BYTES:
                    raise ValueError("单个分片过大")
                out.write(chunk)
        if received == 0:
            raise ValueError("分片为空")
    except ValueError as exc:
        target.unlink(missing_ok=True)
        raise ApiError(413, "too_large", str(exc)) from exc
    return {"ok": True, "index": index, "received": received}


@router.post("/meetings/complete")
def complete_upload(
    request: Request,
    upload_id: str = Form(...),
    total: int = Form(...),
    filename: str = Form(...),
    title: str = Form(""),
    project_name: str = Form(""),
    template_key: str = Form(""),
    recorded_at: str = Form(""),
    client_key: str = Form(""),
):
    cfg = request.app.state.cfg
    _check_chunk_args(upload_id, total)
    folder = cfg.inbox_dir / CHUNK_DIR / upload_id
    parts = [folder / f"{i:04d}.part" for i in range(total)]
    if not all(part.is_file() for part in parts):
        raise ApiError(400, "upload_incomplete",
                       "分片不完整，请重新上传录音")
    merged = cfg.inbox_dir / f".merge-{upload_id}.part"
    try:
        with merged.open("wb") as out:
            for part in parts:
                with part.open("rb") as src:
                    shutil.copyfileobj(src, out, 1 << 20)
        with merged.open("rb") as stream:
            return _finish_upload(request, stream, filename, title,
                                  project_name, template_key, recorded_at,
                                  client_key)
    finally:
        merged.unlink(missing_ok=True)
        shutil.rmtree(folder, ignore_errors=True)


def _check_chunk_args(upload_id: str, total: int) -> None:
    if not UPLOAD_ID.fullmatch(upload_id or ""):
        raise ApiError(400, "upload_invalid", "分片标识不正确")
    if total < 1 or total > CHUNK_MAX_TOTAL:
        raise ApiError(400, "upload_invalid", "分片数量不正确")


def _cleanup_chunks(root: Path, max_age_sec: int = 86400) -> None:
    if not root.is_dir():
        return
    deadline = time.time() - max_age_sec
    for entry in root.iterdir():
        try:
            if entry.is_dir() and entry.stat().st_mtime < deadline:
                shutil.rmtree(entry, ignore_errors=True)
        except OSError:
            continue


def _finish_upload(request: Request, stream, filename: str, title: str,
                   project_name: str, template_key: str,
                   recorded_at: str, client_key: str = "") -> dict:
    cfg = request.app.state.cfg
    # 客户端重试或切换线路时会重发同一段录音，用 client_key 复用已有记录，
    # 避免后台出现多条重复会议。
    client_key = (client_key or "").strip()[:120]
    if client_key:
        existed = _client_key_uid(cfg, client_key)
        if existed:
            return {"uid": existed}
    ext = Path(filename).suffix.lower()
    if ext not in files.AUDIO_SUFFIXES:
        raise ApiError(400, "upload_invalid", "不支持的音频格式")
    project_name = project_name.strip()
    if not project_name:
        raise ApiError(400, "upload_invalid", "必须选择项目")
    recorded_raw = recorded_at.strip()
    if recorded_raw:
        try:
            recorded_value = datetime.strptime(
                recorded_raw, "%Y-%m-%d %H:%M:%S"
            ).strftime("%Y-%m-%d %H:%M:%S")
        except ValueError as exc:
            raise ApiError(400, "upload_invalid", "录音时间格式不正确") from exc
    else:
        recorded_value = meeting_repo.now_str()
    conn = db.connect(cfg.db_path)
    try:
        template_keys = {t["key"] for t in settings_service.list_templates(conn)}
        if not template_key:
            template_key = settings_service.default_template_key(conn)
        elif template_key not in template_keys:
            raise ApiError(400, "upload_invalid", "未知的纪要模板")
    finally:
        conn.close()
    if files.free_gb(cfg.data_dir) < cfg.min_free_gb:
        raise ApiError(503, "storage_full", "服务器磁盘空间不足")

    raw_title = title.strip()
    title_auto = 1 if not raw_title or AUTO_TITLE.fullmatch(raw_title) else 0
    safe_title = files.sanitize_title(raw_title or Path(filename).stem)
    uid = files.new_uid()
    meta = {"project": project_name, "title": safe_title,
            "recorded_at": recorded_value}
    try:
        path, size, _ = files.save_stream(
            stream, cfg.inbox_dir, uid, safe_title, ext, meta,
            max_bytes=cfg.max_upload_mb * 1024 * 1024,
        )
    except ValueError as exc:
        raise ApiError(413, "too_large", str(exc)) from exc

    meta_path = cfg.inbox_dir / f"{path.stem}.json"
    if size == 0:
        path.unlink(missing_ok=True)
        meta_path.unlink(missing_ok=True)
        raise ApiError(400, "upload_invalid", "文件为空")

    conn = db.connect(cfg.db_path)
    try:
        pid = project_repo.ensure_project(conn, project_name)
        meeting_repo.create(
            conn, uid=uid, title=safe_title, project_id=pid,
            recorded_at=meta["recorded_at"], audio_filename=path.name,
            audio_size=size, template_key=template_key, status="uploading",
            owner_id=request.state.user["id"], title_auto=title_auto,
        )
    except sqlite3.IntegrityError:
        # Harvester 可能已抢先接管该文件并建了同名 uid 的行。
        if meeting_repo.get_by_uid(conn, uid) is not None:
            _remember_client_key(cfg, client_key, uid)
            return {"uid": uid}
        path.unlink(missing_ok=True)
        meta_path.unlink(missing_ok=True)
        raise
    except Exception:
        if meeting_repo.get_by_uid(conn, uid) is None:
            path.unlink(missing_ok=True)
            meta_path.unlink(missing_ok=True)
        raise
    finally:
        conn.close()
    _remember_client_key(cfg, client_key, uid)
    return {"uid": uid}


def _client_key_uid(cfg, client_key: str) -> str:
    """client_key 已上传过则返回对应 uid；对应会议已不存在时清理该键。"""
    conn = db.connect(cfg.db_path)
    try:
        row = conn.execute(
            "SELECT uid FROM upload_key WHERE client_key=?",
            (client_key,)).fetchone()
        if row is None:
            return ""
        uid = row[0]
        if meeting_repo.get_by_uid(conn, uid) is not None:
            return uid
        conn.execute("DELETE FROM upload_key WHERE client_key=?", (client_key,))
        conn.commit()
        return ""
    except sqlite3.Error:
        return ""
    finally:
        conn.close()


def _remember_client_key(cfg, client_key: str, uid: str) -> None:
    if not client_key:
        return
    conn = db.connect(cfg.db_path)
    try:
        conn.execute(
            "INSERT OR REPLACE INTO upload_key(client_key, uid, created_at) "
            "VALUES(?,?,?)",
            (client_key, uid, meeting_repo.now_str()))
        conn.commit()
    except sqlite3.Error:
        pass
    finally:
        conn.close()
