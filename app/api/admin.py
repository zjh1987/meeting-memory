"""后台管理 API：LLM/ASR 设置、热词、纪要模板与会议管理。"""

import os
import time
from pathlib import Path

from fastapi import APIRouter, Body, File, Form, Request, UploadFile
from fastapi.responses import Response

from app.api import app_update
from app.api.errors import ApiError
from app.config import Config
from app.providers import build_llm
from app.providers.errors import ProviderError
from app.pipeline import archive
from app.services import meetings as meeting_service
from app.services import notifications
from app.services import settings as settings_service
from app.services import users as user_service
from app.storage import db, meeting_repo, project_repo

router = APIRouter(prefix="/api/admin")

MODEL_LABELS = {
    "asr": "Paraformer-zh",
    "vad": "FSMN-VAD",
    "punc": "CT-Punc",
    "spk": "CAM++",
}


def mask_key(key: str) -> str:
    if not key:
        return ""
    if len(key) <= 10:
        return "已配置"
    return f"{key[:3]}****{key[-4:]}"


def model_status(base: Path) -> list[dict]:
    result = []
    for key, label in MODEL_LABELS.items():
        folder = base / key
        files = [p for p in folder.glob("*") if p.is_file()] if folder.is_dir() else []
        size = sum(p.stat().st_size for p in files)
        ready = (folder / "config.yaml").exists() and any(
            p.suffix in {".pt", ".bin"} for p in files)
        result.append({
            "key": key,
            "label": label,
            "path": str(folder),
            "ready": ready,
            "size_mb": round(size / 1024 / 1024, 1),
            "files": len(files),
        })
    return result


def gpu_info() -> dict:
    try:
        import torch
        if torch.cuda.is_available():
            props = torch.cuda.get_device_properties(0)
            return {"available": True, "name": props.name,
                    "memory_mb": int(props.total_memory / 1024 / 1024)}
        return {"available": False, "name": "未检测到 CUDA", "memory_mb": 0}
    except Exception:
        return {"available": False, "name": "未安装 torch", "memory_mb": 0}


def _hotwords(cfg: Config) -> list[str]:
    try:
        return [line.strip() for line in
                cfg.hotword_file.read_text(encoding="utf-8").splitlines()
                if line.strip()]
    except OSError:
        return []


def _metrics(conn) -> dict:
    row = conn.execute(
        "SELECT COUNT(*) AS n, AVG(asr_seconds) AS avg_seconds,"
        " AVG(audio_seconds) AS avg_audio,"
        " AVG(CASE WHEN audio_seconds>0 THEN asr_seconds/audio_seconds END)"
        " AS avg_rtf FROM meeting WHERE asr_seconds IS NOT NULL"
    ).fetchone()
    return {
        "count": row["n"] or 0,
        "avg_seconds": round(row["avg_seconds"] or 0, 2),
        "avg_audio": round(row["avg_audio"] or 0, 1),
        "avg_rtf": round(row["avg_rtf"] or 0, 3),
    }


def _masked_llm(profile: dict) -> dict:
    data = {key: value for key, value in profile.items() if key != "api_key"}
    data.update({
        "api_key": "",
        "has_key": bool(profile.get("api_key")),
        "masked_key": mask_key(profile.get("api_key", "")),
    })
    return data


@router.get("/notifications")
def get_notifications(request: Request):
    cfg = request.app.state.cfg
    conn = db.connect(cfg.db_path)
    try:
        return {
            "settings": notifications.get_settings(conn, mask=True),
            "contacts": notifications.list_contacts(conn),
        }
    finally:
        conn.close()


@router.post("/notifications")
def save_notifications(request: Request, payload: dict = Body(...)):
    cfg = request.app.state.cfg
    conn = db.connect(cfg.db_path)
    try:
        settings = notifications.save_settings(conn, payload)
        return {"settings": settings, "contacts": notifications.list_contacts(conn)}
    except ValueError as exc:
        raise ApiError(400, "invalid_notification_settings", str(exc)) from exc
    finally:
        conn.close()


@router.post("/notifications/contacts")
def save_notification_contacts(request: Request, payload: dict = Body(...)):
    cfg = request.app.state.cfg
    conn = db.connect(cfg.db_path)
    try:
        contacts = notifications.save_contacts(conn, payload.get("contacts") or [])
        return {"contacts": contacts}
    except ValueError as exc:
        raise ApiError(400, "invalid_contacts", str(exc)) from exc
    finally:
        conn.close()


