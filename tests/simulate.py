"""Time-simulation harness for the reminder dispatcher (LOCAL docker DB only).

Seeds test patients + doctor/lab appointments for the test phone numbers, then
advances a simulated clock in 5-minute steps, running the real dispatcher logic
at every step, and prints what was sent when.

    python tests/simulate.py            # fake WhatsApp sender (nothing leaves the machine)
    python tests/simulate.py --live     # really send via WhatsApp (test numbers only)
    python tests/simulate.py --cleanup  # remove seeded rows and exit

Safety: refuses to run unless DB_HOST is localhost; only the test numbers below
can ever receive a message (anything else is blocked even in --live mode).
"""
import argparse
import os
import sys
import uuid
from datetime import date, datetime, time, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# ---- environment: local docker DB, never the values in local.settings.json ----
os.environ.update({
    "DB_HOST": "localhost", "DB_PORT": os.getenv("SIM_DB_PORT", "5434"),
    "DB_NAME": "medinexus", "DB_USER": "postgres", "DB_PASSWORD": "us01-local",
    "REMINDER_STAGES": "D1,H2,M30",
    "TEMPLATE_LANG": os.getenv("TEMPLATE_LANG", "en"),
    # Temporary: only `appointment_reminder` is approved, so lab reuses it
    # (patient, tests, centre, date, time). Replace once lab templates exist.
    "REMINDER_TEMPLATE_D1_LAB": "appointment_reminder",
    "REMINDER_TEMPLATE_H2_LAB": "appointment_reminder",
    "REMINDER_TEMPLATE_M30_LAB": "appointment_reminder",
    "REMINDER_LAB_PARAMS": "patient,test,facility,date,time",
    "REMINDER_TEMPLATE_D1_DOCTOR": "appointment_reminder",
    "REMINDER_TEMPLATE_H2_DOCTOR": "appointment_reminder",
    "REMINDER_TEMPLATE_M30_DOCTOR": "appointment_reminder",
})
assert os.environ["DB_HOST"] == "localhost", "simulation must only touch the local DB"

# WhatsApp credentials for --live come from local.settings.json (only these keys,
# never the DB_* values, which point at Supabase). Must be set before the imports below.
if "--live" in sys.argv:
    import json
    _settings = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "local.settings.json")
    _vals = json.load(open(_settings, encoding="utf-8")).get("Values", {})
    for _k in ("PHONE_NUMBER_ID", "ACCESS_TOKEN", "TEMPLATE_LANG"):
        if _vals.get(_k):
            os.environ[_k] = _vals[_k]
    if not (os.environ.get("PHONE_NUMBER_ID") and os.environ.get("ACCESS_TOKEN")):
        sys.exit("--live needs PHONE_NUMBER_ID and ACCESS_TOKEN in local.settings.json Values")

import psycopg2  # noqa: E402

import function_app as fa  # noqa: E402
from db import get_connection, update_delivery_status  # noqa: E402
from reminders import IST  # noqa: E402
from whatsapp_client import SendResult  # noqa: E402

TEST_PHONES = {"6300769676": "A", "9154631932": "B"}      # 10-digit as stored
ALLOWED_TO = {"91" + p for p in TEST_PHONES}
DOCTOR_HOSPITAL, DOCTOR_ID = "mit-lbn", "dr-mallindra-swamy-lbn"
LAB_HOSPITAL = "alpha-hyd"
D = date(2026, 12, 10)                                       # visit day (simulated)
TAG = "ZZ SimTest"


def ist(d: date, h: int, m: int = 0) -> datetime:
    return datetime.combine(d, time(h, m), tzinfo=IST)


# --------------------------------------------------------------------------
# Seeding
# --------------------------------------------------------------------------

