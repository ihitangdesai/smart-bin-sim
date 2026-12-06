"""Unit tests for kpis.py.  Run:  pytest -q"""

import pandas as pd
import pytest

import kpis


class TestInventoryAccuracy:
    def test_all_match(self):
        assert kpis.inventory_accuracy([10, 20, 30], [10, 20, 30]) == 100.0

    def test_partial_match(self):
        # 3 of 4 bins match -> 75 %
        assert kpis.inventory_accuracy([10, 20, 30, 5], [10, 20, 31, 5]) == 75.0

    def test_no_bins_counted(self):
        assert kpis.inventory_accuracy([], []) == 0.0

    def test_length_mismatch_raises(self):
        with pytest.raises(ValueError):
            kpis.inventory_accuracy([1, 2], [1])


def test_count_stockouts():
    assert kpis.count_stockouts(["pick", "stock_out", "low_stock", "stock_out"]) == 2
    assert kpis.count_stockouts([]) == 0


class TestPicksPerHour:
    def test_rate_over_short_session(self):
        # 6 picks in the first 30 minutes of a session -> 12 picks/hour
        start = 1_000.0
        picks = [start + i * 300 for i in range(6)]
        assert kpis.picks_per_hour(picks, start_ts=start, now=start + 1800) == pytest.approx(12.0)

    def test_only_last_hour_counts(self):
        # session 2 h long; 10 picks in hour 1, 4 in hour 2 -> 4 picks/hour
        start, now = 0.0, 7200.0
        picks = [100.0 * i for i in range(10)] + [4000.0, 5000.0, 6000.0, 7000.0]
        assert kpis.picks_per_hour(picks, start, now) == pytest.approx(4.0)

    def test_zero_span(self):
        assert kpis.picks_per_hour([5.0], start_ts=5.0, now=5.0) == 0.0


def test_average_pick_size():
    assert kpis.average_pick_size([2, 4, 6]) == 4.0
    assert kpis.average_pick_size([]) == 0.0


class TestMismatchReason:
    def test_match_has_no_reason(self):
        assert kpis.likely_mismatch_reason(10, 10, 1.2) == ""

    def test_foreign_object(self):
        # system thinks 10 bearings too many: +120 g of extra mass
        assert "foreign object" in kpis.likely_mismatch_reason(35, 25, 12.0)

    def test_unit_weight_too_small(self):
        # washer 0.4 g < 2 x 0.3 g noise
        assert "too small" in kpis.likely_mismatch_reason(198, 200, 0.4)

    def test_drift(self):
        # bolt off by one: 1.2 g offset, bolt weight is well above the noise
        assert "drift" in kpis.likely_mismatch_reason(101, 100, 1.2)

    def test_missing_mass(self):
        assert "Missing mass" in kpis.likely_mismatch_reason(20, 25, 12.0)


def test_stocktake_table():
    df = pd.DataFrame({"bin_id": ["B01", "B02"], "count": [50, 30],
                       "physical_count": [50, 25], "unit_weight_g": [1.2, 12.0]})
    table, acc = kpis.stocktake(df)
    assert acc == 50.0
    assert table["match"].tolist() == [True, False]
    assert table["difference"].tolist() == [0, 5]
    assert "foreign object" in table.loc[1, "likely_reason"]
