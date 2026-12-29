-- 較早對話的滾動摘要。upto 之前的訊息已併入摘要，不再逐句帶給模型
CREATE TABLE chat_summaries (
  trip_id bigint NOT NULL REFERENCES trips ON DELETE CASCADE, user_id text NOT NULL,
  upto bigint NOT NULL, content text NOT NULL, updated_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (trip_id, user_id)
);
CREATE INDEX summary_updated ON chat_summaries (updated_at);

-- 使用者說過的習慣與限制。trip_id 為空代表每趟行程都適用；quote 是原話，讓使用者看得到依據
CREATE TABLE memories (
  id bigserial PRIMARY KEY, user_id text NOT NULL, trip_id bigint REFERENCES trips ON DELETE CASCADE,
  kind text NOT NULL, content text NOT NULL, quote text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE NULLS NOT DISTINCT (user_id, trip_id, content)
);