def cleanup(conn) -> None:
    """Remove everything the simulation created (appointments are marked desk_updated_by='SIMTEST';
    reused pre-existing patients are left alone, only TAG-named ones are deleted)."""
    with conn.cursor() as cur:
        cur.execute("SELECT appointment_id::text FROM appointments WHERE desk_updated_by = 'SIMTEST'")
        aids = [r[0] for r in cur.fetchall()]
        cur.execute("DELETE FROM reminder_log WHERE visit_id = ANY(%s)", (aids,))
        cur.execute("DELETE FROM lab_appointment_items WHERE appointment_id::text = ANY(%s)", (aids,))
        cur.execute("DELETE FROM appointments WHERE desk_updated_by = 'SIMTEST'")
        cur.execute("DELETE FROM patients p WHERE p.name LIKE %s AND NOT EXISTS "
                    "(SELECT 1 FROM appointments a WHERE a.patient_id = p.patient_id)", (TAG + "%",))
        cur.execute("DELETE FROM slots WHERE created_by = 'SIMTEST'")
    conn.commit()


def _patient(cur, hospital: str, phone: str, label: str) -> tuple[str, str]:
    """Reuse an existing 'self' patient for this phone (never deleted by cleanup)."""
    cur.execute("SELECT patient_id::text, name FROM patients WHERE hospital_id=%s AND requested_by_phone=%s "
                "AND lower(relation_to_requester)='self'", (hospital, phone))
    row = cur.fetchone()
    if row:
        return row[0], row[1]
    pid = str(uuid.uuid4())
    cur.execute(
        "INSERT INTO patients (patient_id, hospital_id, name, phone, requested_by_phone, relation_to_requester) "
        "VALUES (%s,%s,%s,%s,%s,'self')",
        (pid, hospital, f"{TAG} {label}", phone, phone))
    return pid, f"{TAG} {label}"


def _doctor_appt(cur, pid: str, day: date, start: time) -> str:
    end = (datetime.combine(day, start) + timedelta(minutes=15)).time()
    cur.execute(
        "INSERT INTO slots (hospital_id, doctor_id, date, start_time, end_time, status, created_by) "
        "VALUES (%s,%s,%s,%s,%s,'BOOKED','SIMTEST') "
        "ON CONFLICT ON CONSTRAINT uq_slots_hosp_doc_date_time DO UPDATE SET status='BOOKED' "
        "RETURNING slot_id", (DOCTOR_HOSPITAL, DOCTOR_ID, day, start, end))
    slot_id = cur.fetchone()[0]
    aid = str(uuid.uuid4())
    cur.execute(
        "INSERT INTO appointments (appointment_id, hospital_id, patient_id, doctor_id, slot_id, department, "
        "appointment_date, status, appointment_type, booking_mode, desk_updated_by) "
        "VALUES (%s,%s,%s,%s,%s,'General Medicine',%s,'SCHEDULED','DOCTOR','SLOT','SIMTEST')",
        (aid, DOCTOR_HOSPITAL, pid, DOCTOR_ID, slot_id, day))
    return aid


def _lab_appt(cur, pid: str, day: date, start: time, centre_id: str, inv: list) -> str:
    aid = str(uuid.uuid4())
    cur.execute(
        "INSERT INTO appointments (appointment_id, hospital_id, patient_id, appointment_date, status, "
        "appointment_type, collection_mode, centre_id, slot_time, desk_updated_by) "
        "VALUES (%s,%s,%s,%s,'SCHEDULED','LAB','CENTRE',%s,%s,'SIMTEST')",
        (aid, LAB_HOSPITAL, pid, day, centre_id, start))
    for inv_id, inv_name in inv:
        cur.execute(
            "INSERT INTO lab_appointment_items (appointment_id, investigation_id, investigation_name) "
            "VALUES (%s,%s,%s)", (aid, inv_id, inv_name))
    return aid


