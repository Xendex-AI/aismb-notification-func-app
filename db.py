"""Database access for the notification function app.

Reminder types:

1. Doctor + lab visit reminders (US-01):
   Data:  appointments + slots + patients + doctors / lab_query.sql
   Dedup + audit: reminder_log  UNIQUE (visit_type, visit_id, stage)

2. Follow-up reminders:
   Data:  followup_offers + patients + doctors
   Dedup: post_visit_reminder_records   (patient_id + encounter_id)
"""
import os
from datetime import datetime, timedelta, timezone

import psycopg2
import psycopg2.extras


def get_connection():
    return psycopg2.connect(
        host=os.getenv("DB_HOST", "localhost"),
        port=int(os.getenv("DB_PORT", 5432)),
        dbname=os.getenv("DB_NAME", "postgres"),
        user=os.getenv("DB_USER", "postgres"),
        password=os.getenv("DB_PASSWORD", ""),
    )


# ---------------------------------------------------------------------------
# Upcoming visits (doctor + lab) and the reminder_log audit / dedup table
# ---------------------------------------------------------------------------

# Upcoming SCHEDULED consultations (slot bookings use slots.start_time; TOKEN
# bookings have no slot, so they are anchored to a time on their appointment
# date and only receive the day-before D1 reminder). Duplicates are NOT filtered
# here: reminder_log's UNIQUE (visit_type, visit_id, stage) is the single guard.
_DOCTOR_QUERY = """
    WITH doctor_visits AS (
        SELECT
            a.appointment_id::text AS visit_id,
            a.patient_id::text     AS patient_id,
            a.hospital_id,
            a.department,
            a.booking_mode,
            a.token_number,
            a.token_type,
            CASE
                WHEN a.booking_mode = 'TOKEN' THEN
                    CASE
                        WHEN a.slot_time IS NOT NULL
                            THEN ((a.appointment_date + a.slot_time) AT TIME ZONE 'Asia/Kolkata')
                        WHEN ds.started_at IS NOT NULL
                             AND (ds.started_at AT TIME ZONE 'Asia/Kolkata')::date = a.appointment_date
                            THEN ds.started_at
                        ELSE ((a.appointment_date + TIME '09:00') AT TIME ZONE 'Asia/Kolkata')
                    END
                ELSE ((a.appointment_date + s.start_time) AT TIME ZONE 'Asia/Kolkata')
            END AS start_at,
            p.name                AS patient_name,
            d.name                AS doctor_name,
            h.name                AS facility_name,
            concat_ws(', ', NULLIF(h.address, ''), NULLIF(h.city, '')) AS facility_location,
            CASE
                WHEN p.relation_to_requester = 'self' THEN p.phone
                ELSE p.requested_by_phone
            END AS send_to_phone
        FROM appointments a
        LEFT JOIN slots s            ON s.slot_id = a.slot_id
        LEFT JOIN doctor_sessions ds ON ds.session_id = a.session_id
        JOIN patients p  ON p.patient_id  = a.patient_id
        JOIN doctors d   ON d.doctor_id   = a.doctor_id
                        AND d.hospital_id  = a.hospital_id
        JOIN hospitals h ON h.hospital_id = a.hospital_id
        WHERE a.status = 'SCHEDULED'
          AND a.appointment_type = 'DOCTOR'
    )
    SELECT * FROM doctor_visits
    WHERE start_at BETWEEN %(now)s AND %(now)s + %(horizon)s::interval
    ORDER BY start_at
"""

_LAB_QUERY_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lab_query.sql")
_LAB_NOT_CONFIGURED = "LAB_QUERY_NOT_CONFIGURED"


def _lab_query() -> str | None:
    """Lab SQL from lab_query.sql, or None while the marker is still present."""
    try:
        with open(_LAB_QUERY_FILE, encoding="utf-8") as fh:
            sql = fh.read()
    except OSError:
        return None
    if _LAB_NOT_CONFIGURED in sql:
        return None
    return sql


