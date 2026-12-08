-- Failed emails waiting to be retried (Pedni email safety net)
CREATE TABLE IF NOT EXISTS email_outbox (
    id           SERIAL PRIMARY KEY,
    to_email     VARCHAR(255) NOT NULL,
    subject      TEXT NOT NULL,
    body         TEXT NOT NULL,
    is_html      INTEGER NOT NULL DEFAULT 1,
    attachments  TEXT NOT NULL DEFAULT '[]',
    attempts     INTEGER NOT NULL DEFAULT 1,
    status       VARCHAR(20) NOT NULL DEFAULT 'retrying',
    last_error   TEXT,
    created_at   TIMESTAMP NOT NULL DEFAULT now(),
    next_try_at  TIMESTAMP NOT NULL DEFAULT now(),
    sent_at      TIMESTAMP
);
CREATE INDEX IF NOT EXISTS email_outbox_due ON email_outbox (status, next_try_at);