def seed(conn) -> dict:
    cleanup(conn)
    with conn.cursor() as cur:
        cur.execute("SELECT centre_id::text FROM lab_centres WHERE organization_id=%s AND is_active LIMIT 1",
                    (LAB_HOSPITAL,))
        centre = cur.fetchone()[0]
        cur.execute("SELECT investigation_id::text, investigation_name FROM lab_investigations "
                    "WHERE organization_id=%s ORDER BY investigation_name LIMIT 3", (LAB_HOSPITAL,))
        invs = cur.fetchall()
        v = {}
        for phone, label in TEST_PHONES.items():
            dp, dn = _patient(cur, DOCTOR_HOSPITAL, phone, f"{label} doctor")
            lp, ln = _patient(cur, LAB_HOSPITAL, phone, f"{label} lab")
            v[f"doctor_{label}"] = {"patient": dp, "phone": phone, "name": dn}
            v[f"lab_{label}"] = {"patient": lp, "phone": phone, "name": ln}
        v["doctor_A"]["appt"] = _doctor_appt(cur, v["doctor_A"]["patient"], D, time(10, 30))
        v["doctor_B"]["appt"] = _doctor_appt(cur, v["doctor_B"]["patient"], D, time(11, 0))
        v["lab_A"]["appt"] = _lab_appt(cur, v["lab_A"]["patient"], D, time(9, 0), centre, invs[:2])
        v["lab_B"]["appt"] = _lab_appt(cur, v["lab_B"]["patient"], D, time(14, 0), centre, invs[2:3])
    conn.commit()
    return v


# --------------------------------------------------------------------------
# Fake / guarded sender
# --------------------------------------------------------------------------

class Sender:
    def __init__(self, live: bool):
        self.live, self.sent, self.blocked = live, [], 0
        self.clock = None
        self.fail_once: set[tuple[str, str]] = set()   # (to, stage-guess) failing once
        self.failed_already: set[str] = set()
        self.n = 0
        self.real = fa.send_template_detailed

    def __call__(self, to, template, lang, params):
        if to not in ALLOWED_TO:
            self.blocked += 1
            return SendResult(False, error_code="BLOCKED", error_message="not a test number")
        key = f"{to}|{params[0]}|{params[-1]}"
        if key in self.fail_once and key not in self.failed_already:
            self.failed_already.add(key)
            self.sent.append((self.clock, to, params, "FAIL(130429 retryable)"))
            return SendResult(False, error_code="130429", error_message="rate limit (simulated)",
                              retryable=True)
        self.n += 1
        res = self.real(to, template, lang, params) if self.live else SendResult(True, wamid=f"sim.{self.n}")
        self.sent.append((self.clock, to, params, "ok" if res.ok else f"FAIL({res.error_code})"))
        return res


