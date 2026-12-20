"""Pure reminder scheduling logic (no I/O) so it can be unit tested.

A *stage* is a named offset before the visit start, e.g. D1 = 24h, H2 = 2h.
For one visit, `due_stages` decides which stage (if any) should be sent now.
"""
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")

STAGE_OFFSETS: dict[str, timedelta] = {
    "D1":  timedelta(hours=24),
    "H2":  timedelta(hours=2),
    "H1":  timedelta(hours=1),
    "M30": timedelta(minutes=30),
}

QUIET_START = time(21, 0)   # no sends from 21:00 ...
QUIET_END   = time(8, 0)    # ... until 08:00 IST


def parse_stages(spec: str) -> list[str]:
    """'D1, H2' -> ['D1', 'H2'], ordered earliest-first. Unknown keys raise."""
    keys = [k.strip().upper() for k in spec.split(",") if k.strip()]
    unknown = [k for k in keys if k not in STAGE_OFFSETS]
    if unknown:
        raise ValueError(f"Unknown reminder stage(s): {unknown}. Valid: {list(STAGE_OFFSETS)}")
    return sorted(set(keys), key=lambda k: STAGE_OFFSETS[k], reverse=True)


def stages_for_visit(stages: list[str], visit_type: str, booking_mode: str | None) -> list[str]:
    """Token doctor bookings have no scheduled time, so only D1 (day-before) applies."""
    if visit_type == "DOCTOR" and (booking_mode or "").upper() == "TOKEN":
        return [s for s in stages if s == "D1"]
    return stages


def _shift_out_of_quiet_hours(ts: datetime) -> datetime:
    """Move a send time that falls in quiet hours (IST) to the next 08:00."""
    local = ts.astimezone(IST)
    t = local.time()
    if t >= QUIET_START:
        local = (local + timedelta(days=1)).replace(hour=QUIET_END.hour, minute=0, second=0, microsecond=0)
    elif t < QUIET_END:
        local = local.replace(hour=QUIET_END.hour, minute=0, second=0, microsecond=0)
    else:
        return ts
    return local


@dataclass
class StageDecision:
    send: str | None = None                       # stage to send now
    skip: list[str] = field(default_factory=list)  # earlier stages to record as SKIPPED


def due_stages(now: datetime, start_at: datetime, stages: list[str],
               logged: dict[str, dict], grace: timedelta,
               max_attempts: int = 3) -> StageDecision:
    """Decide what to do for one visit.

    logged: stage -> {"status": str, "attempts": int, "retryable": bool}
            for rows already in reminder_log.

    A stage is *eligible* when its (quiet-hours adjusted) send time has passed,
    the grace window has not, the visit has not started, and it is not already
    handled. FAILED rows are eligible again if retryable and attempts remain.
    If more than one stage is eligible (late booking / catch-up) only the most
    imminent is sent and the earlier ones are marked SKIPPED.
    """
    if now >= start_at:
        return StageDecision()

    eligible: list[tuple[timedelta, str]] = []
    for stage in stages:
        offset = STAGE_OFFSETS[stage]
        send_at = _shift_out_of_quiet_hours(start_at - offset)
        if send_at >= start_at:          # shifted past the visit: skip silently
            continue
        if not (send_at <= now < send_at + grace):
            continue
        prev = logged.get(stage)
        if prev:
            retry_ok = (prev["status"] == "FAILED" and prev.get("retryable")
                        and prev.get("attempts", 0) < max_attempts)
            if not retry_ok:
                continue
        eligible.append((offset, stage))

    if not eligible:
        return StageDecision()

    eligible.sort()                       # smallest offset first = most imminent
    send = eligible[0][1]
    skip = [s for _, s in eligible[1:] if s not in logged]
    return StageDecision(send=send, skip=skip)
