"""会议纪要人工编辑、待办状态维护与关联重新分析。"""

import json
import traceback
from datetime import datetime

from app.config import Config
from app.core import state
from app.core.logging import log_event
from app.pipeline import archive, relations
from app.services import settings as settings_service
from app.storage import action_repo, db, meeting_repo, relation_repo
from app.web import context, render

MAX_TEXT = 5000
MAX_QUOTE = 2000


def _text(value, limit: int = MAX_TEXT) -> str:
    return str(value or "").strip()[:limit]


def _segment_ids(value) -> list[int]:
    result = []
    for item in value or []:
        try:
            number = int(item)
        except (TypeError, ValueError):
            continue
        if number >= 0:
            result.append(number)
    return result


def normalize_minutes(payload: dict, current: dict) -> dict:
    """把前端提交的结构化纪要整理成与模型输出一致的结构。"""
    if not isinstance(payload, dict):
        raise ValueError("纪要内容格式不正确")
    summary = _text(payload.get("summary"), 5000)
    if not summary:
        raise ValueError("摘要不能为空")

    topics = []
    for item in payload.get("topics") or []:
        if not isinstance(item, dict):
            continue
        title = _text(item.get("title"), 100)
        if not title:
            continue
        points = [_text(point, 1000) for point in item.get("points") or []]
        topics.append({
            "title": title,
            "points": [point for point in points if point],
            "segment_ids": _segment_ids(item.get("segment_ids")),
        })

    decisions = []
    for item in payload.get("decisions") or []:
        if not isinstance(item, dict):
            continue
        text = _text(item.get("text"), 2000)
        if text:
            decisions.append({
                "text": text,
                "quote": _text(item.get("quote"), MAX_QUOTE),
                "segment_ids": _segment_ids(item.get("segment_ids")),
            })

    open_issues = []
    for item in payload.get("open_issues") or []:
        if not isinstance(item, dict):
            continue
        text = _text(item.get("text"), 2000)
        if text:
            open_issues.append({
                "text": text,
                "reason": _text(item.get("reason"), 500),
                "quote": _text(item.get("quote"), MAX_QUOTE),
                "segment_ids": _segment_ids(item.get("segment_ids")),
            })

    people = []
    for item in payload.get("people") or []:
        if not isinstance(item, dict):
            continue
        name = _text(item.get("name"), 60)
        if name:
            people.append({"name": name,
                           "role": _text(item.get("role"), 60)})

    custom_sections = []
    for index, section in enumerate(payload.get("custom_sections") or []):
        if not isinstance(section, dict):
            continue
        title = _text(section.get("title"), 100)
        if not title:
            continue
        items = []
        for item in section.get("items") or []:
            if not isinstance(item, dict):
                continue
            text = _text(item.get("text"), 2000)
            if text:
                items.append({
                    "text": text,
                    "quote": _text(item.get("quote"), MAX_QUOTE),
                    "segment_ids": _segment_ids(item.get("segment_ids")),
                })
        custom_sections.append({
            "key": _text(section.get("key"), 60) or f"section_{index}",
            "title": title,
            "items": items,
        })

    return {
        "title": str(current.get("title") or ""),
        "summary": summary,
        "topics": topics,
        "decisions": decisions,
        "actions": [],  # 待办单独存 action_item，页面从表里读取
        "open_issues": open_issues,
        "people": people,
        "custom_sections": custom_sections,
    }


def normalize_actions(payload: dict) -> list[dict]:
    actions = []
    for item in payload.get("actions") or []:
        if not isinstance(item, dict):
            continue
        task = _text(item.get("task"), 2000)
        if not task:
            continue
        status = str(item.get("status") or "open")
        if status not in action_repo.STATUSES:
            status = "open"
        actions.append({
            "owner": _text(item.get("owner"), 100) or "待指定",
            "task": task,
            "due": _text(item.get("due"), 100),
            "quote": _text(item.get("quote"), MAX_QUOTE),
            "segment_ids": _segment_ids(item.get("segment_ids")),
            "status": status,
        })
    return actions


