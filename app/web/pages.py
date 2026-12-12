import json
from datetime import datetime
from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from app.api.auth import can_access_meeting
from app.core import state
from app.services import dashboard as dashboard_service
from app.services import settings as settings_service
from app.services import sharing
from app.services import users as user_service
from app.storage import action_repo, db, files, meeting_repo, project_repo
from app.web import context, render

router = APIRouter()


@router.get("/", response_class=HTMLResponse)
def dashboard(request: Request):
    cfg = request.app.state.cfg
    user = request.state.user
    owner_id = None if user["role"] == "admin" else user["id"]
    conn = db.connect(cfg.db_path)
    try:
        data = dashboard_service.overview(cfg, conn, owner_id=owner_id)
    finally:
        conn.close()
    return HTMLResponse(render.render(
        "dashboard.html", user=request.state.user,
        labels=state.STATUS_LABELS, **data))


@router.get("/meetings", response_class=HTMLResponse)
def meeting_list(request: Request, project_id: int | None = None,
                 status: str | None = None, date: str | None = None,
                 page: int = 1):
    cfg = request.app.state.cfg
    user = request.state.user
    owner_id = None if user["role"] == "admin" else user["id"]
    conn = db.connect(cfg.db_path)
    try:
        items, total = meeting_repo.list_page(
            conn, project_id=project_id, status=status, date=date,
            page=max(page, 1), size=15, owner_id=owner_id)
        projects = project_repo.list_all(conn, owner_id=owner_id)
    finally:
        conn.close()
    groups: list[dict] = []
    for item in items:
        item["progress"] = state.progress_of(item["status"])
        key = (item["recorded_at"] or "")[:7]
        if not groups or groups[-1]["key"] != key:
            try:
                label = f"{int(key[:4])}年{int(key[5:7])}月"
            except (ValueError, TypeError):
                label = "日期未知"
            groups.append({"key": key, "label": label, "items": []})
        groups[-1]["items"].append(item)
    return HTMLResponse(render.render(
        "index.html", groups=groups, projects=projects, total=total,
        page=page, filters={"project_id": project_id, "status": status,
                            "date": date},
        labels=state.STATUS_LABELS, user=request.state.user,
    ))


@router.get("/upload", response_class=HTMLResponse)
def upload_page(request: Request):
    cfg = request.app.state.cfg
    user = request.state.user
    owner_id = None if user["role"] == "admin" else user["id"]
    conn = db.connect(cfg.db_path)
    try:
        projects = project_repo.list_all(conn, owner_id=owner_id)
        templates = settings_service.list_templates(conn)
        asr = settings_service.asr_settings(cfg, conn)
    finally:
        conn.close()
    try:
        pending = len([p for p in cfg.inbox_dir.iterdir()
                       if p.is_file() and p.suffix.lower() in files.AUDIO_SUFFIXES])
        free_gb = round(files.free_gb(cfg.data_dir), 1)
    except OSError:
        pending, free_gb = 0, 0
    info = {
        "inbox": str(cfg.inbox_dir),
        "free_gb": free_gb,
        "pending": pending,
        "scan_interval": cfg.scan_interval,
        "max_upload_mb": cfg.max_upload_mb,
        "max_duration_min": asr["max_duration_min"],
        "formats": "、".join(sorted(files.AUDIO_SUFFIXES)),
    }
    return HTMLResponse(render.render(
        "upload.html", projects=projects, templates=templates, info=info,
        user=request.state.user))


@router.get("/m/{uid}", response_class=HTMLResponse)
def meeting_page(request: Request, uid: str):
    conn = db.connect(request.app.state.cfg.db_path)
    try:
        meeting = meeting_repo.get_by_uid(conn, uid)
        user = request.state.user
        if not can_access_meeting(user, meeting):
            return HTMLResponse("<h1>404</h1><p>会议不存在</p>", status_code=404)
        ctx = context.build_context(conn, meeting, user)
        ctx["export_modules"] = sharing.available_modules(ctx)
    finally:
        conn.close()
    return HTMLResponse(render.render(
        "meeting.html", m=meeting, labels=state.STATUS_LABELS,
        progress=state.progress_of(meeting["status"]),
        standalone=False, user=request.state.user, **ctx,
    ))


