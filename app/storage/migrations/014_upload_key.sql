-- 上传幂等：客户端为每条录音生成稳定的 client_key。
-- 重试、切换内网/外网线路重传时复用同一条会议记录，避免生成重复会议。

CREATE TABLE IF NOT EXISTS upload_key (
    client_key TEXT PRIMARY KEY,
    uid        TEXT NOT NULL,
    created_at TEXT NOT NULL
);