def refresh_archive(cfg: Config, uid: str) -> bool:
    """用当前纪要重写该会议的静态归档；失败只记日志，不影响保存。"""
    conn = db.connect(cfg.db_path)
    try:
        meeting = meeting_repo.get_by_uid(conn, uid)
        if meeting is None or meeting["status"] != "done":
            return False
        ctx = context.build_context(conn, meeting)
        html = render.render(
            "meeting.html", m=meeting, standalone=True,
            labels=state.STATUS_LABELS,
            progress=state.progress_of(meeting["status"]), **ctx)
        archive.write_meeting(cfg, meeting, html)
    except Exception:
        traceback.print_exc()
        return False
    finally:
        conn.close()
    try:
        archive.refresh_indices(cfg)
    except Exception:
        traceback.print_exc()
    return True


def save_minutes(cfg: Config, uid: str, payload: dict) -> dict:
    conn = db.connect(cfg.db_path)
    result = None
    try:
        row = meeting_repo.get_by_uid(conn, uid)
        if row is None:
            raise LookupError("会议不存在")
        if not row["minutes"]:
            raise ValueError("该会议还没有纪要，无法编辑")
        try:
            current = json.loads(row["minutes"])
        except (TypeError, ValueError):
            current = {}
        minutes = normalize_minutes(payload, current)
        actions = normalize_actions(payload)
        # minutes 里保留一份待办副本，供关联分析读取；页面展示仍以 action_item 为准。
        minutes["actions"] = [
            {key: action.get(key, "") for key in
             ("owner", "task", "due", "quote", "segment_ids")}
            for action in actions
        ]
        edited_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        meeting_repo.update_fields(
            conn, row["id"],
            minutes=json.dumps(minutes, ensure_ascii=False),
            minutes_edited_at=edited_at,
            relation_analysis=None,
        )
        action_repo.replace(conn, row["id"], actions)
        options = settings_service.relation_settings(conn)
        fresh = meeting_repo.get_by_uid(conn, uid)
        relation_repo.replace(
            conn, row["id"],
            relations.build_relations(conn, fresh, minutes, options))
        log_event("info", "minutes_edited", uid=uid,
                  actions=len(actions))
        result = {"ok": True, "minutes_edited_at": edited_at,
                  "actions": len(actions)}
    finally:
        conn.close()
    # 连接关闭后再写归档，避免长时间持有事务。
    refresh_archive(cfg, uid)
    return result


def set_action_status(cfg: Config, uid: str, action_id: int,
                      status: str) -> bool:
    if status not in action_repo.STATUSES:
        raise ValueError("待办状态不正确")
    conn = db.connect(cfg.db_path)
    try:
        row = meeting_repo.get_by_uid(conn, uid)
        if row is None:
            raise LookupError("会议不存在")
        changed = action_repo.set_status(conn, row["id"], action_id, status)
        if not changed:
            return False
        log_event("info", "action_status", uid=uid, action=action_id,
                  status=status)
    finally:
        conn.close()
    refresh_archive(cfg, uid)
    return True


def refresh_relations(cfg: Config, uid: str) -> dict:
    """按当前关联模式重新计算基础关联与智能分析。"""
    conn = db.connect(cfg.db_path)
    result = None
    try:
        row = meeting_repo.get_by_uid(conn, uid)
        if row is None:
            raise LookupError("会议不存在")
        if not row["minutes"]:
            raise ValueError("该会议还没有纪要")
        try:
            minutes = json.loads(row["minutes"])
        except (TypeError, ValueError) as exc:
            raise ValueError("纪要内容损坏，无法分析") from exc
        options = settings_service.relation_settings(conn)
        basic = relations.build_relations(conn, row, minutes, options)
        relation_repo.replace(conn, row["id"], basic)
        mode = options.get("mode", "basic")
        analysis = None
        if options.get("enabled") and mode in {"tracking", "smart"}:
            analysis = relations.build_analysis(
                cfg, conn, row, minutes, options,
                settings_service.llm_settings(cfg, conn))
        meeting_repo.update_fields(
            conn, row["id"],
            relation_analysis=json.dumps(analysis, ensure_ascii=False)
            if analysis else None)
        log_event("info", "relations_refreshed", uid=uid, mode=mode,
                  items=len(basic))
        result = {"ok": True, "mode": mode, "basic": len(basic),
                  "analysis_items": len((analysis or {}).get("items", []))}
    finally:
        conn.close()
    refresh_archive(cfg, uid)
    return result
