"""run_budget.posts_due_this_run sözleşme testleri.

Politika (kaçırılan aralıklar nasıl sayılır) değişebilir; buradaki testler her
geçerli politikanın uyması gereken sınırları sabitler.
"""

import unittest
from datetime import datetime, timedelta, timezone

from run_budget import posts_due_this_run

NOW = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)


class TestPostsDueBounds(unittest.TestCase):
    def due(self, last, interval=60, max_posts=3):
        return posts_due_this_run(last, NOW, interval, max_posts)

    def test_always_at_least_one_attempt(self):
        """Tetiklenen koşu en az bir yayın dener (mevcut davranış korunur)."""
        self.assertGreaterEqual(self.due(NOW - timedelta(minutes=5)), 1)
        self.assertGreaterEqual(self.due(NOW), 1)

    def test_never_exceeds_cap(self):
        for hours in (0, 1, 3, 10, 48, 24 * 30):
            with self.subTest(hours=hours):
                self.assertLessEqual(self.due(NOW - timedelta(hours=hours)), 3)

    def test_no_history_is_bounded(self):
        self.assertIn(self.due(None), range(1, 4))

    def test_clock_skew_future_timestamp_is_safe(self):
        """Son yayın 'gelecekte' görünse bile (saat kayması) sonuç sınırlar içinde kalır."""
        self.assertIn(self.due(NOW + timedelta(hours=2)), range(1, 4))

    def test_cap_of_one_means_single_post(self):
        self.assertEqual(self.due(NOW - timedelta(days=2), max_posts=1), 1)


class TestCatchUpPolicy(unittest.TestCase):
    def test_counts_whole_missed_intervals(self):
        last = NOW - timedelta(hours=2, minutes=30)
        self.assertEqual(posts_due_this_run(last, NOW, 60, 3), 2)

    def test_long_gap_is_capped(self):
        self.assertEqual(posts_due_this_run(NOW - timedelta(hours=18), NOW, 60, 3), 3)

    def test_interval_setting_changes_pace(self):
        last = NOW - timedelta(hours=4)
        self.assertEqual(posts_due_this_run(last, NOW, 120, 5), 2)


if __name__ == "__main__":
    unittest.main()