@router.post("/notifications/test")
def test_notification(request: Request, payload: dict = Body(...)):
    cfg = request.app.state.cfg
    conn = db.connect(cfg.db_path)
    try:
        user = conn.execute(
            "SELECT id, username, display_name, email, wecom_userid"
            " FROM app_user WHERE id=?", (request.state.user["id"],)
        ).fetchone()
        if user is None:
            raise ApiError(404, "not_found", "账号不存在")
        message = notifications.send_test(
            cfg, conn, str(payload.get("channel") or ""), dict(user))
        return {"message": message}
    except notifications.NotificationError as exc:
        raise ApiError(400, "notification_test_failed", str(exc)) from exc
    except Exception as exc:
        raise ApiError(400, "notification_test_failed",
                       f"发送失败：{exc}") from exc
    finally:
        conn.close()


@router.get("/settings")
def get_settings(request: Request):
    cfg = request.app.state.cfg
    conn = db.connect(cfg.db_path)
    try:
        llm = settings_service.llm_settings(cfg, conn)
        profiles = settings_service.list_llm_profiles(cfg, conn)
        asr = settings_service.asr_settings(cfg, conn)
        templates = settings_service.list_templates(conn)
        relations = settings_service.relation_settings(conn)
        metrics = _metrics(conn)
    finally:
        conn.close()
    return {
        "llm": _masked_llm(llm),
        "llm_profiles": [_masked_llm(item) for item in profiles],
        "llm_active_id": llm.get("profile_id"),
        "asr": {**asr,
                "models": model_status(Path(asr["model_dir"])),
                "gpu": gpu_info(),
                "metrics": metrics},
        "hotwords": _hotwords(cfg),
        "templates": templates,
        "relations": relations,
    }


@router.post("/llm/profiles")
def save_llm_profile(request: Request, payload: dict = Body(...)):
    cfg = request.app.state.cfg
    conn = db.connect(cfg.db_path)
    try:
        saved = settings_service.save_llm_profile(conn, cfg, payload)
    except ValueError as exc:
        raise ApiError(400, "invalid_llm_profile", str(exc)) from exc
    finally:
        conn.close()
    return {"ok": True, "profile": _masked_llm(saved)}


@router.delete("/llm/profiles/{profile_id}")
def delete_llm_profile(profile_id: int, request: Request):
    cfg = request.app.state.cfg
    conn = db.connect(cfg.db_path)
    try:
        settings_service.delete_llm_profile(conn, profile_id)
    except ValueError as exc:
        raise ApiError(404, "not_found", str(exc)) from exc
    finally:
        conn.close()
    return {"ok": True}


@router.post("/llm/active")
def activate_llm(request: Request, payload: dict = Body(...)):
    cfg = request.app.state.cfg
    try:
        profile_id = int(payload.get("id"))
    except (TypeError, ValueError) as exc:
        raise ApiError(400, "invalid_llm_profile", "请选择配置") from exc
    conn = db.connect(cfg.db_path)
    try:
        saved = settings_service.set_active_llm(conn, cfg, profile_id)
    except ValueError as exc:
        raise ApiError(404, "not_found", str(exc)) from exc
    finally:
        conn.close()
    return {"ok": True, "model": saved["model"],
            "profile": _masked_llm(saved)}


@router.post("/llm")
def save_llm(request: Request, payload: dict = Body(...)):
    cfg = request.app.state.cfg
    conn = db.connect(cfg.db_path)
    try:
        current = settings_service.llm_settings(cfg, conn)
        data = dict(payload)
        if data.get("clear_key"):
            data["api_key"] = ""
        elif not str(data.get("api_key") or "").strip():
            data["api_key"] = current["api_key"]
        settings_service.save_llm(conn, data)
        saved = settings_service.llm_settings(cfg, conn)
    except ValueError as exc:
        raise ApiError(400, "invalid_setting", str(exc)) from exc
    finally:
        conn.close()
    return {"ok": True, "model": saved["model"],
            "masked_key": mask_key(saved["api_key"])}


@router.post("/asr")
def save_asr(request: Request, payload: dict = Body(...)):
    cfg = request.app.state.cfg
    conn = db.connect(cfg.db_path)
    try:
        settings_service.save_asr(conn, payload)
        saved = settings_service.asr_settings(cfg, conn)
    except ValueError as exc:
        raise ApiError(400, "invalid_setting", str(exc)) from exc
    finally:
        conn.close()
    return {"ok": True, "asr": saved}


