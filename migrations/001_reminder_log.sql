-- US-01: unified reminder audit + duplicate guard (doctor and lab visits).
-- Apply to staging first. Safe to re-run.
CREATE TABLE IF NOT EXISTS reminder_log (
    reminder_id     uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    visit_type      text NOT NULL CHECK (visit_type IN ('DOCTOR', 'LAB')),
    visit_id        text NOT NULL,            -- appointment_id or lab booking id
    stage           text NOT NULL,            -- D1 | H2 | H1 | M30
    patient_id      text NOT NULL,
    hospital_id     text NOT NULL DEFAULT '',
    to_phone        text NOT NULL DEFAULT '',
    template_name   text NOT NULL,
    template_lang   text NOT NULL,
    params          jsonb NOT NULL DEFAULT '[]'::jsonb,
    status          text NOT NULL CHECK (status IN
                      ('PENDING','SENT','DELIVERED','READ','FAILED','SKIPPED')),
    wa_message_id   text,                     -- wamid; matches Meta status webhooks
    error_code      text,
    error_message   text,
    retryable       boolean NOT NULL DEFAULT false,
    attempts        int NOT NULL DEFAULT 0,
    scheduled_for   timestamptz NOT NULL,     -- visit start time
    sent_at         timestamptz,
    delivered_at    timestamptz,
    read_at         timestamptz,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now(),
    UNIQUE (visit_type, visit_id, stage)      -- the duplicate guard
);
CREATE INDEX IF NOT EXISTS reminder_log_wamid_idx  ON reminder_log (wa_message_id);
CREATE INDEX IF NOT EXISTS reminder_log_status_idx ON reminder_log (status, scheduled_for);

-- Daily report for pilot hospitals.
CREATE OR REPLACE VIEW reminder_daily_report AS
SELECT (created_at AT TIME ZONE 'Asia/Kolkata')::date AS day,
       hospital_id, visit_type, stage, status, count(*) AS total
FROM reminder_log
GROUP BY 1, 2, 3, 4, 5;
