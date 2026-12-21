-- Validation of the mobile app's legal texts (terms of use, privacy policy, consent to data processing).
-- Created by create_all at API start; this file is for manual / review purposes.
CREATE TABLE IF NOT EXISTS legal_acceptances (
    id           VARCHAR PRIMARY KEY,
    device_id    VARCHAR NOT NULL,
    user_id      VARCHAR REFERENCES users(id) ON DELETE SET NULL,
    document     VARCHAR NOT NULL,
    version      VARCHAR NOT NULL,
    language     VARCHAR NOT NULL,
    accepted_at  TIMESTAMP NOT NULL,
    received_at  TIMESTAMP NOT NULL,
    withdrawn_at TIMESTAMP,
    app_version  VARCHAR,
    platform     VARCHAR,
    os_version   VARCHAR,
    device_model VARCHAR
);
CREATE INDEX IF NOT EXISTS ix_legal_acceptances_device_id ON legal_acceptances (device_id);
CREATE INDEX IF NOT EXISTS ix_legal_acceptances_user_id ON legal_acceptances (user_id);
CREATE INDEX IF NOT EXISTS ix_legal_acceptances_accepted_at ON legal_acceptances (accepted_at);
