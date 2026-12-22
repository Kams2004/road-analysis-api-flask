-- Paid access to the mobile app (app/modules/m16_billing). The API creates these tables at start-up
-- (create_all); this file is the same thing for a review or a manual run.
CREATE TABLE IF NOT EXISTS subscriptions (
    user_id     VARCHAR PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    paid_until  TIMESTAMP NOT NULL,
    plan        VARCHAR NOT NULL,
    updated_at  TIMESTAMP NOT NULL
);

CREATE TABLE IF NOT EXISTS payments (
    id            VARCHAR PRIMARY KEY,
    user_id       VARCHAR NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    plan          VARCHAR NOT NULL,
    days          INTEGER NOT NULL,
    amount        INTEGER NOT NULL,
    currency      VARCHAR NOT NULL,
    method        VARCHAR NOT NULL,
    simulated     BOOLEAN NOT NULL DEFAULT false,
    msisdn        VARCHAR NOT NULL,
    status        VARCHAR NOT NULL,
    reason        VARCHAR,
    provider_ref  VARCHAR,
    provider_txn  VARCHAR,
    provider_said VARCHAR,
    device_id     VARCHAR,
    app_version   VARCHAR,
    created_at    TIMESTAMP NOT NULL,
    checked_at    TIMESTAMP,
    paid_at       TIMESTAMP,
    period_start  TIMESTAMP,
    period_end    TIMESTAMP
);
CREATE INDEX IF NOT EXISTS ix_payments_user_created ON payments (user_id, created_at);
CREATE INDEX IF NOT EXISTS ix_payments_status_created ON payments (status, created_at);
