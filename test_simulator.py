"""Unit tests for the weighing logic in simulator.py.  Run:  pytest -q"""

import random

import pytest

from simulator import LoadCell, classify, weight_to_count


class TestWeightToCount:
    def test_exact_weight(self):
        # 85 g tare + 50 bolts x 1.2 g = 145 g
        count, confidence, net = weight_to_count(145.0, 85.0, 1.2)
        assert count == 50 and confidence == 1.0 and net == pytest.approx(60.0)

    def test_small_noise_still_counts_right(self):
        count, confidence, _ = weight_to_count(145.2, 85.0, 1.2)
        assert count == 50 and confidence > 0.6

    def test_half_way_is_uncertain(self):
        # 50.5 bolts worth of weight: could be 50 or 51
        _, confidence, _ = weight_to_count(85.0 + 50.5 * 1.2, 85.0, 1.2)
        assert confidence == pytest.approx(0.0, abs=0.01)

    def test_light_part_is_flagged(self):
        # washer 0.4 g: noise (±0.3 g) > half a unit -> confidence capped
        _, confidence, _ = weight_to_count(70.0 + 200 * 0.4, 70.0, 0.4)
        assert confidence <= 0.3

    def test_never_negative(self):
        count, confidence, _ = weight_to_count(60.0, 85.0, 1.2)
        assert count == 0 and confidence == 0.0


def test_classify_priority():
    assert classify(0, 10, 1.0) == "OUT"
    assert classify(5, 10, 0.1) == "LOW"     # LOW wins over CHECK
    assert classify(50, 10, 0.1) == "CHECK"
    assert classify(50, 10, 0.9) == "OK"


def test_calibration_recovers_true_weight():
    cell = LoadCell(random.Random(42), noise_g=0.3, drift_rate_g=0.0)
    before = cell.to_grams(cell.read_counts(500.0))
    cell.calibrate(ref_mass_g=200.0)
    after = cell.to_grams(cell.read_counts(500.0))
    assert abs(before - 500.0) > 5          # uncalibrated: badly off
    assert after == pytest.approx(500.0, abs=0.5)  # calibrated: within noise
