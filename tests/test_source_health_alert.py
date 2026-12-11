"""scripts/source_health_alert.py karar mantığı testleri (gh çağrısı yok)."""

import unittest

from scripts.source_health_alert import TITLE_PREFIX, plan_alerts


def snap(**sources):
    return {"sources": sources}


class TestPlanAlerts(unittest.TestCase):
    def test_permanent_failure_opens_issue_with_reason(self):
        to_open, to_close = plan_alerts([snap(met={"permanent": True, "last_failure_reason": "http_410"})])
        self.assertEqual(to_open, {"met": "http_410"})
        self.assertEqual(to_close, set())

    def test_success_without_permanent_failure_closes(self):
        to_open, to_close = plan_alerts([snap(met={"permanent": False, "total_successes": 2})])
        self.assertEqual(to_open, {})
        self.assertEqual(to_close, {"met"})

    def test_permanent_in_any_run_wins_over_success_in_another(self):
        to_open, to_close = plan_alerts([
            snap(met={"permanent": False, "total_successes": 1}),
            snap(met={"permanent": True, "last_failure_reason": "http_410"}),
        ])
        self.assertIn("met", to_open)
        self.assertNotIn("met", to_close)

    def test_transient_failures_touch_nothing(self):
        to_open, to_close = plan_alerts([snap(smk={"permanent": False, "total_successes": 0, "total_failures": 3})])
        self.assertEqual((to_open, to_close), ({}, set()))

    def test_title_prefix_is_stable(self):
        """Açık issue eşleştirmesi başlığa dayanır; değişirse mükerrer issue açılır."""
        self.assertEqual(TITLE_PREFIX, "Kaynak arızası: ")


if __name__ == "__main__":
    unittest.main()
