"""Meta-tests for scripts/measure_turn_latency.py (L2, LATENCY_OPTIMIZATION_PLAN.md).

Only the pure helpers are tested hermetically — the timing run needs a live
backend with a configured model (the coordinator runs the script itself).
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = ROOT / "scripts" / "measure_turn_latency.py"


def _load_mod():
    spec = importlib.util.spec_from_file_location("measure_turn_latency", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


mtl = _load_mod()


class TestQuantile:
    def test_empty(self):
        assert mtl.quantile([], 0.95) is None

    def test_single(self):
        assert mtl.quantile([7.0], 0.95) == 7.0

    def test_median_of_odd(self):
        assert mtl.quantile([1.0, 2.0, 3.0], 0.5) == 2.0

    def test_interpolation(self):
        assert mtl.quantile([0.0, 10.0], 0.95) == pytest.approx(9.5)

    def test_p95_of_ten(self):
        values = [float(i) for i in range(1, 11)]  # 1..10
        assert mtl.quantile(values, 0.95) == pytest.approx(9.55)

    def test_invalid_q(self):
        with pytest.raises(ValueError):
            mtl.quantile([1.0], 1.5)


class TestSummarize:
    def test_summary_reports_p95_and_pass(self):
        s = mtl.summarize([5.0, 6.0, 7.0, 8.0, 30.0], target_s=40.0)
        assert s["turns"] == 5
        assert s["min_s"] == 5.0
        assert s["median_s"] == 7.0
        assert s["max_s"] == 30.0
        assert s["p95_s"] == pytest.approx(25.6)
        assert s["p95_within_target"] is True

    def test_summary_fails_when_p95_over_target(self):
        s = mtl.summarize([30.0, 45.0, 50.0, 55.0, 60.0], target_s=40.0)
        assert s["p95_within_target"] is False

    def test_empty(self):
        s = mtl.summarize([], target_s=40.0)
        assert s["turns"] == 0
        assert s["p95_s"] is None
        assert s["p95_within_target"] is False