def _fetch(conn, sql: str, params: dict | None = None) -> list[dict]:
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(sql, params or {})
        rows = [dict(r) for r in cur.fetchall()]
    conn.commit()  # end the read transaction (no idle-in-transaction)
    return rows


def fetch_doctor_visits(conn, horizon_hours: int, now: datetime) -> list[dict]:
    rows = _fetch(conn, _DOCTOR_QUERY,
                  {"now": now, "horizon": f"{int(horizon_hours)} hours"})
    for r in rows:
        r["visit_type"] = "DOCTOR"
    _normalize_phones(rows)
    return rows


def fetch_lab_visits(conn, horizon_hours: int, now: datetime) -> list[dict] | None:
    """Upcoming lab visits, or None if the lab query is not configured yet."""
    sql = _lab_query()
    if sql is None:
        return None
    rows = _fetch(conn, sql, {"now": now})
    cutoff = now + timedelta(hours=horizon_hours)
    rows = [r for r in rows if r.get("start_at") and now <= r["start_at"] <= cutoff]
    for r in rows:
        r["visit_type"] = "LAB"
        r["visit_id"] = str(r["visit_id"])
        r["patient_id"] = str(r["patient_id"])
    _normalize_phones(rows)
    return rows


def fetch_logged_stages(conn, visit_type: str, visit_ids: list[str],
                        starts: dict[str, object] | None = None) -> dict[str, dict[str, dict]]:
    """visit_id -> stage -> {status, attempts, retryable} for existing log rows.

    When ``starts`` (visit_id -> current visit start_at) is supplied, rows whose
    ``scheduled_for`` belongs to an earlier schedule of the same visit are ignored,
    so rescheduling an appointment does not permanently suppress its reminders.
    """
    if not visit_ids:
        return {}
    rows = _fetch(
        conn,
        "SELECT visit_id, stage, status, attempts, retryable, scheduled_for FROM reminder_log "
        "WHERE visit_type = %(t)s AND visit_id = ANY(%(ids)s)",
        {"t": visit_type, "ids": visit_ids},
    )
    out: dict[str, dict[str, dict]] = {}
    for r in rows:
        if starts is not None:
            start = starts.get(r["visit_id"])
            if start is not None and r["scheduled_for"] != start:
                continue
        out.setdefault(r["visit_id"], {})[r["stage"]] = {
            "status": r["status"], "attempts": r["attempts"], "retryable": r["retryable"],
        }
    return out


