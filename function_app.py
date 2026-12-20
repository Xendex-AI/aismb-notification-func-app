"""Azure Function — doctor/lab visit reminders + follow-up reminders (standalone).

Timer (every 5 minutes):

1. Visit reminders (US-01): upcoming SCHEDULED doctor appointments and lab
   visits get WhatsApp template reminders at configurable stages before the
   visit (D1 = 1 day, H2 = 2h, H1 = 1h, M30 = 30m). Every send is claimed in
   `reminder_log` first (duplicate guard) and its outcome / delivery status is
   recorded there (audit trail).
2. Follow-up reminders: followup_offers -> follow_up_reminder template.

HTTP:
    POST /api/whatsapp-status  — apply Meta delivery-status webhooks
    POST /api/test-send        — TEST ONLY (disabled in production)

Environment variables (App Settings):
    DB_HOST / DB_PORT / DB_NAME / DB_USER / DB_PASSWORD   — Postgres
    PHONE_NUMBER_ID / ACCESS_TOKEN                        — WhatsApp Cloud API
    TEMPLATE_LANG                                         — template language code
    REMINDERS_ENABLED          (default true)             — global kill switch
    REMINDER_ENABLED_HOSPITALS (default all)              — comma-separated hospital_ids
    REMINDER_STAGES            (default "D1,H2")          — any of D1,H2,H1,M30
    REMINDER_GRACE_MINUTES     (default 20)
    REMINDER_MAX_ATTEMPTS      (default 3)
    REMINDER_TEMPLATE_<STAGE>_<DOCTOR|LAB>                — template per stage/type
    REMINDER_DOCTOR_PARAMS / REMINDER_LAB_PARAMS          — variable order, see below
    FACILITY_NAME / FACILITY_LOCATION                     — default facility text
    ENABLE_TEST_SEND           (default false)            — expose /api/test-send
    REMINDER_RUN_ON_STARTUP    (true/false)               — fire once on cold start
"""
import json
import logging
import os
from datetime import datetime, timedelta, timezone

import azure.functions as func

from db import (
    get_connection,
    fetch_doctor_visits, fetch_lab_visits, fetch_logged_stages,
    claim_reminder, record_skipped, mark_sent, mark_failed,
    update_delivery_status,
    fetch_followup_reminders, mark_followup_reminded,
)
from reminders import parse_stages, due_stages, stages_for_visit, STAGE_OFFSETS, IST, _shift_out_of_quiet_hours
from templates import CATALOG, LAB_STAGE_TEMPLATE, build_params
from whatsapp_client import send_whatsapp, send_whatsapp_template, send_template_detailed

app = func.FunctionApp(http_auth_level=func.AuthLevel.FUNCTION)

logger = logging.getLogger(__name__)

SLOT_TEMPLATE     = os.getenv("SLOT_TEMPLATE_NAME", "appointment_reminder")
FOLLOWUP_TEMPLATE = os.getenv("FOLLOWUP_TEMPLATE_NAME", "follow_up_reminder")
TEMPLATE_LANG     = os.getenv("TEMPLATE_LANG", "en")

# Variable order for each visit type. Tokens: patient, doctor, test, department,
# date, time, facility, location. Default doctor layout matches the existing
# approved 5-variable `appointment_reminder` template; append ",location" (or
# "facility,location") once the new templates with a location variable are approved.
DOCTOR_PARAMS = [t.strip() for t in os.getenv(
    "REMINDER_DOCTOR_PARAMS", "patient,doctor,department,date,time").split(",") if t.strip()]
LAB_PARAMS = [t.strip() for t in os.getenv(
    "REMINDER_LAB_PARAMS", "patient,test,date,time,location").split(",") if t.strip()]

# --- Safe test modes (neither writes to the DB, so real reminders stay unaffected) ---
#   REMINDER_DRY_RUN=true      log what would be sent, send nothing
#   REMINDER_TEST_PHONE=91...  send every message to this one number instead of the
#                              patient (max TEST_LIMIT messages per run)
DRY_RUN    = os.getenv("REMINDER_DRY_RUN", "").lower() in ("1", "true", "yes", "on")
TEST_PHONE = os.getenv("REMINDER_TEST_PHONE", "").strip()
TEST_LIMIT = int(os.getenv("REMINDER_TEST_LIMIT", "5"))
TEST_MODE  = DRY_RUN or bool(TEST_PHONE)

