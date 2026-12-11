-- 纪要人工编辑标记与跨会议智能分析结果
ALTER TABLE meeting ADD COLUMN relation_analysis TEXT;
ALTER TABLE meeting ADD COLUMN minutes_edited_at TEXT;
