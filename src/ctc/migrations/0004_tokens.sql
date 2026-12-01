-- Task 15: what each job cost.

-- Tokens from the result lines' `usage`, summed over every launch. NULL = never reported.
ALTER TABLE jobs ADD COLUMN input_tokens INTEGER;
ALTER TABLE jobs ADD COLUMN output_tokens INTEGER;
ALTER TABLE jobs ADD COLUMN cache_creation_input_tokens INTEGER;
ALTER TABLE jobs ADD COLUMN cache_read_input_tokens INTEGER;
-- Usage window utilization (0..1): the first value the job saw, and the latest one.
ALTER TABLE jobs ADD COLUMN five_hour_start REAL;
ALTER TABLE jobs ADD COLUMN five_hour_end REAL;
ALTER TABLE jobs ADD COLUMN seven_day_start REAL;
ALTER TABLE jobs ADD COLUMN seven_day_end REAL;