FACILITY_NAME     = os.getenv("FACILITY_NAME", "")
FACILITY_LOCATION = os.getenv("FACILITY_LOCATION", "")

MAX_ATTEMPTS = int(os.getenv("REMINDER_MAX_ATTEMPTS", "3"))
GRACE        = timedelta(minutes=int(os.getenv("REMINDER_GRACE_MINUTES", "20")))


def _enabled() -> bool:
    return os.getenv("REMINDERS_ENABLED", "true").lower() in ("1", "true", "yes", "on")


def _stages() -> list[str]:
    return parse_stages(os.getenv("REMINDER_STAGES", "D1,H2"))


def _hospital_filter() -> set[str] | None:
    raw = os.getenv("REMINDER_ENABLED_HOSPITALS", "").strip()
    return {h.strip() for h in raw.split(",") if h.strip()} or None


def _template_for(stage: str, visit_type: str) -> str:
    default = SLOT_TEMPLATE if visit_type == "DOCTOR" else LAB_STAGE_TEMPLATE.get(stage, "")
    return os.getenv(f"REMINDER_TEMPLATE_{stage}_{visit_type}", default)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _fmt_date(d) -> str:
    """10 September 2026"""
    if hasattr(d, "strftime"):
        return d.strftime("%d %B %Y")
    return str(d)


def _fmt_time(t) -> str:
    """10:30 AM"""
    if hasattr(t, "strftime"):
        return t.strftime("%I:%M %p").lstrip("0")
    return str(t)


# Columns that may hold the follow-up appointment date in followup_offers.
# The query uses SELECT f.*, so whichever of these exists arrives on the row.
FOLLOWUP_DATE_KEYS = (
    "follow_up_date", "followup_date", "follow_up_on", "followup_on",
    "offer_date", "offered_date", "scheduled_date", "appointment_date",
    "valid_until", "valid_to", "expires_at",
)


def _followup_date(row: dict) -> str:
    """Formatted date for the follow-up reminder's {{4}} variable."""
    for key in FOLLOWUP_DATE_KEYS:
        value = row.get(key)
        if value:
            return _fmt_date(value)
    logger.warning(
        "Follow-up offer %s has no date column — tried: %s",
        row.get("offer_id"), ", ".join(FOLLOWUP_DATE_KEYS),
    )
    return "—"


def _send_template(phone: str, template: str, params: list[str],
                   label: str, row: dict) -> bool:
    """Send a template and log the outcome."""
    if not phone:
        logger.info("Skipping %s — no phone", label)
        return False

    ok = send_whatsapp_template(phone, template, TEMPLATE_LANG, params)
    if ok:
        logger.info("Template %s sent to %s for %s", template, phone, label)
    else:
        logger.error("Template %s FAILED for %s (%s)", template, phone, label)
    return ok


# ---------------------------------------------------------------------------
# Visit reminders (doctor + lab)
# ---------------------------------------------------------------------------

def _build_params(visit: dict, template: str = "") -> list[str]:
    start_local = visit["start_at"].astimezone(IST)
    facility = visit.get("facility_name") or FACILITY_NAME
    values = {
        "prep":       visit.get("preparation_instructions") or "",
        "brand":      facility,
        "patient":    visit.get("patient_name") or "the patient",
        "doctor":     visit.get("doctor_name") or "",
        "test":       visit.get("test_name") or "",
        "department": visit.get("department") or "",
        "date":       _fmt_date(start_local),
        "time":       _fmt_time(start_local),
        "facility":   visit.get("facility_name") or FACILITY_NAME,
        "location":   visit.get("facility_location") or FACILITY_LOCATION,
    }
    if template in CATALOG:      # approved template: variable order is fixed in templates.py
        return build_params(template, values)
    layout = DOCTOR_PARAMS if visit["visit_type"] == "DOCTOR" else LAB_PARAMS
    # WhatsApp rejects empty variables; use a dash if the value is missing.
    return [values.get(tok) or "-" for tok in layout]


