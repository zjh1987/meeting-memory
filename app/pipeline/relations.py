"""跨会议关联：本地确定性规则，不调用大模型、不产生 API 费用。

历史会议按录音时间窗（可配置）回看，并可用“关联提示词”里的同义词组
做关键词补充匹配；只读取历史议题与未闭环待办这两类结构化数据。
"""

import json
import re
from datetime import datetime, timedelta

from app.config import Config
from app.core import similarity
from app.providers import build_llm
from app.storage import action_repo, meeting_repo

TASK_MATCH_THRESHOLD = 0.5
TOPIC_MATCH_THRESHOLD = 0.6
MAX_PREVIOUS = 10
WINDOW_DAYS = 180
MAX_RESULTS = 12
SCAN_LIMIT = 60
MODES = {"off", "basic", "tracking", "smart", "custom"}
MAX_ANALYSIS_ITEMS = 20
MAX_PREVIOUS_ITEMS = 40

ANALYSIS_SYSTEM_PROMPT = """你是跨会议事项跟踪助手，服务于企事业单位管理层。
你的任务是判断本次会议与历史会议中的待办、待定事项和议题之间的落实情况。

必须遵守：
1. 只使用给定的会议纪要数据，不得补充外部知识或猜测。
2. 每条分析必须能对应到给定数据；evidence 尽量引用本次会议或历史纪要中的原句。
3. 历史待办/待定事项在本次会议中没有被提及或推进时，状态为 unhandled（未处理）。
4. 本次会议明确完成或解决的历史事项，状态为 done；有推进但未完成的为 in_progress。
5. 本次会议新产生的待办、待定或待决策事项只作为判断依据，不要输出为 items；
   items 只保留能追溯到历史事项的条目，且 source_ref 必须填写对应的历史 ref。
6. 只有综合分析或自定义模式才可输出议题重复（repeated）；待办闭环模式只分析
   action 和 open_issue。
7. 输出严格 JSON，不要解释。

输出格式：
{"summary": "一句话总结本次会议对历史事项的推进情况",
 "items": [
   {"kind": "action|decision|open_issue|topic",
    "status": "done|in_progress|unhandled|new|pending|repeated",
    "text": "事项名称",
    "owner": "负责人或空串",
    "due": "截止时间或空串",
    "source_ref": "历史事项的 ref；本次新增留空",
    "evidence": "对应原句，可留空",
    "note": "补充说明，可留空"}
 ]}
items 最多 20 条，按重要程度排序。"""

_SPLIT = re.compile(r"[,，、;；/|]+")


