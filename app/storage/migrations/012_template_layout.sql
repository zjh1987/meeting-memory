-- 纪要模板统一布局：固定模块与自定义模块共用同一顺序数组
ALTER TABLE minute_template ADD COLUMN layout TEXT NOT NULL DEFAULT '';
