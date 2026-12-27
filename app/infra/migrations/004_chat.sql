-- 行程助理的對話。tools 保存當時查到的資料，重新整理後仍看得到依據
CREATE TABLE chat_messages (
  id bigserial PRIMARY KEY, user_id text NOT NULL, trip_id bigint NOT NULL REFERENCES trips ON DELETE CASCADE,
  role text NOT NULL CHECK (role IN ('user','assistant')), content text NOT NULL, tools jsonb,
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX chat_by_trip ON chat_messages (trip_id, id DESC);
CREATE INDEX chat_created ON chat_messages (created_at);