def parse_hint_groups(hint: str) -> list[list[str]]:
    """把关联提示词解析成同义词组；每行一组，用逗号/顿号分隔。"""
    groups: list[list[str]] = []
    for line in (hint or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        terms = [term.strip() for term in _SPLIT.split(line)]
        terms = [term for term in terms if 2 <= len(term) <= 32]
        if terms:
            groups.append(terms)
    return groups


def _shared_term(left: str, right: str, groups: list[list[str]]) -> str:
    """返回左右文本命中的同一同义词组里的词；没有命中返回空串。"""
    if not groups:
        return ""
    for group in groups:
        if not any(term in left for term in group):
            continue
        if not any(term in right for term in group):
            continue
        for term in group:
            if term in left:
                return term
    return ""


def _same_topic(title: str, previous_titles: list[str],
                groups: list[list[str]], threshold: float) -> bool:
    for previous in previous_titles:
        if not previous or not title:
            continue
        if title == previous or title in previous or previous in title:
            return True
        if similarity.jaccard(title, previous) >= threshold:
            return True
        if _shared_term(title, previous, groups):
            return True
    return False


def _topic_text(topic: dict) -> str:
    points = " ".join(str(point) for point in topic.get("points") or [])
    return f"{topic.get('title') or ''} {points}".strip()


def _meeting_text(minutes: dict, open_items: list[dict]) -> str:
    parts = [_topic_text(topic) for topic in minutes.get("topics", [])]
    parts.extend(str(item.get("task") or "") for item in open_items)
    return "\n".join(parts)


def _since(meeting: dict, window_days: int) -> str | None:
    if window_days <= 0:
        return None
    try:
        base = datetime.strptime(meeting["recorded_at"], "%Y-%m-%d %H:%M:%S")
    except (KeyError, TypeError, ValueError):
        base = datetime.now()
    return (base - timedelta(days=window_days)).strftime("%Y-%m-%d %H:%M:%S")


def _load_previous(conn, previous: dict) -> tuple[dict, list[dict]]:
    open_items = action_repo.open_for(conn, previous["id"])
    try:
        minutes = json.loads(previous["minutes"]) if previous["minutes"] else {}
    except (TypeError, ValueError):
        minutes = {}
    return minutes, open_items


def scoped_options(conn, meeting: dict, options: dict | None) -> dict:
    """普通成员只能关联自己账号下的会议；管理员不受限制。"""
    result = dict(options or {})
    owner_id = meeting.get("owner_id")
    if owner_id:
        row = conn.execute("SELECT role FROM app_user WHERE id=?",
                           (owner_id,)).fetchone()
        if row is None or row["role"] != "admin":
            result["owner_id"] = owner_id
    return result


def _select_candidates(conn, meeting: dict, minutes: dict, options: dict,
                       max_previous: int, window_days: int,
                       groups: list[list[str]]
                       ) -> list[tuple[dict, dict, list[dict]]]:
    current_topics = minutes.get("topics", [])
    current_actions = minutes.get("actions", [])
    current_text = "\n".join(
        [_topic_text(topic) for topic in current_topics]
        + [str(action.get("task") or "") for action in current_actions])
    candidates = meeting_repo.relation_candidates(
        conn, meeting["project_id"], meeting["id"],
        since=_since(meeting, window_days), owner_id=options.get("owner_id"),
        limit=SCAN_LIMIT)
    # 最近 N 场始终参与；更早的会议只有命中关联关键词时才纳入。
    selected: list[tuple[dict, dict, list[dict]]] = []
    for index, previous in enumerate(candidates):
        if index >= max_previous and not groups:
            break
        previous_minutes, open_items = _load_previous(conn, previous)
        keyword_hit = bool(groups) and bool(_shared_term(
            current_text, _meeting_text(previous_minutes, open_items), groups))
        if index < max_previous or keyword_hit:
            selected.append((previous, previous_minutes, open_items))
        if len(selected) >= max_previous * 2:
            break
    return selected


def _bounds(options: dict) -> tuple[int, int, float, float]:
    try:
        max_previous = max(1, min(int(options.get("max_previous", MAX_PREVIOUS)), 50))
        window_days = max(0, int(options.get("window_days", WINDOW_DAYS)))
        topic_threshold = float(options.get("topic_threshold", TOPIC_MATCH_THRESHOLD))
        task_threshold = float(options.get("task_threshold", TASK_MATCH_THRESHOLD))
    except (TypeError, ValueError):
        max_previous, window_days = MAX_PREVIOUS, WINDOW_DAYS
        topic_threshold, task_threshold = TOPIC_MATCH_THRESHOLD, TASK_MATCH_THRESHOLD
    return max_previous, window_days, topic_threshold, task_threshold


def build_relations(conn, meeting: dict, minutes: dict,
                    options: dict | None = None) -> list[dict]:
    options = scoped_options(conn, meeting, options)
    if options.get("enabled") is False or options.get("mode") == "off":
        return []
    max_previous, window_days, topic_threshold, task_threshold = _bounds(options)
    groups = parse_hint_groups(options.get("hint", ""))
    selected = _select_candidates(conn, meeting, minutes, options,
                                  max_previous, window_days, groups)
    current_topics = minutes.get("topics", [])
    current_actions = minutes.get("actions", [])

    result: list[dict] = []
    matched_topics: set[str] = set()
    for previous, previous_minutes, open_items in selected:
        if len(result) >= MAX_RESULTS:
            break
        unmatched = []
        for item in open_items:
            task = str(item.get("task") or "")
            matched = any(
                similarity.jaccard(task, str(current.get("task") or "")) >= task_threshold
                or _shared_term(task, str(current.get("task") or ""), groups)
                for current in current_actions)
            if not matched:
                unmatched.append(item)
        if unmatched:
            result.append({
                "target_id": previous["id"],
                "kind": "pending_carryover",
                "detail": f"上次还有 {len(unmatched)} 条待办未见结论",
                "quote": unmatched[0]["task"],
            })

        previous_topics = previous_minutes.get("topics", [])
        previous_titles = [str(topic.get("title") or "") for topic in previous_topics]
        previous_topic_text = "\n".join(_topic_text(topic) for topic in previous_topics)
        for topic in current_topics:
            title = str(topic.get("title") or "")
            if not title or title in matched_topics:
                continue
            if not _same_topic(title, previous_titles, groups, topic_threshold):
                continue
            matched_topics.add(title)
            detail = f"议题「{title[:18]}」上次也讨论过"
            keyword = _shared_term(_topic_text(topic), previous_topic_text, groups)
            if keyword and not any(
                    similarity.jaccard(title, previous) >= topic_threshold
                    or title in previous or previous in title
                    for previous in previous_titles if previous):
                detail += f"（关键词：{keyword}）"
            result.append({
                "target_id": previous["id"],
                "kind": "repeat_topic",
                "detail": detail,
                "quote": title,
            })
            break
    return result


def _previous_items(meeting: dict, minutes: dict, open_items: list[dict],
                    mode: str) -> tuple[list[dict], list[dict]]:
    """整理历史会议中仍需跟踪的事项，并生成稳定 ref 供模型引用。"""
    items: list[dict] = []
    for action in open_items:
        items.append({
            "ref": f"{meeting['uid']}:action:{action.get('id')}",
            "kind": "action",
            "text": str(action.get("task") or ""),
            "owner": str(action.get("owner") or ""),
            "due": str(action.get("due") or ""),
            "quote": str(action.get("quote") or ""),
        })
    for index, issue in enumerate(minutes.get("open_issues") or []):
        items.append({
            "ref": f"{meeting['uid']}:issue:{index}",
            "kind": "open_issue",
            "text": str(issue.get("text") or ""),
            "reason": str(issue.get("reason") or ""),
            "quote": str(issue.get("quote") or ""),
        })
    topics: list[dict] = []
    if mode in {"smart", "custom"}:
        for index, topic in enumerate(minutes.get("topics") or []):
            title = str(topic.get("title") or "").strip()
            if title:
                topics.append({
                    "ref": f"{meeting['uid']}:topic:{index}",
                    "title": title,
                })
    return items, topics


def _clean_analysis(data: dict, mode: str, refs: dict[str, dict]) -> dict:
    if not isinstance(data, dict):
        data = {}
    summary = str(data.get("summary") or "").strip()[:500]
    items: list[dict] = []
    for raw in (data.get("items") or [])[:MAX_ANALYSIS_ITEMS]:
        if not isinstance(raw, dict):
            continue
        text = str(raw.get("text") or "").strip()[:200]
        if not text:
            continue
        kind = str(raw.get("kind") or "action")
        if kind not in {"action", "decision", "open_issue", "topic"}:
            kind = "action"
        status = str(raw.get("status") or "unhandled")
        if status not in {"done", "in_progress", "unhandled", "new",
                          "pending", "repeated"}:
            status = "unhandled"
        if mode == "tracking" and (kind == "topic" or status == "repeated"):
            continue
        source = refs.get(str(raw.get("source_ref") or ""))
        # 只保留能追溯到历史会议的条目；本次新增事项不在跨会议区重复罗列。
        if source is None or status == "new":
            continue
        items.append({
            "kind": kind,
            "status": status,
            "text": text,
            "owner": str(raw.get("owner") or "")[:60],
            "due": str(raw.get("due") or "")[:60],
            "source_uid": source["uid"] if source else "",
            "source_title": source["title"] if source else "",
            "source_time": source["recorded_at"] if source else "",
            "evidence": str(raw.get("evidence") or "").strip()[:300],
            "note": str(raw.get("note") or "").strip()[:300],
        })
    return {
        "mode": mode,
        "summary": summary,
        "items": items,
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


def build_analysis(cfg: Config, conn, meeting: dict, minutes: dict,
                   options: dict | None = None,
                   llm_settings: dict | None = None) -> dict | None:
    """调用大模型分析历史待办/待定的落实状态；仅智能模式。"""
    options = scoped_options(conn, meeting, options)
    mode = str(options.get("mode") or "basic")
    if options.get("enabled") is False or mode not in {"tracking", "smart",
                                                       "custom"}:
        return None
    max_previous, window_days, _, _ = _bounds(options)
    groups = parse_hint_groups(options.get("hint", ""))
    selected = _select_candidates(conn, meeting, minutes, options,
                                  max_previous, window_days, groups)

    refs: dict[str, dict] = {}
    previous: list[dict] = []
    previous_topics: list[dict] = []
    for old, old_minutes, open_items in selected:
        items, topics = _previous_items(old, old_minutes, open_items, mode)
        for item in items:
            if len(previous) >= MAX_PREVIOUS_ITEMS:
                break
            ref = item.pop("ref")
            entry = {
                "ref": ref,
                "kind": item["kind"],
                "text": item["text"],
                "owner": item.get("owner", ""),
                "due": item.get("due", ""),
                "quote": item.get("quote", ""),
                "reason": item.get("reason", ""),
                "meeting_uid": old["uid"],
                "meeting_title": old["title"],
                "recorded_at": old["recorded_at"],
            }
            refs[ref] = {"uid": old["uid"], "title": old["title"],
                         "recorded_at": old["recorded_at"]}
            previous.append(entry)
        for topic in topics:
            previous_topics.append({
                "ref": topic["ref"],
                "title": topic["title"],
                "meeting_uid": old["uid"],
                "meeting_title": old["title"],
                "recorded_at": old["recorded_at"],
            })
            refs[topic["ref"]] = {"uid": old["uid"], "title": old["title"],
                                  "recorded_at": old["recorded_at"]}
        if len(previous) >= MAX_PREVIOUS_ITEMS and mode != "smart":
            break

    if not previous and not previous_topics:
        return {"mode": mode, "summary": "暂无可跟踪的历史待办或待定事项。",
                "items": [],
                "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}

    current = {
        "meeting_uid": meeting["uid"],
        "meeting_title": meeting["title"],
        "recorded_at": meeting["recorded_at"],
        "summary": minutes.get("summary", ""),
        "topics": minutes.get("topics", []),
        "decisions": minutes.get("decisions", []),
        "actions": minutes.get("actions", []),
        "open_issues": minutes.get("open_issues", []),
    }
    custom = str(options.get("analysis_prompt") or "").strip()
    if mode == "tracking":
        instruction = ("只分析历史待办与待定事项在本次会议中的落实情况，"
                       "不要输出本次新增事项和重复议题。")
        if custom:
            instruction += "\n管理员补充要求：" + custom
    elif mode == "smart":
        instruction = ("分析历史待办与待定事项的落实情况，同时识别重复议题"
                       "（kind=topic、status=repeated），给出综合判断。")
        if custom:
            instruction += "\n管理员补充要求：" + custom
    else:
        instruction = custom or (
            "分析历史待办、待定与议题的关联情况，给出综合判断。")
    payload = {
        "模式": mode,
        "要求": instruction,
        "本次会议": current,
        "历史待跟进事项": previous,
        "历史议题": previous_topics if mode in {"smart", "custom"} else [],
    }
    provider = build_llm(cfg, llm_settings)
    data = provider.complete_json(
        ANALYSIS_SYSTEM_PROMPT,
        "以下是会议数据，请按要求输出 JSON：\n"
        + json.dumps(payload, ensure_ascii=False))
    return _clean_analysis(data, mode, refs)
