"""Koşular arası kaynak kesintisi sayacı ve uyarı entegrasyonu (gerçek gh çağrısı yok)."""

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from scripts import source_health_alert, source_outages
from scripts.source_outages import OUTAGE_ALERT_RUNS, empty_state, load_state, save_state, track_outages

T0 = datetime(2026, 12, 15, 8, 0, tzinfo=timezone.utc)


def snap(**sources):
    return {"sources": sources}


def failing(reason="timeout"):
    return {"total_successes": 0, "total_failures": 1, "permanent": False, "last_failure_reason": reason}


def healthy():
    return {"total_successes": 1, "total_failures": 0, "permanent": False}


def run_hours(state, count, **sources):
    alerts = {}
    for hour in range(count):
        state, alerts, _ = track_outages(state, [snap(**sources)], T0 + timedelta(hours=hour))
    return state, alerts


class TestTrackOutages(unittest.TestCase):
    def test_transient_failures_accumulate_across_runs_and_alert_at_threshold(self):
        state, alerts = run_hours(empty_state(), OUTAGE_ALERT_RUNS - 1, smk=failing())
        self.assertEqual(state["sources"]["smk"]["failed_runs"], OUTAGE_ALERT_RUNS - 1)
        self.assertEqual(alerts, {})

        state, alerts = run_hours(state, 1, smk=failing("connection_error"))
        record = alerts["smk"]
        self.assertEqual(record["failed_runs"], OUTAGE_ALERT_RUNS)
        self.assertEqual(record["since"], T0.isoformat())
        self.assertEqual(record["last_reason"], "connection_error")

    def test_success_anywhere_in_the_job_resets_the_source(self):
        state, _ = run_hours(empty_state(), 3, smk=failing())
        state, alerts, succeeded = track_outages(
            state, [snap(smk=failing()), snap(smk=healthy())], T0 + timedelta(hours=3),
        )
        self.assertNotIn("smk", state["sources"])
        self.assertEqual(alerts, {})
        self.assertIn("smk", succeeded)

    def test_source_not_attempted_keeps_its_count(self):
        state, _ = run_hours(empty_state(), 2, smk=failing())
        state, _, _ = track_outages(state, [snap(met=healthy())], T0 + timedelta(hours=2))
        self.assertEqual(state["sources"]["smk"]["failed_runs"], 2)

    def test_several_invocations_in_one_job_count_once(self):
        state, _, _ = track_outages(empty_state(), [snap(smk=failing())] * 3, T0)
        self.assertEqual(state["sources"]["smk"]["failed_runs"], 1)

    def test_permanent_failures_are_left_to_the_existing_alert(self):
        state, _ = run_hours(empty_state(), 2, met=failing())
        permanent = {**failing("http_410"), "permanent": True}
        state, alerts, _ = track_outages(state, [snap(met=permanent)], T0)
        self.assertNotIn("met", state["sources"])
        self.assertEqual(alerts, {})

    def test_state_round_trips_and_bad_files_start_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "source_outages.json"
            self.assertEqual(load_state(path), empty_state())
            state, _ = run_hours(empty_state(), 2, smk=failing())
            save_state(state, path)
            self.assertEqual(load_state(path), state)

            path.write_text("{not json", encoding="utf-8")
            self.assertEqual(load_state(path), empty_state())
            path.write_text(json.dumps({"sources": []}), encoding="utf-8")
            self.assertEqual(load_state(path), empty_state())

    def test_shipped_state_file_is_valid(self):
        state = load_state(source_outages.DEFAULT_PATH)
        self.assertEqual(state["schema_version"], source_outages.SCHEMA_VERSION)
        self.assertIsInstance(state["sources"], dict)


class TestAlertIntegration(unittest.TestCase):
    """main(): sayaç kalıcılaşır, eşikte bir kez issue açılır, başarıda kapanır."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.health_dir = self.root / "health"
        self.health_dir.mkdir()
        self.state_path = self.root / "source_outages.json"
        self.open_issues = {}
        self.calls = []

    def _gh(self, *args):
        self.calls.append(args)
        if args[:2] == ("issue", "list"):
            return json.dumps([{"title": t, "number": n} for t, n in self.open_issues.items()])
        if args[:2] == ("issue", "create"):
            self.open_issues[args[args.index("--title") + 1]] = 100 + len(self.open_issues)
        return ""

    def _run_job(self, **sources):
        for old in self.health_dir.glob("*.json"):
            old.unlink()
        (self.health_dir / "health-1.json").write_text(json.dumps(snap(**sources)), encoding="utf-8")
        with patch.object(source_health_alert, "_gh", side_effect=self._gh):
            return source_health_alert.main(self.health_dir, self.state_path)

    def _created_titles(self):
        return [c[c.index("--title") + 1] for c in self.calls if c[:2] == ("issue", "create")]

    def test_outage_issue_opens_once_and_closes_on_recovery(self):
        for _ in range(OUTAGE_ALERT_RUNS - 1):
            self._run_job(smk=failing())
        self.assertEqual(self._created_titles(), [])
        self.assertEqual(load_state(self.state_path)["sources"]["smk"]["failed_runs"], OUTAGE_ALERT_RUNS - 1)

        self._run_job(smk=failing())
        self._run_job(smk=failing())
        self.assertEqual(self._created_titles(), ["Kaynak erişilemiyor: smk"])

        self._run_job(smk=healthy())
        closes = [c for c in self.calls if c[:2] == ("issue", "close")]
        self.assertEqual(len(closes), 1)
        self.assertEqual(load_state(self.state_path)["sources"], {})

    def test_github_failure_does_not_lose_the_count(self):
        def broken(*args):
            raise RuntimeError("gh unavailable")

        for _ in range(OUTAGE_ALERT_RUNS):
            (self.health_dir / "health-1.json").write_text(json.dumps(snap(smk=failing())), encoding="utf-8")
            with patch.object(source_health_alert, "_gh", side_effect=broken):
                try:
                    source_health_alert.main(self.health_dir, self.state_path)
                except RuntimeError:
                    pass
        self.assertEqual(load_state(self.state_path)["sources"]["smk"]["failed_runs"], OUTAGE_ALERT_RUNS)

    def test_job_without_health_files_makes_no_github_calls(self):
        # run_budget 0 yayın verdiğinde main.py çalışmaz ve health dosyası oluşmaz.
        with patch.object(source_health_alert, "_gh", side_effect=self._gh):
            source_health_alert.main(self.health_dir, self.state_path)
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
