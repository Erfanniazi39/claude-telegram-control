-- Task 08: retries, restart recovery and messages queued while Telegram is unreachable.

-- Timeouts retried so far (a timeout is retried once, then the job fails).
ALTER TABLE jobs ADD COLUMN timeouts INTEGER NOT NULL DEFAULT 0;
-- Restarts in a row that found this job RUNNING; reset whenever a launch ends normally.
ALTER TABLE jobs ADD COLUMN restarts INTEGER NOT NULL DEFAULT 0;

-- Outgoing Telegram messages that could not be sent (network down), oldest first.
-- Text is stored already redacted. `job_id` + `round` mark a ❓ message, so a reply to it can be
-- mapped to the job once it is delivered.
CREATE TABLE outbox (
  id          INTEGER PRIMARY KEY,
  created_at  INTEGER NOT NULL,
  text        TEXT    NOT NULL,
  job_id      INTEGER REFERENCES jobs(id),
  round       INTEGER
);
