-- 雨槽盲验：同一瓦版的几条落点曲线，在实测落点封存后盲算、统一揭晓比对
CREATE TABLE blind_sessions (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    code text NOT NULL UNIQUE,
    tile_id bigint NOT NULL REFERENCES tile_profiles(id),
    status text NOT NULL DEFAULT 'collecting'
        CHECK (status IN ('collecting', 'sealed', 'revealed')),
    calibration_ids jsonb NOT NULL DEFAULT '[]'::jsonb,
    cutoff_trial_id bigint REFERENCES rain_trials(id),
    sealed_at timestamptz,
    revealed_at timestamptz,
    created_by bigint NOT NULL REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK ((status <> 'collecting') = (cutoff_trial_id IS NOT NULL AND sealed_at IS NOT NULL)),
    CHECK ((status = 'revealed') = (revealed_at IS NOT NULL))
);
-- 同瓦版同时只允许一场未揭晓的盲验：同场只开一次盲验
CREATE UNIQUE INDEX one_open_blind_session_per_tile
    ON blind_sessions (tile_id) WHERE status IN ('collecting', 'sealed');

CREATE TABLE blind_conditions (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    session_id bigint NOT NULL REFERENCES blind_sessions(id) ON DELETE CASCADE,
    trial_id bigint NOT NULL REFERENCES rain_trials(id),
    in_session boolean NOT NULL,
    slope_deg double precision NOT NULL,
    rain_mm_h double precision NOT NULL,
    crosswind_m_s double precision NOT NULL,
    actual_landing_mm double precision,
    UNIQUE (session_id, trial_id)
);
CREATE INDEX blind_conditions_session ON blind_conditions (session_id, id);

CREATE TABLE blind_predictions (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    condition_id bigint NOT NULL REFERENCES blind_conditions(id) ON DELETE CASCADE,
    calibration_id bigint NOT NULL REFERENCES tile_calibrations(id),
    predicted_landing_mm double precision,
    error_reason text,
    submitted_by bigint NOT NULL REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (condition_id, calibration_id),
    CHECK ((predicted_landing_mm IS NULL) = (error_reason IS NOT NULL))
);
CREATE INDEX blind_predictions_calibration ON blind_predictions (calibration_id);