def claim_reminder(conn, visit: dict, stage: str, template: str, lang: str,
                   params: list[str], max_attempts: int) -> str | None:
    """Claim (visit, stage) BEFORE sending. Returns reminder_id if this caller
    won the claim, else None (already sent / being sent / retries exhausted).

    A FAILED, retryable row with attempts left can be claimed again. A row from an
    earlier schedule (different scheduled_for) is reset and reused.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO reminder_log
                (visit_type, visit_id, stage, patient_id, hospital_id, to_phone,
                 template_name, template_lang, params, status, attempts, scheduled_for)
            VALUES (%(vt)s, %(vid)s, %(stage)s, %(pid)s, %(hid)s, %(phone)s,
                    %(tpl)s, %(lang)s, %(params)s, 'PENDING', 1, %(start)s)
            ON CONFLICT (visit_type, visit_id, stage) DO UPDATE
               SET status = 'PENDING',
                   attempts = CASE
                       WHEN reminder_log.scheduled_for IS DISTINCT FROM EXCLUDED.scheduled_for
                       THEN 1 ELSE reminder_log.attempts + 1
                   END,
                   patient_id = EXCLUDED.patient_id,
                   hospital_id = EXCLUDED.hospital_id,
                   to_phone = EXCLUDED.to_phone,
                   template_name = EXCLUDED.template_name,
                   template_lang = EXCLUDED.template_lang,
                   params = EXCLUDED.params,
                   scheduled_for = EXCLUDED.scheduled_for,
                   retryable = CASE
                       WHEN reminder_log.scheduled_for IS DISTINCT FROM EXCLUDED.scheduled_for
                       THEN false ELSE reminder_log.retryable
                   END,
                   wa_message_id = CASE
                       WHEN reminder_log.scheduled_for IS DISTINCT FROM EXCLUDED.scheduled_for
                       THEN NULL ELSE reminder_log.wa_message_id
                   END,
                   sent_at = CASE
                       WHEN reminder_log.scheduled_for IS DISTINCT FROM EXCLUDED.scheduled_for
                       THEN NULL ELSE reminder_log.sent_at
                   END,
                   delivered_at = CASE
                       WHEN reminder_log.scheduled_for IS DISTINCT FROM EXCLUDED.scheduled_for
                       THEN NULL ELSE reminder_log.delivered_at
                   END,
                   read_at = CASE
                       WHEN reminder_log.scheduled_for IS DISTINCT FROM EXCLUDED.scheduled_for
                       THEN NULL ELSE reminder_log.read_at
                   END,
                   error_code = CASE
                       WHEN reminder_log.scheduled_for IS DISTINCT FROM EXCLUDED.scheduled_for
                       THEN NULL ELSE reminder_log.error_code
                   END,
                   error_message = CASE
                       WHEN reminder_log.scheduled_for IS DISTINCT FROM EXCLUDED.scheduled_for
                       THEN NULL ELSE reminder_log.error_message
                   END,
                   updated_at = now()
             WHERE (reminder_log.status = 'FAILED'
                    AND reminder_log.retryable
                    AND reminder_log.attempts < %(max)s)
                OR reminder_log.scheduled_for IS DISTINCT FROM EXCLUDED.scheduled_for
            RETURNING reminder_id
            """,
            {
                "vt": visit["visit_type"], "vid": visit["visit_id"], "stage": stage,
                "pid": visit["patient_id"], "hid": visit.get("hospital_id") or "",
                "phone": visit.get("send_to_phone_normalized") or "",
                "tpl": template, "lang": lang,
                "params": psycopg2.extras.Json(params),
                "start": visit["start_at"], "max": max_attempts,
            },
        )
        row = cur.fetchone()
    conn.commit()
    return str(row[0]) if row else None


def record_skipped(conn, visit: dict, stage: str, reason: str) -> None:
    """Audit a stage that was deliberately not sent (idempotent)."""
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO reminder_log
                (visit_type, visit_id, stage, patient_id, hospital_id, to_phone,
                 template_name, template_lang, status, error_message, scheduled_for)
            VALUES (%s, %s, %s, %s, %s, %s, '', '', 'SKIPPED', %s, %s)
            ON CONFLICT (visit_type, visit_id, stage) DO NOTHING
            """,
            (visit["visit_type"], visit["visit_id"], stage, visit["patient_id"],
             visit.get("hospital_id") or "", visit.get("send_to_phone_normalized") or "",
             reason, visit["start_at"]),
        )
    conn.commit()


def mark_sent(conn, reminder_id: str, wamid: str | None) -> None:
    with conn.cursor() as cur:
        # Webhook may already have advanced the status: only move PENDING -> SENT.
        cur.execute(
            """
            UPDATE reminder_log
               SET status = CASE WHEN status = 'PENDING' THEN 'SENT' ELSE status END,
                   wa_message_id = %s, sent_at = now(), updated_at = now(),
                   error_code = NULL, error_message = NULL, retryable = false
             WHERE reminder_id = %s
            """,
            (wamid, reminder_id),
        )
    conn.commit()


def mark_failed(conn, reminder_id: str, code: str | None, message: str | None,
                retryable: bool) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE reminder_log
               SET status = 'FAILED', error_code = %s, error_message = %s,
                   retryable = %s, updated_at = now()
             WHERE reminder_id = %s
            """,
            (code, (message or "")[:500], retryable, reminder_id),
        )
    conn.commit()