# --------------------------------------------------------------------------
# Run
# --------------------------------------------------------------------------

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true", help="really send WhatsApp messages (test numbers only)")
    ap.add_argument("--cleanup", action="store_true")
    ap.add_argument("--step", type=int, default=5, help="simulated minutes per tick")
    ap.add_argument("--keep", action="store_true", help="keep seeded data afterwards")
    args = ap.parse_args()

    conn = get_connection()
    if args.cleanup:
        cleanup(conn)
        print("cleaned")
        return 0

    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass('reminder_log')")
        if cur.fetchone()[0] is None:
            print("reminder_log missing: apply migrations/001_reminder_log.sql first")
            return 2

    v = seed(conn)
    sender = Sender(args.live)
    fa.send_template_detailed = sender
    # scenario: patient B's doctor reminder hits a retryable rate-limit once at first D1
    sender.fail_once.add(f"91{v['doctor_B']['phone']}|{v['doctor_B']['name']}|{fa._fmt_time(time(11, 0))}")

    t = ist(D - timedelta(days=1), 8, 0)
    end = ist(D, 15, 0)
    cancel_at = ist(D - timedelta(days=1), 12, 0)
    late_at = ist(D, 10, 10)
    cancelled = late_booked = False
    step = timedelta(minutes=args.step)

    while t <= end:
        sender.clock = t
        if not cancelled and t >= cancel_at:            # B's consultation cancelled after D1
            with conn.cursor() as cur:
                cur.execute("UPDATE appointments SET status='CANCELLED' WHERE appointment_id=%s",
                            (v["doctor_B"]["appt"],))
            conn.commit(); cancelled = True
        if not late_booked and t >= late_at:            # late booking: 12:00 visit booked at 10:10
            with conn.cursor() as cur:
                v["late"] = {"appt": _doctor_appt(cur, v["doctor_A"]["patient"], D, time(12, 0))}
            conn.commit(); late_booked = True
        fa._process_visit_reminders(conn, now=t)
        fa._process_visit_reminders(conn, now=t)         # duplicate guard: second pass must add nothing
        t += step

    # simulate Meta delivery webhooks for everything that was accepted
    with conn.cursor() as cur:
        cur.execute("SELECT wa_message_id FROM reminder_log WHERE wa_message_id LIKE 'sim.%' ORDER BY created_at")
        wamids = [r[0] for r in cur.fetchall()]
    for i, w in enumerate(wamids):
        update_delivery_status(conn, w, "delivered", datetime.now(IST))
        if i % 2 == 0:
            update_delivery_status(conn, w, "read", datetime.now(IST))

    # ------------------------------ report ------------------------------
    print("\n=== SENDS (simulated clock, IST) ===")
    for clk, to, params, res in sender.sent:
        print(f"{clk:%a %d %b %H:%M}  to={to}  {params[0]!s:<22} | {params[1]} | {params[-2]} {params[-1]}  [{res}]")

    names = {v[k]["appt"]: k for k in v if "appt" in v[k]}
    with conn.cursor() as cur:
        cur.execute("SELECT visit_type, visit_id, stage, status, attempts, wa_message_id, error_code "
                    "FROM reminder_log WHERE visit_id = ANY(%s) ORDER BY scheduled_for, stage",
                    (list(names),))
        rows = cur.fetchall()
    print("\n=== reminder_log ===")
    for vt, vid, st, status, att, w, ec in rows:
        print(f"{names[vid]:<10} {st:<4} {status:<10} attempts={att} wamid={w} err={ec}")

    # ------------------------------ checks ------------------------------
    by = {(names[r[1]], r[2]): r for r in rows}
    ok = True

    def check(cond, msg):
        nonlocal ok
        ok &= bool(cond)
        print(("PASS " if cond else "FAIL ") + msg)

    print("\n=== CHECKS ===")
    check(len({(r[1], r[2]) for r in rows}) == len(rows), "no duplicate (visit, stage) rows")
    check(len([s for s in sender.sent if "ok" in s[3]]) == len([r for r in rows if r[3] in ("SENT", "DELIVERED", "READ")]),
          "every successful send has exactly one log row (dedup held across double passes)")
    for k in ("doctor_A", "lab_A", "lab_B"):
        check((k, "D1") in by and by[(k, "D1")][3] in ("SENT", "DELIVERED", "READ"), f"{k}: D1 sent")
    for k in ("doctor_A", "lab_A", "lab_B"):
        check((k, "H2") in by and by[(k, "H2")][3] in ("SENT", "DELIVERED", "READ"), f"{k}: H2 sent")
    check(by.get(("doctor_B", "D1")) and by[("doctor_B", "D1")][4] == 2 and by[("doctor_B", "D1")][3] != "FAILED",
          "doctor_B D1: failed once (rate limit), retried, then sent (attempts=2)")
    check(("doctor_B", "H2") not in by and ("doctor_B", "M30") not in by,
          "doctor_B: cancelled after D1, so no H2 / M30")
    check(("late", "D1") not in by and by.get(("late", "H2"), [0]*4)[3] in ("SENT", "DELIVERED", "READ"),
          "late booking (12:00 visit booked 10:10): only H2 sent, no stale D1")
    lab_a_h2 = [s for s in sender.sent if s[3] == "ok" and s[2][0] == v["lab_A"]["name"]]
    check(any(s[0].astimezone(IST).hour == 8 for s in lab_a_h2),
          "lab_A (09:00): H2 delayed out of quiet hours to 08:00")
    check(sender.blocked == 0, "no message attempted to a non-test number")
    check(all(r[3] in ("DELIVERED", "READ") for r in rows if r[5] and r[5].startswith("sim.")) or args.live,
          "delivery webhooks moved SENT -> DELIVERED/READ")

    if not args.keep:
        cleanup(conn)
    conn.close()
    print("\nRESULT:", "ALL PASS" if ok else "FAILURES ABOVE")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
