"""KPI calculations for the smart-bin wall.

The first half of this file is pure functions (numbers in, numbers out) so they
are easy to unit-test (see test_kpis.py). The second half loads data from the
SQLite database and prints a report:

    python kpis.py              # KPIs + stocktake for the latest simulator run
"""

from __future__ import annotations

import sqlite3
import time
from typing import Iterable, Sequence

import pandas as pd

# Sensor noise of the simulated load cells (grams, ±). Shared with simulator.py.
SENSOR_NOISE_G = 0.3
# A count error worth at least this many grams is too big to be drift: something extra is in the bin.
FOREIGN_OBJECT_MIN_G = 3.0


# ---------------------------------------------------------------------------
# Pure KPI functions
# ---------------------------------------------------------------------------
def inventory_accuracy(system_counts: Sequence[int], physical_counts: Sequence[int]) -> float:
    """Inventory accuracy (%) = bins where system count == physical count / bins counted x 100.

    Returns 0.0 when no bins were counted.
    """
    if len(system_counts) != len(physical_counts):
        raise ValueError("system_counts and physical_counts must have the same length")
    if not system_counts:
        return 0.0
    matches = sum(1 for s, p in zip(system_counts, physical_counts) if int(s) == int(p))
    return 100.0 * matches / len(system_counts)


def count_stockouts(event_types: Iterable[str]) -> int:
    """Number of stock-out events (a bin going from >0 to 0 parts)."""
    return sum(1 for e in event_types if e == "stock_out")


def picks_per_hour(pick_timestamps: Iterable[float], start_ts: float, now: float,
                   window_s: float = 3600.0) -> float:
    """Pick rate over the last `window_s` seconds (or since `start_ts` if that is shorter).

    picks/hour = picks in window / window length in hours
    """
    window_start = max(start_ts, now - window_s)
    span_h = (now - window_start) / 3600.0
    if span_h <= 0:
        return 0.0
    n = sum(1 for t in pick_timestamps if window_start <= t <= now)
    return n / span_h


def average_pick_size(pick_qtys: Iterable[int]) -> float:
    """Mean number of parts removed per pick (0.0 if there were no picks)."""
    qtys = list(pick_qtys)
    return sum(qtys) / len(qtys) if qtys else 0.0


def likely_mismatch_reason(system_count: int, physical_count: int, unit_weight_g: float,
                           noise_g: float = SENSOR_NOISE_G) -> str:
    """Best guess at *why* the weight-based count differs from the physical count.

    It reasons about the mass error: (system - physical) x unit weight.
    """
    if system_count == physical_count:
        return ""
    mass_error_g = (system_count - physical_count) * unit_weight_g
    if mass_error_g >= FOREIGN_OBJECT_MIN_G:
        return f"Extra mass on scale (+{mass_error_g:.1f} g): foreign object or wrong part in bin"
    if mass_error_g <= -FOREIGN_OBJECT_MIN_G:
        return f"Missing mass ({mass_error_g:.1f} g): negative drift or wrong tare - recalibrate"
    if unit_weight_g < 2 * noise_g:
        return (f"Unit weight too small ({unit_weight_g} g) vs sensor noise (+/-{noise_g} g): "
                "cannot resolve single parts")
    return f"Small weight offset ({mass_error_g:+.1f} g): likely load-cell drift - re-tare"


def stocktake(df: pd.DataFrame) -> tuple[pd.DataFrame, float]:
    """Compare the system (weight) count with a physical count for each bin.

    `df` needs columns: bin_id, count (system), physical_count, unit_weight_g.
    Returns (table with match/difference/likely_reason columns, accuracy %).
    """
    out = df.copy()
    out["difference"] = out["count"] - out["physical_count"]
    out["match"] = out["difference"] == 0
    out["likely_reason"] = [
        likely_mismatch_reason(int(s), int(p), float(u))
        for s, p, u in zip(out["count"], out["physical_count"], out["unit_weight_g"])
    ]
    acc = inventory_accuracy(out["count"].tolist(), out["physical_count"].tolist())
    return out, acc


# ---------------------------------------------------------------------------
# Database helpers
# ---------------------------------------------------------------------------
def latest_run_id(conn: sqlite3.Connection) -> str | None:
    row = conn.execute("SELECT run_id FROM readings ORDER BY ts DESC LIMIT 1").fetchone()
    return row[0] if row else None


def load_stocktake_input(conn: sqlite3.Connection, bins: pd.DataFrame, run_id: str) -> pd.DataFrame:
    """Latest reading per bin, with the simulator's true quantity as the 'physical count'.

    In a real workshop the physical count comes from a person counting the bin;
    here the simulator knows the truth, so we use that instead.
    """
    latest = pd.read_sql_query(
        """SELECT r.bin_id, r.count, r.true_qty AS physical_count, r.status, r.confidence, r.ts
           FROM readings r
           JOIN (SELECT bin_id, MAX(ts) AS ts FROM readings WHERE run_id = ? GROUP BY bin_id) m
             ON r.bin_id = m.bin_id AND r.ts = m.ts
           WHERE r.run_id = ?""",
        conn, params=(run_id, run_id))
    return latest.merge(bins[["bin_id", "sku", "location", "unit_weight_g"]], on="bin_id")


def report(conn: sqlite3.Connection, bins: pd.DataFrame) -> None:
    """Print all KPIs for the latest run."""
    run_id = latest_run_id(conn)
    if run_id is None:
        print("No data yet - run `python simulator.py --demo` first.")
        return
    ev = pd.read_sql_query("SELECT * FROM events WHERE run_id = ?", conn, params=(run_id,))
    start_ts = conn.execute("SELECT MIN(ts) FROM readings WHERE run_id = ?", (run_id,)).fetchone()[0]
    end_ts = conn.execute("SELECT MAX(ts) FROM readings WHERE run_id = ?", (run_id,)).fetchone()[0]
    picks = ev[ev["type"] == "pick"]

    table, acc = stocktake(load_stocktake_input(conn, bins, run_id))
    print(f"Run {run_id}  ({(end_ts - start_ts) / 60:.1f} min of data)")
    print(f"  Stock-outs:          {count_stockouts(ev['type'])}")
    print(f"  Picks per hour:      {picks_per_hour(picks['ts'], start_ts, end_ts):.0f}")
    print(f"  Average pick size:   {average_pick_size(picks['qty']):.1f} parts")
    print(f"  Inventory accuracy:  {acc:.0f}%  (stocktake of latest readings)\n")
    cols = ["bin_id", "sku", "count", "physical_count", "difference", "likely_reason"]
    with pd.option_context("display.width", 200, "display.max_colwidth", 90):
        print(table[cols].to_string(index=False))


if __name__ == "__main__":
    from common import BINS_CSV, open_db

    report(open_db(), pd.read_csv(BINS_CSV))