def _export_html(conn, meeting: dict, user: dict, modules, *,
                 shared: bool, expires: str, print_mode: bool,
                 download_mode: bool = False,
                 default_all: bool = True) -> str:
    ctx = context.build_context(conn, meeting, user)
    available = [item["key"] for item in sharing.available_modules(ctx)]
    selected = sharing.normalize_modules(modules, available,
                                         default=default_all)
    sections = sharing.build_export_sections(ctx, selected)
    custom_titles = {
        str(section.get("key") or ""): str(section.get("title") or "")
        for section in ctx["tmpl"].get("custom_sections") or []
    }
    return render.render(
        "meeting_export.html", m=meeting, user=user,
        shared=shared, share_expires=expires, print_mode=print_mode,
        download_mode=download_mode,
        export_sections=sections, custom_titles=custom_titles,
        generated_at=datetime.now().strftime("%Y-%m-%d %H:%M"),
        **ctx,
    )


@router.get("/m/{uid}/export", response_class=HTMLResponse)
def meeting_export(request: Request, uid: str, modules: str = "",
                   download: int = 0, print_mode: int = 0):
    cfg = request.app.state.cfg
    conn = db.connect(cfg.db_path)
    try:
        meeting = meeting_repo.get_by_uid(conn, uid)
        user = request.state.user
        if not can_access_meeting(user, meeting):
            return HTMLResponse("<h1>404</h1><p>会议不存在</p>", status_code=404)
        html = _export_html(conn, meeting, user, modules, shared=False,
                            expires="", print_mode=bool(print_mode),
                            download_mode=bool(download))
    finally:
        conn.close()
    headers = {
        "Cache-Control": "private, no-store",
        "X-Robots-Tag": "noindex, nofollow",
    }
    if download:
        filename = sharing.export_filename(meeting["title"])
        headers["Content-Disposition"] = (
            'attachment; filename="meeting-minutes.html"; '
            f"filename*=UTF-8''{quote(filename, safe='')}")
    return HTMLResponse(html, headers=headers)


@router.get("/share/{token}", response_class=HTMLResponse)
def shared_meeting(request: Request, token: str):
    cfg = request.app.state.cfg
    claims = sharing.read_token(cfg.cookie_secret, token)
    if claims is None:
        return HTMLResponse(
            "<h1>链接无效或已过期</h1><p>请联系分享人重新生成分享链接。</p>",
            status_code=404)
    conn = db.connect(cfg.db_path)
    try:
        user = user_service.get_user(conn, claims["user_id"])
        meeting = meeting_repo.get_by_uid(conn, claims["meeting_uid"])
        if not user or not meeting or not can_access_meeting(user, meeting):
            return HTMLResponse("<h1>404</h1><p>分享内容不存在</p>",
                                status_code=404)
        html = _export_html(
            conn, meeting, user, claims["modules"], shared=True,
            expires=sharing.format_expires(claims["expires"]),
            print_mode=False, default_all=False)
    finally:
        conn.close()
    return HTMLResponse(html, headers={
        "Cache-Control": "no-store",
        "X-Robots-Tag": "noindex, nofollow",
    })


@router.get("/m/{uid}/edit", response_class=HTMLResponse)
def meeting_edit_page(request: Request, uid: str):
    cfg = request.app.state.cfg
    user = request.state.user
    conn = db.connect(cfg.db_path)
    try:
        meeting = meeting_repo.get_by_uid(conn, uid)
        if not can_access_meeting(user, meeting) or not meeting["minutes"]:
            return HTMLResponse("<h1>404</h1><p>会议不存在或还没有纪要</p>",
                                status_code=404)
        try:
            minutes = json.loads(meeting["minutes"])
        except (TypeError, ValueError):
            minutes = {}
        ctx = context.build_context(conn, meeting, user)
        initial = {
            "summary": minutes.get("summary") or "",
            "topics": minutes.get("topics") or [],
            "decisions": minutes.get("decisions") or [],
            "actions": action_repo.list_for(conn, meeting["id"]),
            "open_issues": minutes.get("open_issues") or [],
            "people": minutes.get("people") or [],
            "custom_sections": minutes.get("custom_sections") or [],
            "sections": ctx["tmpl"]["sections"],
            "template_sections": ctx["tmpl"].get("custom_sections") or [],
        }
    finally:
        conn.close()
    return HTMLResponse(render.render(
        "meeting_edit.html", m=meeting, user=user,
        project_name=ctx["project_name"], tmpl=ctx["tmpl"],
        initial_json=json.dumps(initial, ensure_ascii=False)))


@router.get("/voiceprints", response_class=HTMLResponse)
def voiceprints_page(request: Request):
    return HTMLResponse(render.render(
        "voiceprints.html", standalone=False, user=request.state.user))


@router.get("/admin", response_class=HTMLResponse)
def admin_page(request: Request):
    return HTMLResponse(render.render(
        "admin.html", standalone=False, user=request.state.user))