@router.post("/relations")
def save_relations(request: Request, payload: dict = Body(...)):
    conn = db.connect(request.app.state.cfg.db_path)
    try:
        saved = settings_service.save_relations(conn, payload)
    except ValueError as exc:
        raise ApiError(400, "invalid_relation", str(exc)) from exc
    finally:
        conn.close()
    return {"ok": True, "settings": saved}


@router.post("/test-llm")
def test_llm(request: Request, payload: dict | None = Body(default=None)):
    cfg = request.app.state.cfg
    conn = db.connect(cfg.db_path)
    try:
        profile_id = (payload or {}).get("profile_id")
        if profile_id not in (None, "", 0, "0"):
            try:
                profile_id = int(profile_id)
            except (TypeError, ValueError) as exc:
                raise ApiError(400, "invalid_llm_profile", "配置编号不正确") from exc
            options = settings_service.get_llm_profile(cfg, conn, profile_id)
            if options is None:
                raise ApiError(404, "not_found", "配置不存在")
        else:
            options = settings_service.llm_settings(cfg, conn)
    finally:
        conn.close()
    provider = build_llm(cfg, options)
    started = time.perf_counter()
    try:
        data = provider.complete_json(
            "你是连通性测试助手，只输出 JSON。",
            '请只输出 {"ok": true}，不要输出其他内容。')
    except ProviderError as exc:
        return {"ok": False, "error": f"{exc.code}：{exc.message}"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:300]}
    return {"ok": bool(data.get("ok")), "latency_ms": int(
        (time.perf_counter() - started) * 1000), "model": options["model"]}


@router.post("/asr/check")
def check_asr(request: Request):
    cfg = request.app.state.cfg
    conn = db.connect(cfg.db_path)
    try:
        options = settings_service.asr_settings(cfg, conn)
    finally:
        conn.close()
    if options["backend"] == "mock":
        return {"ok": True, "message": "当前为 mock 后端，无需加载模型"}
    models = model_status(Path(options["model_dir"]))
    missing = [m["label"] for m in models if not m["ready"]]
    return {"ok": not missing,
            "message": "模型文件齐全" if not missing
            else "缺少或不完整：" + "、".join(missing),
            "models": models, "gpu": gpu_info()}


@router.get("/hotwords")
def get_hotwords(request: Request):
    return {"items": _hotwords(request.app.state.cfg)}


@router.put("/hotwords")
def save_hotwords(request: Request, payload: dict = Body(...)):
    cfg = request.app.state.cfg
    words = payload.get("items")
    if words is None:
        words = str(payload.get("text", "")).splitlines()
    cleaned = []
    for word in words:
        value = str(word).strip()
        if not value:
            continue
        if len(value) > 64:
            raise ApiError(400, "invalid_hotword", f"热词过长：{value[:20]}")
        if value not in cleaned:
            cleaned.append(value)
    if len(cleaned) > 500:
        raise ApiError(400, "invalid_hotword", "热词最多 500 个")
    cfg.hotword_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = cfg.hotword_file.with_name(cfg.hotword_file.name + ".part")
    tmp.write_text("\n".join(cleaned) + ("\n" if cleaned else ""), encoding="utf-8")
    os.replace(str(tmp), str(cfg.hotword_file))
    return {"ok": True, "count": len(cleaned)}


@router.get("/templates")
def list_templates(request: Request):
    conn = db.connect(request.app.state.cfg.db_path)
    try:
        return {"items": settings_service.list_templates(conn),
                "sections": list(settings_service.SECTION_KEYS)}
    finally:
        conn.close()


@router.post("/templates")
def save_template(request: Request, payload: dict = Body(...)):
    conn = db.connect(request.app.state.cfg.db_path)
    try:
        saved = settings_service.save_template(conn, payload)
    except ValueError as exc:
        raise ApiError(400, "invalid_template", str(exc)) from exc
    finally:
        conn.close()
    return {"ok": True, "template": saved}


@router.delete("/templates/{key}")
def delete_template(key: str, request: Request):
    conn = db.connect(request.app.state.cfg.db_path)
    try:
        settings_service.delete_template(conn, key)
    except ValueError as exc:
        raise ApiError(400, "invalid_template", str(exc)) from exc
    finally:
        conn.close()
    return {"ok": True}


