"""Settings shared by the simulator, the dashboard and the KPI script.

Keeping these in one place guarantees that the publisher (simulator) and the
subscriber (dashboard) agree on broker, topic names and database location.
"""

from __future__ import annotations

import secrets
import sqlite3
from pathlib import Path

HERE = Path(__file__).resolve().parent

# --- MQTT -------------------------------------------------------------------
DEFAULT_BROKER = "test.mosquitto.org"  # free public broker; use "localhost" for a local Mosquitto
DEFAULT_PORT = 1883

SITE_FILE = HERE / ".site_id"


def get_site_id() -> str:
    """Return a random ID that makes our topics unique on a public broker.

    It is generated once and stored in `.site_id`, so the simulator and the
    dashboard (two separate processes) both use the same value.
    """
    if not SITE_FILE.exists():
        SITE_FILE.write_text(secrets.token_hex(3), encoding="utf-8")  # e.g. "a3f9c1"
    return SITE_FILE.read_text(encoding="utf-8").strip()


def topic_root() -> str:
    """Root of all our topics, e.g. 'smartbin-a3f9c1/workshop/wall-a'."""
    return f"smartbin-{get_site_id()}/workshop/wall-a"


def state_topic(bin_id: str) -> str:
    return f"{topic_root()}/bin/{bin_id}/state"


def event_topic(bin_id: str) -> str:
    return f"{topic_root()}/bin/{bin_id}/event"


def gateway_topic() -> str:
    """'online' / 'offline' status of the wall's edge gateway (uses MQTT Last Will)."""
    return f"{topic_root()}/gateway/status"


# --- Local storage ----------------------------------------------------------
DB_PATH = HERE / "smartbin.db"
BINS_CSV = HERE / "bins.csv"

SCHEMA = """
CREATE TABLE IF NOT EXISTS readings (
    run_id TEXT, ts REAL, bin_id TEXT,
    raw_weight_g REAL, net_weight_g REAL, count INTEGER,
    confidence REAL, status TEXT,
    true_qty INTEGER          -- SIMULATION ONLY: the 'physical' truth used for stocktakes
);
CREATE TABLE IF NOT EXISTS events (
    run_id TEXT, ts REAL, bin_id TEXT, type TEXT, qty INTEGER, count_after INTEGER, message TEXT
);
CREATE TABLE IF NOT EXISTS calibrations (
    run_id TEXT, ts REAL, bin_id TEXT,
    zero_counts REAL, ref_mass_g REAL, ref_counts REAL, scale_g_per_count REAL
);
CREATE INDEX IF NOT EXISTS idx_readings ON readings (run_id, bin_id, ts);
CREATE INDEX IF NOT EXISTS idx_events ON events (run_id, ts);
"""


def open_db(path: Path = DB_PATH) -> sqlite3.Connection:
    """Open (and create if needed) the SQLite database.

    WAL mode lets the dashboard read while the simulator is writing.
    """
    conn = sqlite3.connect(path, timeout=10, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    return conn
