import unittest
from datetime import datetime, timedelta, timezone

from reminders import IST, due_stages, parse_stages, stages_for_visit

GRACE = timedelta(minutes=20)
UTC = timezone.utc


def ist(y, mo, d, h, mi=0):
    return datetime(y, mo, d, h, mi, tzinfo=IST)


class DueStages(unittest.TestCase):
    start = ist(2026, 12, 5, 10, 30)

    def test_parse(self):
        self.assertEqual(parse_stages("h2, d1"), ["D1", "H2"])
        with self.assertRaises(ValueError):
            parse_stages("D1,X9")

    def test_nothing_before_window(self):
        now = self.start - timedelta(hours=25)
        self.assertIsNone(due_stages(now, self.start, ["D1", "H2"], {}, GRACE).send)

    def test_d1_on_time(self):
        now = self.start - timedelta(hours=24) + timedelta(minutes=3)
        self.assertEqual(due_stages(now, self.start, ["D1", "H2"], {}, GRACE).send, "D1")

    def test_stale_after_grace(self):
        now = self.start - timedelta(hours=24) + timedelta(minutes=21)
        self.assertIsNone(due_stages(now, self.start, ["D1", "H2"], {}, GRACE).send)

    def test_already_sent(self):
        now = self.start - timedelta(hours=2) + timedelta(minutes=1)
        logged = {"H2": {"status": "SENT", "attempts": 1, "retryable": False}}
        self.assertIsNone(due_stages(now, self.start, ["D1", "H2"], logged, GRACE).send)

    def test_retry_failed_retryable(self):
        now = self.start - timedelta(hours=2) + timedelta(minutes=6)
        logged = {"H2": {"status": "FAILED", "attempts": 1, "retryable": True}}
        self.assertEqual(due_stages(now, self.start, ["H2"], logged, GRACE).send, "H2")

    def test_no_retry_permanent_or_exhausted(self):
        now = self.start - timedelta(hours=2) + timedelta(minutes=6)
        perm = {"H2": {"status": "FAILED", "attempts": 1, "retryable": False}}
        spent = {"H2": {"status": "FAILED", "attempts": 3, "retryable": True}}
        self.assertIsNone(due_stages(now, self.start, ["H2"], perm, GRACE).send)
        self.assertIsNone(due_stages(now, self.start, ["H2"], spent, GRACE).send)

    def test_overlap_sends_most_imminent_and_skips_earlier(self):
        # M30 and H1 windows overlap with a 40 min grace.
        g = timedelta(minutes=40)
        now = self.start - timedelta(minutes=25)
        d = due_stages(now, self.start, ["H1", "M30"], {}, g)
        self.assertEqual(d.send, "M30")
        self.assertEqual(d.skip, ["H1"])

    def test_visit_started(self):
        self.assertIsNone(due_stages(self.start + timedelta(minutes=1), self.start,
                                     ["M30"], {}, GRACE).send)

    def test_quiet_hours_shift_to_8am(self):
        # Visit 09:00 IST: H2 would be 07:00 (quiet) -> sent 08:00-08:20.
        start = ist(2026, 12, 5, 9, 0)
        self.assertIsNone(due_stages(ist(2026, 12, 5, 7, 5), start, ["H2"], {}, GRACE).send)
        self.assertEqual(due_stages(ist(2026, 12, 5, 8, 5), start, ["H2"], {}, GRACE).send, "H2")

    def test_quiet_hours_shift_past_visit_is_dropped(self):
        # Visit 08:00 IST: H2 (06:00) shifts to 08:00 == start -> never sent.
        start = ist(2026, 12, 5, 8, 0)
        self.assertIsNone(due_stages(ist(2026, 12, 5, 6, 5), start, ["H2"], {}, GRACE).send)
        self.assertIsNone(due_stages(ist(2026, 12, 5, 7, 59), start, ["H2"], {}, GRACE).send)

    def test_d1_in_evening_quiet_window_moves_to_next_morning(self):
        # Visit 22:00 IST: D1 at 22:00 previous day is quiet -> next day 08:00.
        start = ist(2026, 12, 5, 22, 0)
        self.assertIsNone(due_stages(ist(2026, 12, 4, 22, 5), start, ["D1"], {}, GRACE).send)
        self.assertEqual(due_stages(ist(2026, 12, 5, 8, 5), start, ["D1"], {}, GRACE).send, "D1")

    def test_utc_now_vs_ist_start(self):
        # 10:30 IST == 05:00 UTC; D1 window is 05:00 UTC the day before.
        now = datetime(2026, 12, 4, 5, 2, tzinfo=UTC)
        self.assertEqual(due_stages(now, self.start, ["D1"], {}, GRACE).send, "D1")


class TokenStages(unittest.TestCase):
    def test_token_doctor_only_d1(self):
        self.assertEqual(stages_for_visit(["D1", "H2", "H1", "M30"], "DOCTOR", "TOKEN"), ["D1"])
        self.assertEqual(stages_for_visit(["H2", "H1"], "DOCTOR", "TOKEN"), [])

    def test_slot_and_lab_keep_all_stages(self):
        self.assertEqual(stages_for_visit(["D1", "H2"], "DOCTOR", "SLOT"), ["D1", "H2"])
        self.assertEqual(stages_for_visit(["D1", "H2"], "DOCTOR", None), ["D1", "H2"])
        self.assertEqual(stages_for_visit(["D1", "H2"], "LAB", "TOKEN"), ["D1", "H2"])

    def test_token_d1_fires_day_before_and_h2_does_not(self):
        start = ist(2026, 12, 23, 9, 0)
        stages = stages_for_visit(["D1", "H2", "H1", "M30"], "DOCTOR", "TOKEN")
        self.assertEqual(due_stages(ist(2026, 12, 22, 9, 1), start, stages, {}, GRACE).send, "D1")
        # H2 two hours before would be eligible for a slot visit, but token gets only D1.
        self.assertIsNone(due_stages(ist(2026, 12, 23, 7, 1), start, stages, {}, GRACE).send)


if __name__ == "__main__":
    unittest.main()
