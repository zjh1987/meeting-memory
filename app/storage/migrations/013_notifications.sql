-- 纪要完成通知：账号联系方式、通知偏好与发送队列

ALTER TABLE app_user ADD COLUMN email TEXT NOT NULL DEFAULT '';
ALTER TABLE app_user ADD COLUMN wecom_userid TEXT NOT NULL DEFAULT '';
ALTER TABLE app_user ADD COLUMN notify_channels TEXT NOT NULL DEFAULT 'email,wecom';
ALTER TABLE app_user ADD COLUMN notify_enabled INTEGER NOT NULL DEFAULT 1;

CREATE TABLE IF NOT EXISTS notification_outbox (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL REFERENCES app_user(id) ON DELETE CASCADE,
    meeting_id INTEGER NOT NULL REFERENCES meeting(id) ON DELETE CASCADE,
    channel    TEXT NOT NULL,
    status     TEXT NOT NULL DEFAULT 'pending',
    attempts   INTEGER NOT NULL DEFAULT 0,
    next_at    TEXT NOT NULL,
    created_at TEXT NOT NULL,
    sent_at    TEXT,
    error      TEXT,
    UNIQUE(user_id, meeting_id, channel)
);

CREATE INDEX IF NOT EXISTS idx_notification_due
    ON notification_outbox(status, next_at);
CREATE INDEX IF NOT EXISTS idx_notification_meeting
    ON notification_outbox(meeting_id);