@router.post("/templates/{key}/move")
def move_template(key: str, request: Request, payload: dict = Body(...)):
    conn = db.connect(request.app.state.cfg.db_path)
    try:
        items = settings_service.move_template(
            conn, key, str(payload.get("direction", "")))
    except ValueError as exc:
        raise ApiError(400, "invalid_template", str(exc)) from exc
    finally:
        conn.close()
    return {"ok": True, "items": items}


@router.post("/meetings/{uid}/close")
def close_meeting(uid: str, request: Request, payload: dict = Body(...)):
    try:
        return meeting_service.set_closed(
            request.app.state.cfg, uid, bool(payload.get("closed")))
    except LookupError as exc:
        raise ApiError(404, "not_found", str(exc)) from exc


@router.post("/meetings/{uid}/regenerate")
def regenerate(uid: str, request: Request,
               payload: dict | None = Body(default=None)):
    template_key = str((payload or {}).get("template_key") or "").strip() or None
    try:
        return meeting_service.regenerate_minutes(
            request.app.state.cfg, uid, template_key)
    except LookupError as exc:
        raise ApiError(404, "not_found", str(exc)) from exc
    except ValueError as exc:
        raise ApiError(409, "invalid_state", str(exc)) from exc


@router.delete("/meetings/{uid}")
def delete_meeting(uid: str, request: Request):
    ok, message = meeting_service.delete_meeting(request.app.state.cfg, uid)
    if not ok:
        raise ApiError(404, "not_found", message)
    return {"ok": True, "message": message}


@router.post("/rebuild-archives")
def rebuild_archives(request: Request):
    count = archive.rebuild_all(request.app.state.cfg)
    return {"ok": True, "count": count}


@router.get("/projects")
def list_projects(request: Request):
    conn = db.connect(request.app.state.cfg.db_path)
    try:
        items = project_repo.list_with_counts(conn)
    finally:
        conn.close()
    return {"items": items,
            "total": sum(item["meeting_count"] for item in items)}


@router.post("/projects")
def create_project(request: Request, payload: dict = Body(...)):
    conn = db.connect(request.app.state.cfg.db_path)
    try:
        project = project_repo.create(conn, payload.get("name", ""))
    except ValueError as exc:
        raise ApiError(400, "invalid_project", str(exc)) from exc
    finally:
        conn.close()
    return {"ok": True, "project": project}


@router.put("/projects/{project_id}")
def rename_project(project_id: int, request: Request, payload: dict = Body(...)):
    conn = db.connect(request.app.state.cfg.db_path)
    try:
        project = project_repo.rename(conn, project_id, payload.get("name", ""))
    except LookupError as exc:
        raise ApiError(404, "not_found", str(exc)) from exc
    except ValueError as exc:
        raise ApiError(400, "invalid_project", str(exc)) from exc
    finally:
        conn.close()
    return {"ok": True, "project": project}


@router.delete("/projects/{project_id}")
def delete_project(project_id: int, request: Request, move_to: int | None = None):
    conn = db.connect(request.app.state.cfg.db_path)
    try:
        result = project_repo.delete(conn, project_id, move_to=move_to)
    except LookupError as exc:
        raise ApiError(404, "not_found", str(exc)) from exc
    except ValueError as exc:
        raise ApiError(400, "invalid_project", str(exc)) from exc
    finally:
        conn.close()
    return {"ok": True, **result}


@router.post("/meetings/{uid}/project")
def set_meeting_project(uid: str, request: Request, payload: dict = Body(...)):
    conn = db.connect(request.app.state.cfg.db_path)
    try:
        row = meeting_repo.get_by_uid(conn, uid)
        if row is None:
            raise ApiError(404, "not_found", "会议不存在")
        try:
            project_id = int(payload.get("project_id"))
        except (TypeError, ValueError) as exc:
            raise ApiError(400, "invalid_project", "必须指定项目") from exc
        if project_repo.get(conn, project_id) is None:
            raise ApiError(404, "not_found", "项目不存在")
        meeting_repo.update_fields(conn, row["id"], project_id=project_id)
    finally:
        conn.close()
    return {"ok": True, "project_id": project_id}


