-- 同一行程同時只能有一筆訂位在進行，由資料庫保證
CREATE UNIQUE INDEX one_booking_per_trip ON cases (trip_id) WHERE status = 'executing';
ALTER TABLE cases ADD COLUMN otel text, ADD COLUMN checked_at timestamptz;
ALTER TABLE jobs ADD COLUMN trace text;                       -- W3C traceparent，讓追蹤跨越佇列
CREATE INDEX cases_by_user ON cases (user_id, id DESC);
CREATE INDEX trips_by_user ON trips (user_id, id DESC);
CREATE INDEX jobs_finished ON jobs (done_at) WHERE status = 'done';
CREATE INDEX events_received ON flight_events (received_at);
ALTER TABLE markets ADD COLUMN created_at timestamptz NOT NULL DEFAULT now();

-- 真實報價（Duffel）：同一個報價只屬於一個案件
ALTER TABLE flights ADD COLUMN offer_id text, ADD COLUMN offer_expires timestamptz;
ALTER TABLE airline_orders ADD COLUMN ref text;               -- 航空公司的訂單編號
ALTER TABLE airline_orders DROP CONSTRAINT airline_orders_status_check;
ALTER TABLE airline_orders ADD CONSTRAINT airline_orders_status_check
  CHECK (status IN ('pending','unknown','confirmed','rejected','cancelled'));

CREATE TABLE accounts (
  user_id text PRIMARY KEY, email text UNIQUE,
  not_before timestamptz,                                     -- 早於這個時間簽發的權杖全部失效
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE contacts (                                       -- 只存驗證過的收件地址
  user_id text NOT NULL, channel text NOT NULL CHECK (channel IN ('email','line')), address text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (user_id, channel)
);
CREATE TABLE verifications (
  id text PRIMARY KEY, purpose text NOT NULL CHECK (purpose IN ('login','email','line')), user_id text, address text,
  code_hash text NOT NULL, tries int NOT NULL DEFAULT 0, used boolean NOT NULL DEFAULT false,
  expires_at timestamptz NOT NULL
);
CREATE INDEX verifications_code ON verifications (code_hash) WHERE purpose = 'line' AND NOT used;
CREATE TABLE notifications (
  id bigserial PRIMARY KEY, user_id text NOT NULL, case_id bigint, kind text NOT NULL, channel text NOT NULL,
  address text NOT NULL, title text NOT NULL, body text NOT NULL,
  dedupe text NOT NULL UNIQUE,                                -- 同一案件、同一種狀況、同一管道只通知一次
  status text NOT NULL DEFAULT 'queued' CHECK (status IN ('queued','sent','simulated','failed')),
  created_at timestamptz NOT NULL DEFAULT now(), sent_at timestamptz
);
CREATE INDEX notifications_by_user ON notifications (user_id, id DESC);
