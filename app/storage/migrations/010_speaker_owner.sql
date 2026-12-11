-- 声纹库开放给普通用户登记：记录创建人，创建人本人或管理员可维护
ALTER TABLE speaker_profile ADD COLUMN created_by INTEGER;
