-- 声纹库：登记常用发言人的声音样本，转写后自动把“说话人N”映射为姓名

CREATE TABLE IF NOT EXISTS speaker_profile (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    name         TEXT NOT NULL UNIQUE,
    embedding    BLOB,
    sample_count INTEGER NOT NULL DEFAULT 0,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS speaker_sample (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    profile_id     INTEGER NOT NULL REFERENCES speaker_profile(id) ON DELETE CASCADE,
    audio_filename TEXT NOT NULL,
    duration_sec   REAL NOT NULL DEFAULT 0,
    embedding      BLOB NOT NULL,
    created_at     TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_speaker_sample_profile
    ON speaker_sample(profile_id);