def _log_schedule(visit: dict, stages: list[str], now: datetime) -> None:
    """Test mode: show when each stage fires for this visit."""
    start = visit["start_at"]
    parts = []
    for st in stages:
        at = _shift_out_of_quiet_hours(start - STAGE_OFFSETS[st])
        state = ("due now" if at <= now < at + GRACE else "past" if now >= at + GRACE else "upcoming")
        parts.append(f"{st}@{at.astimezone(IST):%d %b %H:%M} ({state})")
    logger.info("[TEST] %s %s %s start=%s IST -> %s", visit["visit_type"], visit["visit_id"],
                visit.get("patient_name"), f"{start.astimezone(IST):%d %b %H:%M}", ", ".join(parts))


def _test_send(kind: str, vid, stage: str, template: str, params: list[str],
               real_phone: str, counts: dict) -> None:
    """Dry run: log only. Test phone: really send, but to the test number, no DB writes."""
    if DRY_RUN or not TEST_PHONE:
        logger.info("[DRY RUN] would send %s %s/%s template=%s to=%s params=%s",
                    kind, vid, stage, template, real_phone or "(no phone)", params)
        counts["skipped"] += 1
        return
    if counts["sent"] >= TEST_LIMIT:
        logger.info("[TEST] limit %d reached, not sending %s %s/%s", TEST_LIMIT, kind, vid, stage)
        return
    r = send_template_detailed(TEST_PHONE, template, TEMPLATE_LANG, params)
    logger.info("[TEST] %s %s/%s -> %s (real patient phone %s NOT contacted) ok=%s %s",
                kind, vid, stage, TEST_PHONE, real_phone, r.ok, r.error_message or "")
    counts["sent" if r.ok else "failed"] += 1


def _process_visits(conn, visits: list[dict], visit_type: str, stages: list[str],
                    now: datetime) -> dict[str, int]:
    counts = {"sent": 0, "failed": 0, "skipped": 0}
    hospitals = _hospital_filter()
    if hospitals:
        visits = [v for v in visits if (v.get("hospital_id") or "") in hospitals]
    try:
        logged = fetch_logged_stages(
            conn, visit_type, [v["visit_id"] for v in visits],
            {v["visit_id"]: v["start_at"] for v in visits},
        )
    except Exception:
        if not TEST_MODE:
            raise
        conn.rollback()
        logger.warning("reminder_log not found (migration not applied?) — test mode continues")
        logged = {}

    for visit in visits:
        try:
            visit_stages = stages_for_visit(stages, visit_type, visit.get("booking_mode"))
            if TEST_MODE and visit_stages:
                _log_schedule(visit, visit_stages, now)
            decision = due_stages(now, visit["start_at"], visit_stages,
                                  logged.get(visit["visit_id"], {}), GRACE, MAX_ATTEMPTS)
            for stage in ([] if TEST_MODE else decision.skip):
                record_skipped(conn, visit, stage, "superseded by a more imminent stage")
                counts["skipped"] += 1
            if not decision.send:
                continue

            stage = decision.send
            template = _template_for(stage, visit_type)
            if not template:   # not configured yet: leave no row so it sends once configured
                logger.warning("No template for %s/%s (set REMINDER_TEMPLATE_%s_%s)",
                               stage, visit_type, stage, visit_type)
                continue
            params = _build_params(visit, template)
            if TEST_MODE:
                _test_send(visit_type, visit["visit_id"], stage, template, params,
                           visit.get("send_to_phone_normalized") or "", counts)
                continue
            reminder_id = claim_reminder(conn, visit, stage, template, TEMPLATE_LANG,
                                         params, MAX_ATTEMPTS)
            if reminder_id is None:           # someone else already owns it
                continue

            label = f"{visit_type} {visit['visit_id']}/{stage}"
            phone = visit.get("send_to_phone_normalized") or ""
            if len(phone) != 12 or not phone.isdigit():
                mark_failed(conn, reminder_id, "BAD_PHONE", "Missing or invalid phone", False)
                counts["failed"] += 1
            else:
                result = send_template_detailed(phone, template, TEMPLATE_LANG, params)
                if result.ok:
                    mark_sent(conn, reminder_id, result.wamid)
                    counts["sent"] += 1
                    logger.info("Reminder sent %s wamid=%s", label, result.wamid)
                else:
                    mark_failed(conn, reminder_id, result.error_code,
                                result.error_message, result.retryable)
                    counts["failed"] += 1
                    logger.error("Reminder FAILED %s: %s %s", label,
                                 result.error_code, result.error_message)
        except Exception:
            conn.rollback()
            logger.exception("Error processing visit %s %s", visit_type, visit.get("visit_id"))
            counts["failed"] += 1
    return counts


