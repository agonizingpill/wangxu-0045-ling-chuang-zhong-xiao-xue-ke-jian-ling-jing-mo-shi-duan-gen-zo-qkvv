-- Offline hearing sheets (离线听证单) synced back from the field: watch
-- times + bell conditions only, reconciled to the canonical bell slots with
-- the same watch's clock corrections and the same day-type history order.

-- Historical late-ring tendency of a slot (seconds after the scheduled time
-- at which its late rings typically land), derived from same-day-type history;
-- NULL when the slot has no late-ring record.  This is the timing half of the
-- "同日型历史响铃次序" clue used by the reconciliation engine.
ALTER TABLE bell_slots ADD COLUMN IF NOT EXISTS late_delay_seconds integer
    CHECK (late_delay_seconds IS NULL OR late_delay_seconds BETWEEN 1 AND 3600);

CREATE TABLE offline_sheets (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    day_code text NOT NULL REFERENCES bell_days(code),
    watch_ref text NOT NULL,
    sheet_ref text NOT NULL UNIQUE,
    status text NOT NULL DEFAULT 'imported'
        CHECK (status IN ('imported', 'reconciled', 'partially_signed', 'finalized')),
    received_at timestamptz NOT NULL DEFAULT now(),
    imported_by text NOT NULL REFERENCES users(username),
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX offline_sheets_day ON offline_sheets(day_code, id DESC);

-- Calibration records (校时记录) for the sheet's watch.  revision orders the
-- knowledge arrivals: a row with a larger revision is the late-arriving
-- correction that triggers recomputation of unsigned attributions.
CREATE TABLE watch_clock_corrections (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    sheet_id bigint REFERENCES offline_sheets(id) ON DELETE CASCADE,
    day_code text NOT NULL REFERENCES bell_days(code),
    watch_ref text NOT NULL,
    correction_ref text NOT NULL UNIQUE,
    revision integer NOT NULL CHECK (revision >= 1),
    offset_seconds integer NOT NULL CHECK (offset_seconds BETWEEN -43200 AND 43200),
    -- Seconds-of-day watch reading from which this calibration governs;
    -- NULL means the correction is watch-wide for the whole sheet.
    applies_from_watch integer CHECK (applies_from_watch IS NULL
        OR applies_from_watch BETWEEN 0 AND 86399),
    arrived_at timestamptz NOT NULL DEFAULT now(),
    note text NOT NULL DEFAULT '',
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE(watch_ref, revision)
);
CREATE INDEX watch_corrections_watch ON watch_clock_corrections(watch_ref, revision);

CREATE TABLE offline_hearings (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    sheet_id bigint NOT NULL REFERENCES offline_sheets(id) ON DELETE CASCADE,
    hid text NOT NULL,
    seq integer NOT NULL CHECK (seq >= 0),
    watch_second integer NOT NULL CHECK (watch_second BETWEEN 0 AND 86399),
    condition text NOT NULL CHECK (condition IN ('ring', 'late', 'quiet')),
    raw_condition text NOT NULL DEFAULT '',
    note text NOT NULL DEFAULT '',
    UNIQUE(sheet_id, hid),
    UNIQUE(sheet_id, seq)
);
CREATE INDEX offline_hearings_sheet_order ON offline_hearings(sheet_id, seq);

-- One attribution per sheet row.  A signed row is frozen to its slot and also
-- promoted into bell_observations so it enters the day monitor.  Suggested /
-- pending rows are recomputed whenever a later correction revision arrives.
CREATE TABLE offline_attributions (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    sheet_id bigint NOT NULL REFERENCES offline_sheets(id) ON DELETE CASCADE,
    hearing_id bigint NOT NULL UNIQUE REFERENCES offline_hearings(id) ON DELETE CASCADE,
    slot text,
    slot_index integer,
    status text NOT NULL CHECK (status IN ('suggested', 'pending', 'signed')),
    confidence numeric(5,3) NOT NULL DEFAULT 0,
    clue_conflict boolean NOT NULL DEFAULT false,
    time_ambiguous boolean NOT NULL DEFAULT false,
    forced_by_order boolean NOT NULL DEFAULT false,
    reasons jsonb NOT NULL DEFAULT '[]'::jsonb,
    candidates jsonb NOT NULL DEFAULT '[]'::jsonb,
    result_version integer NOT NULL DEFAULT 1,
    signed_by text REFERENCES users(username),
    signed_at timestamptz,
    observation_id bigint REFERENCES bell_observations(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX offline_attributions_sheet ON offline_attributions(sheet_id);
CREATE INDEX offline_attributions_slot ON offline_attributions(sheet_id, slot);

-- Every reconciliation run (initial, post-sign, post late-correction) keeps
-- the full plan and the unsigned-only diff for audit and API comparison.
CREATE TABLE offline_attribution_runs (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    sheet_id bigint NOT NULL REFERENCES offline_sheets(id) ON DELETE CASCADE,
    correction_revision integer NOT NULL DEFAULT 1,
    kind text NOT NULL CHECK (kind IN ('initial', 'recompute', 'sign')),
    result jsonb NOT NULL,
    diff jsonb NOT NULL DEFAULT '[]'::jsonb,
    created_by text REFERENCES users(username),
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX offline_runs_sheet ON offline_attribution_runs(sheet_id, id DESC);
