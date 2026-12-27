CREATE TABLE IF NOT EXISTS flights (                       -- 每段航班的最新判定結果
  id text PRIMARY KEY, code text NOT NULL, origin text NOT NULL, dest text NOT NULL,
  sched_dep text NOT NULL, sched_arr text NOT NULL,        -- 當地時間，含時差
  est_dep text NOT NULL, est_arr text NOT NULL, dep timestamptz NOT NULL,
  notified_dep text NOT NULL,                              -- 上次通知旅客時的起飛時間，避免小延誤累積卻沒人知道
  fare_diff int, bag_kg int,                               -- NULL 代表不知道
  seats_left int CHECK (seats_left >= 0),                  -- 最後一道防超賣
  status text NOT NULL DEFAULT 'scheduled' CHECK (status IN ('scheduled','delayed','cancelled')),
  conflict boolean NOT NULL DEFAULT false, source text NOT NULL DEFAULT 'sim',
  rev int NOT NULL DEFAULT 0,                              -- 狀態每變一次加一
  checked_at timestamptz,                                  -- 最後一次向來源確認（即使沒有變動）
  market text NOT NULL DEFAULT 'live'
);
CREATE INDEX IF NOT EXISTS flights_market ON flights (market, dep);

CREATE TABLE IF NOT EXISTS flight_obs (                    -- 每個來源對每班機的最新說法
  flight_id text NOT NULL REFERENCES flights ON DELETE CASCADE, source text NOT NULL,
  status text NOT NULL, est_dep text, est_arr text,
  observed_at timestamptz NOT NULL, received_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (flight_id, source)
);
CREATE TABLE IF NOT EXISTS flight_events (                 -- 收到的每個事件，含被拒絕的
  id text PRIMARY KEY, flight_id text NOT NULL, source text NOT NULL, status text NOT NULL,
  observed_at timestamptz NOT NULL, received_at timestamptz NOT NULL DEFAULT now(),
  outcome text NOT NULL                                    -- applied / stale / no_change / future
);

CREATE TABLE IF NOT EXISTS trips (
  id bigserial PRIMARY KEY, user_id text NOT NULL, doc jsonb NOT NULL, version int NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS trip_flights (                  -- 由航班反查行程，扇出用
  flight_id text NOT NULL, trip_id bigint NOT NULL REFERENCES trips ON DELETE CASCADE,
  PRIMARY KEY (flight_id, trip_id)
);

CREATE TABLE IF NOT EXISTS cases (
  id bigserial PRIMARY KEY, trip_id bigint NOT NULL REFERENCES trips, user_id text NOT NULL,
  flight_id text NOT NULL, rev int NOT NULL,
  status text NOT NULL DEFAULT 'planning' CHECK (status IN ('planning','awaiting_choice','executing','done',
    'no_option','expired','failed','superseded','resolved','needs_review')),
  round int NOT NULL DEFAULT 1, trip_version int, planner text, notice text,
  impact jsonb, options jsonb, excluded jsonb, chosen text, trace jsonb, messages jsonb,
  created_at timestamptz NOT NULL DEFAULT now(), options_at timestamptz, chosen_at timestamptz, done_at timestamptz,
  UNIQUE (trip_id, flight_id, rev)
);
-- 資料庫層保證：同一行程的同一班機，最多一個案件能讓使用者操作
CREATE UNIQUE INDEX IF NOT EXISTS one_open_case ON cases (trip_id, flight_id) WHERE status IN ('planning','awaiting_choice');

CREATE TABLE IF NOT EXISTS airline_orders (                -- 模擬航空公司那一側的訂單，key 為冪等鍵
  key text PRIMARY KEY, flight_id text NOT NULL, party int NOT NULL,
  status text NOT NULL CHECK (status IN ('confirmed','rejected','cancelled')), reason text,
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS markets (id text PRIMARY KEY, down boolean NOT NULL DEFAULT false);
CREATE TABLE IF NOT EXISTS audit (kind text NOT NULL, at timestamptz NOT NULL DEFAULT now());

CREATE TABLE IF NOT EXISTS jobs (
  id bigserial PRIMARY KEY, kind text NOT NULL, key text NOT NULL UNIQUE, payload jsonb NOT NULL,
  status text NOT NULL DEFAULT 'queued' CHECK (status IN ('queued','running','done','dead')),
  priority int NOT NULL DEFAULT 100, run_at timestamptz NOT NULL DEFAULT now(),
  attempts int NOT NULL DEFAULT 0,                         -- 同時當作 fencing token
  worker text, lease_until timestamptz, error text,
  created_at timestamptz NOT NULL DEFAULT now(), done_at timestamptz
);
CREATE INDEX IF NOT EXISTS jobs_ready ON jobs (priority, run_at) WHERE status = 'queued';
CREATE INDEX IF NOT EXISTS jobs_lease ON jobs (lease_until) WHERE status = 'running';

CREATE TABLE IF NOT EXISTS job_steps (                     -- 每一步的結果，續跑時直接取用
  job_id bigint NOT NULL REFERENCES jobs ON DELETE CASCADE, name text NOT NULL,
  result jsonb NOT NULL, attempt int NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (job_id, name)
);
