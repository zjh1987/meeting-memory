"""运行时设置与可定制纪要模板。

设置优先读数据库，未保存过则回落到 .env 的 Config 默认值。
"""

import json
import re
from datetime import datetime
from pathlib import Path

from app.config import Config

SECTION_KEYS = ("summary", "topics", "decisions", "actions", "open_issues", "people")
CUSTOM_PREFIX = "custom:"
TEMPLATE_KEY = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
MAX_DURATION_DEFAULT_MIN = 360


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _raw(conn) -> dict[str, str]:
    try:
        rows = conn.execute("SELECT key, value FROM app_setting").fetchall()
    except Exception:
        return {}
    return {row["key"]: row["value"] for row in rows}


def _put(conn, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO app_setting (key, value, updated_at) VALUES (?,?,?)"
        " ON CONFLICT(key) DO UPDATE SET value=excluded.value,"
        " updated_at=excluded.updated_at",
        (key, value, _now()),
    )


def _profile_dict(row) -> dict:
    return {
        "id": row["id"],
        "name": row["name"],
        "provider": row["provider"],
        "base_url": row["base_url"],
        "model": row["model"],
        "api_key": row["api_key"],
        "temperature": float(row["temperature"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def ensure_llm_profiles(cfg: Config, conn) -> None:
    """首次升级时把旧的单套配置迁移为一条“默认配置”。"""
    rows = conn.execute("SELECT * FROM llm_profile ORDER BY id").fetchall()
    raw = _raw(conn)
    active_id = raw.get("llm.active_profile", "")
    if rows:
        if not any(str(row["id"]) == active_id for row in rows):
            _put(conn, "llm.active_profile", str(rows[0]["id"]))
        if raw.get("llm.profiles_initialized") != "1":
            _put(conn, "llm.profiles_initialized", "1")
        return
    if raw.get("llm.profiles_initialized") == "1":
        return
    # 首次迁移加写锁重查一次，避免工作线程与后台页面同时初始化出两条默认配置。
    conn.execute("BEGIN IMMEDIATE")
    try:
        if (conn.execute("SELECT 1 FROM llm_profile LIMIT 1").fetchone()
                or _raw(conn).get("llm.profiles_initialized") == "1"):
            conn.execute("COMMIT")
            return
        provider = raw.get("llm.provider", cfg.llm_provider)
        base_url = raw.get("llm.base_url", cfg.llm_base_url)
        model = raw.get("llm.model", cfg.llm_model)
        api_key = raw.get("llm.api_key", cfg.llm_api_key)
        temperature = float(raw.get("llm.temperature", "0.1"))
        now = _now()
        cur = conn.execute(
            "INSERT INTO llm_profile (name, provider, base_url, model, api_key,"
            " temperature, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
            ("默认配置", provider, base_url, model, api_key, temperature, now, now),
        )
        _put(conn, "llm.active_profile", str(cur.lastrowid))
        _put(conn, "llm.profiles_initialized", "1")
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def _active_profile(conn):
    raw = _raw(conn)
    active_id = raw.get("llm.active_profile", "")
    row = None
    if active_id:
        row = conn.execute("SELECT * FROM llm_profile WHERE id=?",
                           (active_id,)).fetchone()
    if row is None:
        row = conn.execute("SELECT * FROM llm_profile ORDER BY id LIMIT 1"
                           ).fetchone()
        if row is not None:
            _put(conn, "llm.active_profile", str(row["id"]))
    return row


def list_llm_profiles(cfg: Config, conn) -> list[dict]:
    ensure_llm_profiles(cfg, conn)
    active = _active_profile(conn)
    active_id = active["id"] if active else None
    rows = conn.execute("SELECT * FROM llm_profile ORDER BY id").fetchall()
    return [{**_profile_dict(row), "active": row["id"] == active_id}
            for row in rows]


def llm_settings(cfg: Config, conn) -> dict:
    ensure_llm_profiles(cfg, conn)
    row = _active_profile(conn)
    if row is not None:
        data = _profile_dict(row)
        data["profile_id"] = data.pop("id")
        data["profile_name"] = data.pop("name")
        return data
    raw = _raw(conn)
    return {
        "profile_id": None,
        "profile_name": "",
        "provider": raw.get("llm.provider", cfg.llm_provider),
        "base_url": raw.get("llm.base_url", cfg.llm_base_url),
        "api_key": raw.get("llm.api_key", cfg.llm_api_key),
        "model": raw.get("llm.model", cfg.llm_model),
        "temperature": float(raw.get("llm.temperature", "0.1")),
    }


def get_llm_profile(cfg: Config, conn, profile_id: int) -> dict | None:
    ensure_llm_profiles(cfg, conn)
    row = conn.execute("SELECT * FROM llm_profile WHERE id=?",
                       (profile_id,)).fetchone()
    return _profile_dict(row) if row else None


def save_llm_profile(conn, cfg: Config, data: dict) -> dict:
    ensure_llm_profiles(cfg, conn)
    profile_id = data.get("id")
    row = None
    if profile_id not in (None, "", 0, "0"):
        try:
            profile_id = int(profile_id)
        except (TypeError, ValueError) as exc:
            raise ValueError("配置编号不正确") from exc
        row = conn.execute("SELECT * FROM llm_profile WHERE id=?",
                           (profile_id,)).fetchone()
        if row is None:
            raise ValueError("配置不存在")
    name = str(data.get("name") or (row["name"] if row else "")).strip()
    if not name:
        raise ValueError("请填写配置名称")
    provider = str(data.get("provider") or
                   (row["provider"] if row else "openai")).strip()
    if provider not in {"openai", "mock"}:
        raise ValueError("LLM 提供方只支持 openai / mock")
    base_url = str(data.get("base_url", row["base_url"] if row else "")
                   ).strip().rstrip("/")
    model = str(data.get("model", row["model"] if row else "")).strip()
    try:
        temperature = float(data.get("temperature",
                                     row["temperature"] if row else 0.1))
    except (TypeError, ValueError) as exc:
        raise ValueError("temperature 必须是数字") from exc
    if not 0 <= temperature <= 2:
        raise ValueError("temperature 必须在 0 到 2 之间")
    if provider == "openai":
        if not base_url.startswith(("http://", "https://")):
            raise ValueError("Base URL 必须以 http:// 或 https:// 开头")
        if not model:
            raise ValueError("必须填写模型名称")
    if data.get("clear_key"):
        api_key = ""
    else:
        new_key = str(data.get("api_key") or "").strip()
        api_key = new_key or (row["api_key"] if row else "")
    now = _now()
    if row is None:
        cur = conn.execute(
            "INSERT INTO llm_profile (name, provider, base_url, model,"
            " api_key, temperature, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (name, provider, base_url, model, api_key, temperature, now, now),
        )
        profile_id = int(cur.lastrowid)
    else:
        conn.execute(
            "UPDATE llm_profile SET name=?, provider=?, base_url=?, model=?,"
            " api_key=?, temperature=?, updated_at=? WHERE id=?",
            (name, provider, base_url, model, api_key, temperature, now,
             profile_id),
        )
    active = _raw(conn).get("llm.active_profile", "")
    if data.get("activate") or not active:
        _put(conn, "llm.active_profile", str(profile_id))
    saved = conn.execute("SELECT * FROM llm_profile WHERE id=?",
                         (profile_id,)).fetchone()
    return {**_profile_dict(saved),
            "active": _raw(conn).get("llm.active_profile") == str(profile_id)}


def set_active_llm(conn, cfg: Config, profile_id: int) -> dict:
    ensure_llm_profiles(cfg, conn)
    row = conn.execute("SELECT * FROM llm_profile WHERE id=?",
                       (profile_id,)).fetchone()
    if row is None:
        raise ValueError("配置不存在")
    _put(conn, "llm.active_profile", str(profile_id))
    return {**_profile_dict(row), "active": True}


def delete_llm_profile(conn, profile_id: int) -> None:
    row = conn.execute("SELECT id FROM llm_profile WHERE id=?",
                       (profile_id,)).fetchone()
    if row is None:
        raise ValueError("配置不存在")
    conn.execute("DELETE FROM llm_profile WHERE id=?", (profile_id,))
    active = _raw(conn).get("llm.active_profile", "")
    if active == str(profile_id):
        first = conn.execute("SELECT id FROM llm_profile ORDER BY id LIMIT 1"
                             ).fetchone()
        if first is not None:
            _put(conn, "llm.active_profile", str(first["id"]))
        else:
            conn.execute("DELETE FROM app_setting WHERE key=?",
                         ("llm.active_profile",))


def asr_settings(cfg: Config, conn) -> dict:
    raw = _raw(conn)
    return {
        "backend": raw.get("asr.backend", cfg.asr_backend),
        "model_dir": raw.get("asr.model_dir", str(cfg.funasr_model_dir)),
        "device": raw.get("asr.device", cfg.funasr_device),
        "speaker_threshold": float(
            raw.get("asr.speaker_threshold", str(cfg.speaker_threshold))),
        "max_duration_min": int(
            raw.get("asr.max_duration_min", str(MAX_DURATION_DEFAULT_MIN))),
    }


def save_llm(conn, data: dict) -> dict:
    provider = str(data.get("provider", "openai")).strip()
    if provider not in {"openai", "mock"}:
        raise ValueError("LLM 提供方只支持 openai / mock")
    base_url = str(data.get("base_url", "")).strip().rstrip("/")
    model = str(data.get("model", "")).strip()
    api_key = str(data.get("api_key", "")).strip()
    try:
        temperature = float(data.get("temperature", 0.1))
    except (TypeError, ValueError) as exc:
        raise ValueError("temperature 必须是数字") from exc
    if not 0 <= temperature <= 2:
        raise ValueError("temperature 必须在 0 到 2 之间")
    if provider == "openai":
        if not base_url.startswith(("http://", "https://")):
            raise ValueError("Base URL 必须以 http:// 或 https:// 开头")
        if not model:
            raise ValueError("必须填写模型名称")
    _put(conn, "llm.provider", provider)
    _put(conn, "llm.base_url", base_url)
    _put(conn, "llm.model", model)
    _put(conn, "llm.api_key", api_key)
    _put(conn, "llm.temperature", str(temperature))
    # 旧接口保存时同步当前配置，避免新旧两套数据不一致。
    rows = conn.execute("SELECT * FROM llm_profile ORDER BY id").fetchall()
    if rows:
        active = _active_profile(conn)
        target = active or rows[0]
        conn.execute(
            "UPDATE llm_profile SET provider=?, base_url=?, model=?,"
            " api_key=?, temperature=?, updated_at=? WHERE id=?",
            (provider, base_url, model, api_key, temperature, _now(),
             target["id"]),
        )
        if active is None:
            _put(conn, "llm.active_profile", str(target["id"]))
    else:
        now = _now()
        cur = conn.execute(
            "INSERT INTO llm_profile (name, provider, base_url, model,"
            " api_key, temperature, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            ("默认配置", provider, base_url, model, api_key, temperature,
             now, now),
        )
        _put(conn, "llm.active_profile", str(cur.lastrowid))
        _put(conn, "llm.profiles_initialized", "1")
    return {"provider": provider, "base_url": base_url, "model": model}


def save_asr(conn, data: dict) -> dict:
    backend = str(data.get("backend", "funasr")).strip()
    if backend not in {"funasr", "mock"}:
        raise ValueError("ASR 后端只支持 funasr / mock")
    model_dir = str(data.get("model_dir", "")).strip()
    device = str(data.get("device", "cuda:0")).strip() or "cuda:0"
    try:
        threshold = float(data.get("speaker_threshold", 0.75))
        max_duration = int(data.get("max_duration_min", MAX_DURATION_DEFAULT_MIN))
    except (TypeError, ValueError) as exc:
        raise ValueError("说话人阈值或最长时长格式不正确") from exc
    if not 0 <= threshold <= 1:
        raise ValueError("说话人阈值必须在 0 到 1 之间")
    if max_duration < 0:
        raise ValueError("最长时长不能为负数（0 表示不限制）")
    if not model_dir:
        raise ValueError("模型目录不能为空")
    if backend == "funasr" and not Path(model_dir).exists():
        raise ValueError(f"模型目录不存在：{model_dir}")
    _put(conn, "asr.backend", backend)
    _put(conn, "asr.model_dir", model_dir)
    _put(conn, "asr.device", device)
    _put(conn, "asr.speaker_threshold", str(threshold))
    _put(conn, "asr.max_duration_min", str(max_duration))
    return {"backend": backend, "device": device}


RELATION_MODES = {"off", "basic", "tracking", "smart", "custom"}


def relation_settings(conn) -> dict:
    """跨会议关联配置：模式决定本地规则、待办闭环或综合分析。"""
    raw = _raw(conn)
    enabled = raw.get("relations.enabled", "1") not in {"0", "false", "False"}
    mode = raw.get("relations.mode", "")
    if mode not in RELATION_MODES:
        mode = "basic" if enabled else "off"
    if mode == "off":
        enabled = False
    return {
        "enabled": enabled,
        "mode": mode,
        "window_days": int(raw.get("relations.window_days", "180")),
        "max_previous": int(raw.get("relations.max_previous", "10")),
        "topic_threshold": float(raw.get("relations.topic_threshold", "0.6")),
        "task_threshold": float(raw.get("relations.task_threshold", "0.5")),
        "hint": raw.get("relations.hint", ""),
        "analysis_prompt": raw.get("relations.analysis_prompt", ""),
    }


def save_relations(conn, data: dict) -> dict:
    mode = str(data.get("mode") or "").strip()
    if mode not in RELATION_MODES:
        mode = "basic" if data.get("enabled", True) else "off"
    enabled = bool(data.get("enabled", True)) and mode != "off"
    if not enabled:
        mode = "off"
    try:
        window_days = int(data.get("window_days", 180))
        max_previous = int(data.get("max_previous", 10))
        topic_threshold = float(data.get("topic_threshold", 0.6))
        task_threshold = float(data.get("task_threshold", 0.5))
    except (TypeError, ValueError) as exc:
        raise ValueError("关联设置必须是数字") from exc
    if not 0 <= window_days <= 3650:
        raise ValueError("回看天数必须在 0 到 3650 之间（0 表示不限）")
    if not 1 <= max_previous <= 50:
        raise ValueError("关联会议数必须在 1 到 50 之间")
    for label, value in (("议题阈值", topic_threshold), ("待办阈值", task_threshold)):
        if not 0 <= value <= 1:
            raise ValueError(f"{label}必须在 0 到 1 之间")
    hint = str(data.get("hint", "")).strip()
    if len(hint) > 2000:
        raise ValueError("关联提示词不能超过 2000 个字符")
    analysis_prompt = str(data.get("analysis_prompt", "")).strip()
    if len(analysis_prompt) > 3000:
        raise ValueError("大模型分析要求不能超过 3000 个字符")
    _put(conn, "relations.enabled", "1" if enabled else "0")
    _put(conn, "relations.mode", mode)
    _put(conn, "relations.window_days", str(window_days))
    _put(conn, "relations.max_previous", str(max_previous))
    _put(conn, "relations.topic_threshold", str(topic_threshold))
    _put(conn, "relations.task_threshold", str(task_threshold))
    _put(conn, "relations.hint", hint)
    _put(conn, "relations.analysis_prompt", analysis_prompt)
    return relation_settings(conn)


def list_templates(conn) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM minute_template ORDER BY sort_order, key").fetchall()
    return [_template_dict(row) for row in rows]


def _section_token(raw, custom_keys: set[str]) -> str:
    token = str(raw or "").strip()
    if token in SECTION_KEYS:
        return token
    if token.startswith(CUSTOM_PREFIX):
        key = token[len(CUSTOM_PREFIX):]
        if key in custom_keys:
            return token
    return ""


def _layout_tokens(raw_sections, custom_sections,
                   append_custom: bool) -> list[str]:
    """整理统一布局；旧模板没有布局记录时，自定义模块默认追加在固定模块之后。"""
    custom_keys = [str(section.get("key") or "")
                   for section in custom_sections]
    result: list[str] = []
    for raw in raw_sections or []:
        token = _section_token(raw, set(custom_keys))
        if token and token not in result:
            result.append(token)
    if append_custom and not any(
            token.startswith(CUSTOM_PREFIX) for token in result):
        for key in custom_keys:
            token = CUSTOM_PREFIX + key
            if key and token not in result:
                result.append(token)
    return result


def _template_dict(row) -> dict:
    custom_sections = json.loads(row["custom_sections"] or "[]")
    raw_layout = str(row["layout"] or "").strip()
    if raw_layout:
        try:
            layout = json.loads(raw_layout)
        except (TypeError, ValueError):
            layout = None
        sections = _layout_tokens(
            layout if layout is not None else json.loads(row["sections"]),
            custom_sections, append_custom=layout is None)
    else:
        sections = _layout_tokens(
            json.loads(row["sections"]), custom_sections, append_custom=True)
    return {
        "key": row["key"],
        "name": row["name"],
        "description": row["description"],
        "scene": row["scene"],
        "sections": sections,
        "custom_sections": custom_sections,
        "hint": row["hint"],
        "builtin": bool(row["builtin"]),
        "sort_order": row["sort_order"],
    }


def default_template_key(conn) -> str:
    row = conn.execute(
        "SELECT key FROM minute_template ORDER BY sort_order, key LIMIT 1"
    ).fetchone()
    return row["key"] if row else "standard"


def get_template(conn, key: str) -> dict:
    row = None
    if key:
        row = conn.execute("SELECT * FROM minute_template WHERE key=?",
                           (key,)).fetchone()
    if row is None:
        row = conn.execute(
            "SELECT * FROM minute_template ORDER BY sort_order, key LIMIT 1"
        ).fetchone()
    if row is None:
        return {"key": "standard", "name": "常规会议", "hint": "",
                "description": "", "scene": "常规", "custom_sections": [],
                "sections": list(SECTION_KEYS), "sort_order": 0}
    return _template_dict(row)


def _clean_custom_sections(raw) -> list[dict]:
    if raw is None:
        raw = []
    if not isinstance(raw, list):
        raise ValueError("自定义模块必须是数组")
    if len(raw) > 8:
        raise ValueError("自定义模块最多 8 个")
    result = []
    seen = set()
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("自定义模块格式不正确")
        key = str(item.get("key", "")).strip()
        title = str(item.get("title", "")).strip()
        instruction = str(item.get("instruction", "")).strip()
        if not TEMPLATE_KEY.fullmatch(key):
            raise ValueError("自定义模块标识只能使用小写字母、数字、下划线和减号")
        if not title:
            raise ValueError("自定义模块标题不能为空")
        if key in seen:
            raise ValueError(f"自定义模块标识重复：{key}")
        seen.add(key)
        result.append({"key": key, "title": title,
                       "instruction": instruction})
    return result


def save_template(conn, data: dict) -> dict:
    key = str(data.get("key", "")).strip()
    name = str(data.get("name", "")).strip()
    hint = str(data.get("hint", "")).strip()
    description = str(data.get("description", "")).strip()
    scene = str(data.get("scene", "")).strip() or "常规"
    custom_sections = _clean_custom_sections(data.get("custom_sections"))
    custom_keys = {section["key"] for section in custom_sections}
    sections: list[str] = []
    for raw in data.get("sections", []):
        token = _section_token(raw, custom_keys)
        if token and token not in sections:
            sections.append(token)
    explicit_layout = bool(data.get("layout_mode"))
    if not explicit_layout and not any(
            token.startswith(CUSTOM_PREFIX) for token in sections):
        # 兼容旧客户端：只提交固定模块时，自定义模块仍默认展示。
        for section in custom_sections:
            token = CUSTOM_PREFIX + section["key"]
            if token not in sections:
                sections.append(token)
    if not TEMPLATE_KEY.fullmatch(key):
        raise ValueError("模板标识只能使用小写字母、数字、下划线和减号")
    if not name:
        raise ValueError("模板名称不能为空")
    if not sections:
        raise ValueError("至少选择一个展示模块")
    row = conn.execute("SELECT builtin FROM minute_template WHERE key=?",
                       (key,)).fetchone()
    if row and row["builtin"]:
        conn.execute(
            "UPDATE minute_template SET name=?, sections=?, layout=?, hint=?,"
            " description=?, scene=?, custom_sections=?, updated_at=?"
            " WHERE key=?",
            (name, json.dumps(sections), json.dumps(sections), hint,
             description, scene,
             json.dumps(custom_sections, ensure_ascii=False), _now(), key),
        )
    else:
        conn.execute(
            "INSERT INTO minute_template (key, name, sections, layout, hint,"
            " builtin, description, scene, custom_sections, sort_order,"
            " updated_at) VALUES (?,?,?,?,?,0,?,?,?,"
            " COALESCE((SELECT MAX(sort_order)+10 FROM minute_template),100),?)"
            " ON CONFLICT(key) DO UPDATE SET name=excluded.name,"
            " sections=excluded.sections, layout=excluded.layout,"
            " hint=excluded.hint,"
            " description=excluded.description, scene=excluded.scene,"
            " custom_sections=excluded.custom_sections,"
            " updated_at=excluded.updated_at",
            (key, name, json.dumps(sections), json.dumps(sections),
             hint, description, scene,
             json.dumps(custom_sections, ensure_ascii=False), _now()),
        )
    return get_template(conn, key)


def move_template(conn, key: str, direction: str) -> list[dict]:
    if direction not in {"up", "down"}:
        raise ValueError("排序方向只支持 up / down")
    rows = conn.execute(
        "SELECT key FROM minute_template ORDER BY sort_order, key").fetchall()
    keys = [row["key"] for row in rows]
    if key not in keys:
        raise ValueError("模板不存在")
    index = keys.index(key)
    target = index - 1 if direction == "up" else index + 1
    if target < 0 or target >= len(keys):
        return list_templates(conn)
    keys[index], keys[target] = keys[target], keys[index]
    conn.execute("BEGIN")
    try:
        for position, item_key in enumerate(keys, start=1):
            conn.execute(
                "UPDATE minute_template SET sort_order=?, updated_at=?"
                " WHERE key=?",
                (position * 10, _now(), item_key),
            )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return list_templates(conn)


def delete_template(conn, key: str) -> None:
    row = conn.execute("SELECT builtin FROM minute_template WHERE key=?",
                       (key,)).fetchone()
    if row is None:
        raise ValueError("模板不存在")
    if row["builtin"]:
        raise ValueError("内置模板不能删除")
    used = conn.execute("SELECT COUNT(*) AS n FROM meeting WHERE template_key=?",
                        (key,)).fetchone()["n"]
    if used:
        raise ValueError(f"仍有 {used} 场会议使用该模板，不能删除")
    conn.execute("DELETE FROM minute_template WHERE key=?", (key,))