@router.post("/meetings/{uid}/owner")
def set_meeting_owner(uid: str, request: Request, payload: dict = Body(...)):
    conn = db.connect(request.app.state.cfg.db_path)
    try:
        row = meeting_repo.get_by_uid(conn, uid)
        if row is None:
            raise ApiError(404, "not_found", "会议不存在")
        raw = payload.get("user_id")
        owner_id = None
        if raw not in (None, "", 0, "0"):
            try:
                owner_id = int(raw)
            except (TypeError, ValueError) as exc:
                raise ApiError(400, "invalid_user", "账号不正确") from exc
            if user_service.get_user(conn, owner_id) is None:
                raise ApiError(404, "not_found", "账号不存在")
        meeting_repo.update_fields(conn, row["id"], owner_id=owner_id)
    finally:
        conn.close()
    return {"ok": True, "owner_id": owner_id}


@router.post("/app-apk")
async def upload_app_apk(request: Request, file: UploadFile = File(...),
                         version_code: int = Form(...),
                         version_name: str = Form(""),
                         notes: str = Form("")):
    try:
        release = await app_update.save_release(
            request.app.state.cfg, file, version_code, version_name, notes)
    except ValueError as exc:
        raise ApiError(400, "invalid_apk", str(exc)) from exc
    finally:
        await file.close()
    return {"ok": True, "release": release}


@router.post("/app-windows")
async def upload_app_windows(request: Request, file: UploadFile = File(...),
                             version_name: str = Form(...),
                             notes: str = Form("")):
    try:
        release = await app_update.save_windows_release(
            request.app.state.cfg, file, version_name, notes)
    except ValueError as exc:
        raise ApiError(400, "invalid_exe", str(exc)) from exc
    finally:
        await file.close()
    return {"ok": True, "release": release}


@router.get("/users")
def list_users(request: Request):
    conn = db.connect(request.app.state.cfg.db_path)
    try:
        items = user_service.list_users(conn)
    finally:
        conn.close()
    return {"items": items, "current": request.state.user["id"],
            "roles": sorted(user_service.ROLES)}


@router.get("/users/template.csv")
def user_import_template(request: Request):
    content = (
        "\ufeffusername,display_name,password,role\n"
        "zhangsan,张敏,ChangeMe123,member\n"
        "lisi,李四,ChangeMe456,member\n"
    )
    return Response(
        content=content, media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition":
                 "attachment; filename=meeting-memory-users.csv"})


@router.post("/users/batch")
def batch_create_users(request: Request, payload: dict = Body(...)):
    conn = db.connect(request.app.state.cfg.db_path)
    try:
        result = user_service.batch_create_users(
            conn, payload.get("items"))
    except ValueError as exc:
        raise ApiError(400, "invalid_user", str(exc)) from exc
    finally:
        conn.close()
    return {"ok": True, **result}


@router.post("/users")
def create_user(request: Request, payload: dict = Body(...)):
    conn = db.connect(request.app.state.cfg.db_path)
    try:
        user = user_service.create_user(conn, payload)
    except ValueError as exc:
        raise ApiError(400, "invalid_user", str(exc)) from exc
    finally:
        conn.close()
    return {"ok": True, "user": user}


@router.put("/users/{user_id}")
def update_user(user_id: int, request: Request, payload: dict = Body(...)):
    conn = db.connect(request.app.state.cfg.db_path)
    try:
        user = user_service.update_user(conn, user_id, payload)
    except LookupError as exc:
        raise ApiError(404, "not_found", str(exc)) from exc
    except ValueError as exc:
        raise ApiError(400, "invalid_user", str(exc)) from exc
    finally:
        conn.close()
    return {"ok": True, "user": user}


@router.delete("/users/{user_id}")
def delete_user(user_id: int, request: Request):
    conn = db.connect(request.app.state.cfg.db_path)
    try:
        user_service.delete_user(conn, user_id, request.state.user["id"])
    except LookupError as exc:
        raise ApiError(404, "not_found", str(exc)) from exc
    except ValueError as exc:
        raise ApiError(400, "invalid_user", str(exc)) from exc
    finally:
        conn.close()
    return {"ok": True}


@router.post("/password")
def change_password(request: Request, payload: dict = Body(...)):
    conn = db.connect(request.app.state.cfg.db_path)
    try:
        user_service.change_password(
            conn, request.state.user["id"],
            str(payload.get("old_password", "")),
            str(payload.get("new_password", "")))
    except LookupError as exc:
        raise ApiError(404, "not_found", str(exc)) from exc
    except ValueError as exc:
        raise ApiError(400, "invalid_password", str(exc)) from exc
    finally:
        conn.close()
    return {"ok": True, "relogin": True}
