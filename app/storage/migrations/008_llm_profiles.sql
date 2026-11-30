-- 多套大模型调用配置：可保存在线/本地接口并快速切换

CREATE TABLE IF NOT EXISTS llm_profile (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL,
    provider    TEXT NOT NULL DEFAULT 'openai',
    base_url    TEXT NOT NULL DEFAULT '',
    model       TEXT NOT NULL DEFAULT '',
    api_key     TEXT NOT NULL DEFAULT '',
    temperature REAL NOT NULL DEFAULT 0.1,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_llm_profile_updated ON llm_profile(updated_at);
