-- 方案先由規則引擎立即給出，AI 在背景排隊調整；這裡記錄調整完成的時間
ALTER TABLE cases ADD COLUMN refined_at timestamptz;
