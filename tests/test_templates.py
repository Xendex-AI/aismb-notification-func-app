import os
import re
import sys
import unittest
from datetime import datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from templates import CATALOG, LAB_STAGE_TEMPLATE, build_params  # noqa: E402

# Highest {{n}} in each approved template body, copied from Meta.
APPROVED_VAR_COUNT = {
    "lab_appointment_reminder_one_day_before": 7,
    "sameday_lab_appointment_reminder": 5,
    "home_sample_collection_confirmation": 6,
    "collection_executive_assigned": 5,
    "sample_collected_successfully": 5,
    "lab_report_access_notification": 5,
    "report_could_not_be_delivered": 5,
    "multiple_reports_available": 5,
}


class CatalogTests(unittest.TestCase):
    def test_all_eight_templates_present_with_approved_arity(self):
        self.assertEqual(set(CATALOG), set(APPROVED_VAR_COUNT))
        for name, n in APPROVED_VAR_COUNT.items():
            self.assertEqual(len(CATALOG[name].variables), n, name)

    def test_one_day_order_matches_meta(self):
        self.assertEqual(CATALOG["lab_appointment_reminder_one_day_before"].variables,
                         ("patient", "test", "date", "time", "location", "prep", "brand"))

    def test_sameday_order_matches_meta(self):
        self.assertEqual(CATALOG["sameday_lab_appointment_reminder"].variables,
                         ("patient", "test", "time", "location", "brand"))

    def test_stage_mapping(self):
        self.assertEqual(LAB_STAGE_TEMPLATE["D1"], "lab_appointment_reminder_one_day_before")
        for st in ("H2", "H1", "M30"):
            self.assertEqual(LAB_STAGE_TEMPLATE[st], "sameday_lab_appointment_reminder")
        for name in LAB_STAGE_TEMPLATE.values():
            self.assertIn(name, CATALOG)

    def test_build_params_order_and_blanks(self):
        vals = {"patient": "Devi", "test": "CBC, Lipid", "date": "10 December 2026",
                "time": "9:30 AM", "location": "", "prep": "Fasting 8h", "brand": "Alpha"}
        self.assertEqual(build_params("lab_appointment_reminder_one_day_before", vals),
                         ["Devi", "CBC, Lipid", "10 December 2026", "9:30 AM", "-",
                          "Fasting 8h", "Alpha"])

    def test_no_param_contains_newline(self):
        vals = {"patient": "A", "test": "B", "time": "C", "location": "D", "brand": "E"}
        for p in build_params("sameday_lab_appointment_reminder", vals):
            self.assertNotIn("\n", p)


class SchedulerWiringTests(unittest.TestCase):
    def test_lab_visit_uses_catalog_template_and_params(self):
        import function_app as fa
        visit = {
            "visit_type": "LAB", "visit_id": "1", "patient_name": "Devi",
            "test_name": "CBC", "facility_name": "Alpha Hospital",
            "facility_location": "Hyderabad", "preparation_instructions": "Fasting 8h",
            "start_at": datetime(2026, 12, 10, 4, 0, tzinfo=timezone.utc),  # 9:30 IST
        }
        self.assertEqual(fa._template_for("D1", "LAB"), "lab_appointment_reminder_one_day_before")
        self.assertEqual(fa._template_for("H2", "LAB"), "sameday_lab_appointment_reminder")
        self.assertEqual(fa._build_params(visit, fa._template_for("D1", "LAB")),
                         ["Devi", "CBC", "10 December 2026", "9:30 AM", "Hyderabad",
                          "Fasting 8h", "Alpha Hospital"])
        self.assertEqual(fa._build_params(visit, fa._template_for("H2", "LAB")),
                         ["Devi", "CBC", "9:30 AM", "Hyderabad", "Alpha Hospital"])


if __name__ == "__main__":
    unittest.main()