def update_delivery_status(conn, wamid: str, status: str, ts: datetime,
                           error_code: str | None = None,
                           error_message: str | None = None) -> int:
    """Apply a Meta status webhook (sent/delivered/read/failed). Status only
    moves forward and out-of-order events are tolerated. Returns rows updated."""
    with conn.cursor() as cur:
        if status == "sent":
            cur.execute(
                "UPDATE reminder_log SET status = 'SENT', sent_at = COALESCE(sent_at, %s), "
                "updated_at = now() WHERE wa_message_id = %s AND status = 'PENDING'",
                (ts, wamid))
        elif status == "delivered":
            cur.execute(
                "UPDATE reminder_log SET delivered_at = COALESCE(delivered_at, %s), "
                "status = CASE WHEN status IN ('PENDING','SENT') THEN 'DELIVERED' ELSE status END, "
                "updated_at = now() WHERE wa_message_id = %s",
                (ts, wamid))
        elif status == "read":
            cur.execute(
                "UPDATE reminder_log SET read_at = COALESCE(read_at, %s), "
                "delivered_at = COALESCE(delivered_at, %s), "
                "status = CASE WHEN status IN ('PENDING','SENT','DELIVERED') THEN 'READ' ELSE status END, "
                "updated_at = now() WHERE wa_message_id = %s",
                (ts, ts, wamid))
        elif status == "failed":
            cur.execute(
                "UPDATE reminder_log SET status = 'FAILED', error_code = %s, error_message = %s, "
                "retryable = false, updated_at = now() "
                "WHERE wa_message_id = %s AND status IN ('PENDING','SENT')",
                (error_code, (error_message or "")[:500], wamid))
        else:
            conn.rollback()
            return 0
        n = cur.rowcount
    conn.commit()
    return n


# ---------------------------------------------------------------------------
# Follow-up reminders
# ---------------------------------------------------------------------------

_FOLLOWUP_QUERY = """
    SELECT
        f.*,
        p.name                AS patient_name,
        p.phone               AS patient_phone,
        p.requested_by_phone  AS requester_phone,
        p.relation_to_requester,
        d.name                AS doctor_name,
        CASE
            WHEN p.relation_to_requester = 'self' THEN p.phone
            ELSE p.requested_by_phone
        END AS send_to_phone
    FROM followup_offers f
    JOIN patients p  ON p.patient_id  = f.patient_id
    JOIN doctors d   ON d.doctor_id   = f.doctor_id
                  AND d.hospital_id  = f.hospital_id
    WHERE f.status = 'PENDING'
      AND NOT EXISTS (
          SELECT 1
          FROM post_visit_reminder_records r
          WHERE r.patient_id    = f.patient_id
            AND r.encounter_id  = f.encounter_id
            AND r.status        = 'SENT'
      )
    ORDER BY f.created_at
"""


def fetch_followup_reminders(conn):
    """Return PENDING follow-up offers needing a reminder."""
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(_FOLLOWUP_QUERY)
        rows = cur.fetchall()
    _normalize_phones(rows)
    return rows


def mark_followup_reminded(conn, patient_id, encounter_id) -> None:
    """Record that a follow-up reminder was sent (idempotent)."""
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO post_visit_reminder_records
                (reminder_id, encounter_id, patient_id, hospital_id,
                 triggered_at, status, fired_at)
            VALUES (
                gen_random_uuid(), %s, %s, '', NOW(), 'SENT', NOW()
            )
            ON CONFLICT DO NOTHING
            """,
            (str(encounter_id), str(patient_id)),
        )
    conn.commit()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _normalize_phones(rows) -> None:
    """Ensure every send_to_phone is 12-digit (91XXXXXXXXXX)."""
    for row in rows:
        phone = (row.get("send_to_phone") or "").strip()
        if len(phone) == 10:
            phone = "91" + phone
        row["send_to_phone_normalized"] = phone
