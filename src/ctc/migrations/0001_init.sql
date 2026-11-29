-- CTC schema v1 (docs/architecture.md §8). Never edit after release: add 0002_….sql instead.
-- Times are INTEGER Unix seconds (UTC).

CREATE TABLE chains (
  id          INTEGER PRIMARY KEY,
  project     TEXT    NOT NULL,
  command     TEXT    NOT NULL,                 -- original text, e.g. "run nba 8-10"
  status      TEXT    NOT NULL DEFAULT 'ACTIVE'
              CHECK (status IN ('ACTIVE','PAUSED','DONE','CANCELLED')),
  created_at  INTEGER NOT NULL,
  updated_at  INTEGER NOT NULL
);

CREATE TABLE jobs (
  id               INTEGER PRIMARY KEY,
  chain_id         INTEGER NOT NULL REFERENCES chains(id),
  position         INTEGER NOT NULL,            -- order inside the chain, from 0
  project          TEXT    NOT NULL,
  task_no          TEXT    NOT NULL,            -- as in the task table, e.g. "08"
  task_title       TEXT,
  model            TEXT    NOT NULL,            -- alias passed to --model
  effort           TEXT    NOT NULL,
  prompt           TEXT    NOT NULL,            -- first-launch prompt, e.g. "run task 08"
  status           TEXT    NOT NULL DEFAULT 'QUEUED'
                   CHECK (status IN ('QUEUED','RUNNING','DONE','REVIEW','BLOCKED','FAILED',
                                     'RETRY_WAIT','LIMIT_WAIT','INTERRUPTED','CANCELLED')),
  session_id       TEXT    NOT NULL UNIQUE,     -- uuid4, chosen at enqueue
  session_started  INTEGER NOT NULL DEFAULT 0,  -- 1 after the first system/init line
  next_prompt      TEXT,                        -- resume prompt for the next launch (NULL = first launch)
  attempts         INTEGER NOT NULL DEFAULT 0,  -- transient retries used
  not_before       INTEGER,                     -- due time for RETRY_WAIT / LIMIT_WAIT
  pid              INTEGER,                     -- process group id while RUNNING
  reason           TEXT,                        -- short, redacted: why FAILED/BLOCKED/waiting/cancelled
  cancel_reason    TEXT CHECK (cancel_reason IN ('cancelled','cleared','skipped')),
  result_json      TEXT,                        -- validated structured output
  summary          TEXT,
  commit_hash      TEXT,
  tests            TEXT,
  num_turns        INTEGER,
  duration_ms      INTEGER,                     -- sum over launches
  cost_usd         REAL,                        -- notional, sum over launches
  created_at       INTEGER NOT NULL,
  started_at       INTEGER,                     -- first launch
  finished_at      INTEGER,                     -- entered a terminal or owner-waiting state
  updated_at       INTEGER NOT NULL,
  UNIQUE (chain_id, position)
);
CREATE INDEX jobs_status ON jobs(status);
CREATE INDEX jobs_project_task ON jobs(project, task_no);
CREATE UNIQUE INDEX jobs_one_running ON jobs(status) WHERE status = 'RUNNING';

CREATE TABLE answers (
  id           INTEGER PRIMARY KEY,
  job_id       INTEGER NOT NULL REFERENCES jobs(id),
  question_no  INTEGER NOT NULL,                -- 1-based, as shown in Telegram
  text         TEXT    NOT NULL,
  created_at   INTEGER NOT NULL,
  consumed_at  INTEGER                          -- set when sent in a resume prompt
);
-- One pending answer per question; answering again replaces it (UPSERT on this index).
CREATE UNIQUE INDEX answers_pending ON answers(job_id, question_no) WHERE consumed_at IS NULL;

CREATE TABLE events (                           -- append-only audit log
  id       INTEGER PRIMARY KEY,
  ts       INTEGER NOT NULL,
  job_id   INTEGER REFERENCES jobs(id),
  chain_id INTEGER REFERENCES chains(id),
  kind     TEXT    NOT NULL,                    -- state_change, launch, exit, rate_limit, denial, command, notify
  data     TEXT                                 -- JSON, redacted
);
CREATE INDEX events_job ON events(job_id, ts);

CREATE TABLE tg_messages (                      -- maps bot messages to jobs, for "reply to answer"
  message_id INTEGER PRIMARY KEY,
  job_id     INTEGER NOT NULL REFERENCES jobs(id),
  kind       TEXT    NOT NULL,                  -- start, done, review, blocked, retry, limit
  created_at INTEGER NOT NULL
);

CREATE TABLE kv (                               -- small global state
  key   TEXT PRIMARY KEY,                       -- worker_hold, limit_pause_until, rate_limit, digest
  value TEXT NOT NULL                           -- JSON
);