def _now() -> datetime:
    """Current time, or REMINDER_SIMULATED_NOW (ISO, e.g. 2026-12-04T09:00+05:30)
    so time-based behaviour can be tested without waiting."""
    sim = os.getenv("REMINDER_SIMULATED_NOW", "").strip()
    if sim:
        dt = datetime.fromisoformat(sim)
        return dt if dt.tzinfo else dt.replace(tzinfo=IST)
    return datetime.now(timezone.utc)


def _process_visit_reminders(conn, now: datetime | None = None) -> dict[str, int]:
    stages = _stages()
    horizon_hours = int(max(STAGE_OFFSETS[s] for s in stages).total_seconds() // 3600) + 1
    now = now or _now()

    total = {"sent": 0, "failed": 0, "skipped": 0}
    doctor = fetch_doctor_visits(conn, horizon_hours, now)
    lab = fetch_lab_visits(conn, horizon_hours, now)
    if lab is None:
        logger.info("Lab reminders disabled: lab_query.sql not configured")
        lab = []
    logger.info("Visits in window: doctor=%d lab=%d", len(doctor), len(lab))

    for visits, vtype in ((doctor, "DOCTOR"), (lab, "LAB")):
        c = _process_visits(conn, visits, vtype, stages, now)
        for k in total:
            total[k] += c[k]
    return total


# ---------------------------------------------------------------------------
# Follow-up reminders
# ---------------------------------------------------------------------------

def _process_followup_reminders(conn) -> tuple[int, int, int]:
    """Query + send follow-up reminders. Returns (sent, failed, skipped)."""
    rows = fetch_followup_reminders(conn)
    logger.info("Follow-up reminders found: %d", len(rows))

    sent = failed = skipped = 0
    for row in rows:
        phone = (row.get("send_to_phone_normalized") or "").strip()
        params = [
            row.get("patient_name") or "the patient",
            row.get("doctor_name") or "",
            row.get("department") or "",
            _followup_date(row),
        ]
        if TEST_MODE:
            c = {"sent": sent, "failed": failed, "skipped": skipped}
            _test_send("FOLLOWUP", row.get("offer_id"), "-", FOLLOWUP_TEMPLATE,
                       params, phone, c)
            sent, failed, skipped = c["sent"], c["failed"], c["skipped"]
            continue

        if _send_template(phone, FOLLOWUP_TEMPLATE, params,
                          "followup {}:{}".format(row.get("patient_name"), row.get("offer_id")),
                          row):
            mark_followup_reminded(conn, row["patient_id"],
                                   row.get("encounter_id") or row["offer_id"])
            sent += 1
        else:
            failed += 1

    return sent, failed, skipped


# ---------------------------------------------------------------------------
# HTTP test endpoint
# ---------------------------------------------------------------------------

@app.route(route="whatsapp-status", methods=["POST"], auth_level=func.AuthLevel.FUNCTION)
def whatsapp_status(req: func.HttpRequest) -> func.HttpResponse:
    """Apply Meta delivery-status webhooks to reminder_log.

    Body is Meta's webhook JSON (entry[].changes[].value.statuses[]). The main
    app that owns Meta's /webhook URL should forward status events here.
    """
    try:
        payload = req.get_json()
    except Exception:
        return func.HttpResponse('{"error": "invalid json"}', status_code=400,
                                  mimetype="application/json")

    updated = 0
    conn = get_connection()
    try:
        for entry in payload.get("entry", []):
            for change in entry.get("changes", []):
                for st in (change.get("value") or {}).get("statuses", []):
                    wamid, status = st.get("id"), (st.get("status") or "").lower()
                    if not wamid or not status:
                        continue
                    try:
                        ts = datetime.fromtimestamp(int(st.get("timestamp")), tz=timezone.utc)
                    except (TypeError, ValueError):
                        ts = datetime.now(timezone.utc)
                    err = (st.get("errors") or [{}])[0]
                    updated += update_delivery_status(
                        conn, wamid, status, ts,
                        str(err["code"]) if err.get("code") is not None else None,
                        err.get("title") or err.get("message"))
    finally:
        conn.close()
    return func.HttpResponse(json.dumps({"updated": updated}), status_code=200,
                              mimetype="application/json")


@app.route(route="test-send", methods=["POST"], auth_level=func.AuthLevel.FUNCTION)
def test_send(req: func.HttpRequest) -> func.HttpResponse:
    """TEST ONLY — send a free-form WhatsApp message (text or template).

    Text:    {"to": "91...", "text": "hello"}
    Template: {"to": "91...", "template": "appointment_reminder",
               "params": ["Ramadevi", "Dr. Smith", "ORTHOPAEDICS", "10 Sep 2026", "10:30 AM"]}
    """
    if os.getenv("ENABLE_TEST_SEND", "").lower() not in ("1", "true", "yes", "on"):
        return func.HttpResponse('{"error": "disabled"}', status_code=404,
                                  mimetype="application/json")
    try:
        payload = req.get_json()
    except Exception:
        return func.HttpResponse('{"error": "invalid json"}',
                                  status_code=400, mimetype="application/json")

    to = (payload.get("to") or "").strip()
    if not to:
        return func.HttpResponse('{"error": "missing to"}',
                                  status_code=400, mimetype="application/json")

    # Template mode
    if payload.get("template"):
        ok = send_whatsapp_template(
            to,
            payload["template"],
            payload.get("lang", TEMPLATE_LANG),
            payload.get("params", []),
        )
    else:
        text = payload.get("text") or "Test message from notification func app."
        ok = send_whatsapp(to, text)

    if ok:
        return func.HttpResponse('{"status":"sent","to":"%s"}' % to,
                                  status_code=200, mimetype="application/json")
    return func.HttpResponse('{"error":"send failed"}',
                              status_code=502, mimetype="application/json")


# ---------------------------------------------------------------------------
# Timer trigger (every 5 minutes)
# ---------------------------------------------------------------------------

@app.timer_trigger(
    schedule="0 */5 * * * *",
    arg_name="mytimer",
    run_on_startup=os.getenv("REMINDER_RUN_ON_STARTUP", "").lower() in ("1", "true", "yes", "on"),
    use_monitor=False,
)
def reminder_dispatcher(mytimer: func.TimerRequest) -> None:
    """Every 5 minutes: send due visit reminders and follow-up reminders."""
    logger.info("Reminder timer fired (past_due=%s)", mytimer.past_due)
    if not _enabled():
        logger.warning("REMINDERS_ENABLED is false — nothing sent")
        return

    conn = get_connection()
    try:
        v = _process_visit_reminders(conn)
        try:
            f_sent, f_fail, f_skip = _process_followup_reminders(conn)
        except Exception:
            conn.rollback()
            logger.exception("Follow-up reminders failed (visit reminders unaffected)")
            f_sent = f_fail = f_skip = 0
        logger.info(
            "Done — visits: sent=%d fail=%d skip=%d | followup: sent=%d fail=%d skip=%d",
            v["sent"], v["failed"], v["skipped"], f_sent, f_fail, f_skip,
        )
    finally:
        conn.close()
