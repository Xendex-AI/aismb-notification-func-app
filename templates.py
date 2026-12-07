"""Catalog of the approved WhatsApp templates for the lab module.

One place that knows each template's name and the ORDER of its {{1}}..{{n}} variables.
The order must match the approved Meta template exactly, so it is declared here once
and checked by tests, not scattered through call sites.

Tokens (values come from the visit row or the triggering event):
    patient, test, date, time, location, prep, brand,
    window, address, booking_id, executive, report_date, contact, link, reports
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Template:
    name: str
    variables: tuple[str, ...]
    group: str        # reminder | home_collection | sample | report
    trigger: str      # what sends it


CATALOG: dict[str, Template] = {t.name: t for t in (
    Template("lab_appointment_reminder_one_day_before",
             ("patient", "test", "date", "time", "location", "prep", "brand"),
             "reminder", "Stage D1 of the reminder scheduler"),
    Template("sameday_lab_appointment_reminder",
             ("patient", "test", "time", "location", "brand"),
             "reminder", "Stages H2 / H1 / M30 of the reminder scheduler"),
    Template("home_sample_collection_confirmation",
             ("patient", "test", "date", "window", "address", "booking_id"),
             "home_collection", "Home collection booking confirmed (event)"),
    Template("collection_executive_assigned",
             ("patient", "executive", "date", "time", "booking_id"),
             "home_collection", "Collection executive assigned (event)"),
    Template("sample_collected_successfully",
             ("patient", "test", "date", "booking_id", "brand"),
             "sample", "Sample collection completed (event)"),
    Template("lab_report_access_notification",
             ("patient", "booking_id", "test", "report_date", "contact"),
             "report", "Report ready (event)"),
    Template("report_could_not_be_delivered",
             ("patient", "booking_id", "test", "link", "contact"),
             "report", "Report delivery failed (event)"),
    Template("multiple_reports_available",
             ("patient", "reports", "date", "booking_id", "link"),
             "report", "Several reports ready for one booking (event)"),
)}

# Scheduler stage -> lab template. D1 is "tomorrow"; every later stage is "today".
LAB_STAGE_TEMPLATE = {
    "D1":  "lab_appointment_reminder_one_day_before",
    "H2":  "sameday_lab_appointment_reminder",
    "H1":  "sameday_lab_appointment_reminder",
    "M30": "sameday_lab_appointment_reminder",
}


def build_params(template_name: str, values: dict[str, str]) -> list[str]:
    """Ordered variable list for a template. Missing values become '-' because
    WhatsApp rejects empty parameters. Unknown template raises KeyError."""
    tpl = CATALOG[template_name]
    return [str(values.get(tok) or "").strip() or "-" for tok in tpl.variables]
