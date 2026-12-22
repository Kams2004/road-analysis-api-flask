-- Free trial of the mobile app: the first day each phone and each account used it.
-- Created by create_all at API start; this file is for manual / review purposes.
CREATE TABLE IF NOT EXISTS app_trials (
    id            VARCHAR PRIMARY KEY,
    device_id     VARCHAR UNIQUE,
    user_id       VARCHAR UNIQUE REFERENCES users(id) ON DELETE CASCADE,
    first_seen_at TIMESTAMP NOT NULL,
    last_seen_at  TIMESTAMP NOT NULL,
    app_version   VARCHAR,
    extra_days    INTEGER NOT NULL DEFAULT 0,
    unlimited     BOOLEAN NOT NULL DEFAULT false,
    updated_by    VARCHAR
);
