-- A job can end REVIEW more than once. Each time is a new "round" of questions, so a reply to an
-- older ❓ message can be told apart from an answer to the current one (task 07).
ALTER TABLE jobs ADD COLUMN review_round INTEGER NOT NULL DEFAULT 0;
ALTER TABLE tg_messages ADD COLUMN round INTEGER NOT NULL DEFAULT 0;
