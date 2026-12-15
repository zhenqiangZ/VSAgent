from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools.bench_ui import compare_payloads  # noqa: E402


class BenchComparisonTests(unittest.TestCase):
    def test_reports_latency_and_widget_improvements(self) -> None:
        baseline = {
            "label": "main",
            "initial_load_ms": 100.0,
            "cached_load": {"p50_ms": 20.0, "p95_ms": 30.0},
            "topic_projection": {"p50_ms": 8.0, "p95_ms": 12.0},
            "headless_pane": {
                "rebuild_to_idle": {"p50_ms": 50.0, "p95_ms": 70.0},
                "topic_refresh_to_idle": {"p50_ms": 10.0, "p95_ms": 15.0},
                "scroll_to_idle": {"p50_ms": 5.0, "p95_ms": 8.0},
                "mounted_messages": 90,
                "mounted_widgets": 900,
            },
        }
        current = {
            "label": "optimized",
            "initial_load_ms": 80.0,
            "cached_load": {"p50_ms": 15.0, "p95_ms": 24.0},
            "topic_projection": {"p50_ms": 6.0, "p95_ms": 9.0},
            "headless_pane": {
                "rebuild_to_idle": {"p50_ms": 40.0, "p95_ms": 56.0},
                "topic_refresh_to_idle": {"p50_ms": 8.0, "p95_ms": 12.0},
                "scroll_to_idle": {"p50_ms": 4.0, "p95_ms": 6.0},
                "mounted_messages": 60,
                "mounted_widgets": 600,
            },
        }
        result = compare_payloads(baseline, current)
        self.assertEqual(result["baseline_label"], "main")
        self.assertEqual(result["current_label"], "optimized")
        self.assertTrue(result["comparable"])
        self.assertEqual(result["warnings"], [])
        rows = {item["metric"]: item for item in result["metrics"]}
        self.assertEqual(rows["initial_load_ms"]["improvement_percent"], 20.0)
        self.assertEqual(rows["pane.mounted_widgets"]["delta"], -300)
        self.assertEqual(rows["pane.rebuild.p95_ms"]["improvement_percent"], 20.0)

    def test_skips_metrics_missing_from_either_run(self) -> None:
        result = compare_payloads(
            {"label": "main", "cached_load": {"p50_ms": 10.0}},
            {"label": "optimized", "cached_load": {"p50_ms": None}},
        )
        self.assertEqual(result["metrics"], [])

    def test_marks_different_state_files_as_not_comparable(self) -> None:
        result = compare_payloads(
            {"state_fingerprint": "before", "session": "ses_1", "repeats": 10},
            {"state_fingerprint": "after", "session": "ses_1", "repeats": 10},
        )
        self.assertFalse(result["comparable"])
        self.assertIn("state_fingerprint 不一致", result["warnings"])

    def test_rejects_a_baseline_that_changed_during_measurement(self) -> None:
        result = compare_payloads(
            {"state_fingerprint": "same", "state_changed_during_run": True, "source_revision": "old"},
            {"state_fingerprint": "same", "state_changed_during_run": False, "source_revision": "new"},
        )
        self.assertFalse(result["comparable"])
        self.assertIn("基线或本次测量期间状态文件发生变化", result["warnings"])
        self.assertEqual(result["baseline_revision"], "old")
        self.assertEqual(result["current_revision"], "new")


if __name__ == "__main__":
    unittest.main()
