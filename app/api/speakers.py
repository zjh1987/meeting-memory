"""声纹库接口：所有登录用户都可以登记，创建人本人或管理员可维护。"""

import uuid
from pathlib import Path

from fastapi import APIRouter, Body, File, Form, Request, UploadFile

from app.api.errors import ApiError
from app.config import Config
from app.providers.errors import ProviderError
from app.services import settings as settings_service
from app.services import voiceprints
from app.storage import db, files

router = APIRouter(prefix="/api/speakers")

VOICE_SAMPLE_MAX_MB = 50


def _profile(conn, profile_id: int):
    return conn.execute(
        "SELECT id, name, created_by FROM speaker_profile WHERE id=?",
        (profile_id,)).fetchone()


def _can_manage(profile, user: dict) -> bool:
    return user["role"] == "admin" or (
        profile["created_by"] is not None
        and profile["created_by"] == user["id"])


def _require_manage(conn, profile_id: int, user: dict):
    profile = _profile(conn, profile_id)
    if profile is None:
        raise ApiError(404, "not_found", "声纹不存在")
    if not _can_manage(profile, user):
        raise ApiError(403, "forbidden", "只能维护自己登记的声纹")
    return profile


async def _save_upload(cfg: Config, upload: UploadFile, ext: str) -> Path:
    tmp_dir = cfg.data_dir / "voiceprints" / ".tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    path = tmp_dir / f"{uuid.uuid4().hex}{ext}"
    try:
        total = 0
        with path.open("wb") as handle:
            while True:
                chunk = await upload.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > VOICE_SAMPLE_MAX_MB * 1024 * 1024:
                    raise ApiError(
                        413, "too_large",
                        f"单个声音样本不能超过 {VOICE_SAMPLE_MAX_MB} MB")
                handle.write(chunk)
        if path.stat().st_size == 0:
            raise ApiError(400, "voiceprint_invalid", "声音样本文件为空")
        return path
    except Exception:
        path.unlink(missing_ok=True)
        raise


@router.get("")
def list_speakers(request: Request):
    user = request.state.user
    conn = db.connect(request.app.state.cfg.db_path)
    try:
        items = voiceprints.list_profiles(conn)
        for item in items:
            item["mine"] = item["created_by"] == user["id"]
            item["can_manage"] = user["role"] == "admin" or item["mine"]
        return {"items": items, "is_admin": user["role"] == "admin",
                **voiceprints.get_settings(conn)}
    finally:
        conn.close()


@router.get("/passage")
def reading_passage():
    return {"title": voiceprints.PASSAGE_TITLE,
            "text": voiceprints.PASSAGE_TEXT,
            "max_seconds": int(voiceprints.MAX_SAMPLE_SEC)}


@router.post("")
async def create_speaker(request: Request, name: str = Form(...),
                         samples: list[UploadFile] = File(...)):
    cfg = request.app.state.cfg
    user = request.state.user
    conn = db.connect(cfg.db_path)
    try:
        created = True
        try:
            profile_id = voiceprints.create_profile(conn, name, user["id"])
        except ValueError as exc:
            # 同名已存在时，创建人或管理员可以直接追加样本。
            row = conn.execute(
                "SELECT id, name, created_by FROM speaker_profile WHERE name=?",
                ((name or "").strip(),)).fetchone()
            if row is None or not _can_manage(row, user):
                raise ApiError(
                    400, "voiceprint_invalid",
                    "该姓名已被登记，且只能由创建人或管理员追加样本") from exc
            profile_id = row["id"]
            created = False
        options = settings_service.asr_settings(cfg, conn)
        saved, errors = 0, []
        for upload in samples:
            ext = Path(upload.filename or "").suffix.lower()
            tmp = None
            try:
                if ext not in files.AUDIO_SUFFIXES:
                    raise ValueError(f"不支持的音频格式：{ext or '未知'}")
                tmp = await _save_upload(cfg, upload, ext)
                voiceprints.add_sample(conn, cfg, options, profile_id, tmp, ext)
                saved += 1
            except (ApiError, ValueError, ProviderError) as exc:
                errors.append(getattr(exc, "message", None) or str(exc))
            finally:
                if tmp is not None:
                    tmp.unlink(missing_ok=True)
                await upload.close()
        if saved == 0:
            if created:
                voiceprints.remove_profile(conn, cfg, profile_id)
            raise ApiError(400, "voiceprint_invalid",
                           errors[0] if errors else "没有可用的声音样本")
        return {"ok": True, "id": profile_id, "created": created,
                "saved": saved, "errors": errors}
    finally:
        conn.close()


@router.post("/settings")
def save_speaker_settings(request: Request, payload: dict = Body(...)):
    if request.state.user["role"] != "admin":
        raise ApiError(403, "forbidden", "只有管理员可以修改识别设置")
    conn = db.connect(request.app.state.cfg.db_path)
    try:
        try:
            options = voiceprints.save_settings(conn, payload)
        except ValueError as exc:
            raise ApiError(400, "voiceprint_invalid", str(exc)) from exc
    finally:
        conn.close()
    return {"ok": True, **options}


@router.put("/{profile_id}")
def rename_speaker(profile_id: int, request: Request,
                   payload: dict = Body(...)):
    conn = db.connect(request.app.state.cfg.db_path)
    try:
        _require_manage(conn, profile_id, request.state.user)
        try:
            voiceprints.rename_profile(conn, profile_id, payload.get("name", ""))
        except ValueError as exc:
            raise ApiError(400, "voiceprint_invalid", str(exc)) from exc
    finally:
        conn.close()
    return {"ok": True}


@router.delete("/{profile_id}")
def delete_speaker(profile_id: int, request: Request):
    cfg = request.app.state.cfg
    conn = db.connect(cfg.db_path)
    try:
        _require_manage(conn, profile_id, request.state.user)
        voiceprints.remove_profile(conn, cfg, profile_id)
    finally:
        conn.close()
    return {"ok": True}


@router.post("/{profile_id}/samples")
async def add_speaker_sample(profile_id: int, request: Request,
                             file: UploadFile = File(...)):
    cfg = request.app.state.cfg
    ext = Path(file.filename or "").suffix.lower()
    if ext not in files.AUDIO_SUFFIXES:
        raise ApiError(400, "voiceprint_invalid", "不支持的音频格式")
    tmp = None
    conn = db.connect(cfg.db_path)
    try:
        _require_manage(conn, profile_id, request.state.user)
        tmp = await _save_upload(cfg, file, ext)
        options = settings_service.asr_settings(cfg, conn)
        try:
            sample = voiceprints.add_sample(
                conn, cfg, options, profile_id, tmp, ext)
        except ValueError as exc:
            raise ApiError(400, "voiceprint_invalid", str(exc)) from exc
        except ProviderError as exc:
            raise ApiError(503, exc.code, exc.message) from exc
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
        await file.close()
        conn.close()
    return {"ok": True, "sample": sample}


@router.delete("/{profile_id}/samples/{sample_id}")
def delete_speaker_sample(profile_id: int, sample_id: int, request: Request):
    cfg = request.app.state.cfg
    conn = db.connect(cfg.db_path)
    try:
        _require_manage(conn, profile_id, request.state.user)
        if not voiceprints.delete_sample(conn, cfg, profile_id, sample_id):
            raise ApiError(404, "not_found", "声音样本不存在")
    finally:
        conn.close()
    return {"ok": True}
