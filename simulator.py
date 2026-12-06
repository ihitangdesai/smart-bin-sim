"""Smart-bin wall simulator: weighing bins -> edge logic -> MQTT + SQLite.

What a real system has            What this file simulates
-------------------------         --------------------------------------------
Load cell + HX711 ADC             LoadCell: raw ADC counts with gain, offset,
                                  noise and slow drift
Edge firmware (ESP32/gateway)     weight_to_count(), SmartBin status/events,
                                  calibrate(), local buffering while offline
MQTT uplink to the cloud          MqttLink (paho-mqtt, auto-reconnect)
Local storage                     Storage (SQLite: readings, events, calibrations)

Run:
    python simulator.py --demo              # fast: alerts within ~1 minute
    python simulator.py                     # realistic pace
    python simulator.py --broker localhost  # use a local Mosquitto broker
    python simulator.py --demo --outage     # also simulate a 20 s network outage
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import random
import statistics
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone

import paho.mqtt.client as mqtt

import common
from kpis import SENSOR_NOISE_G

log = logging.getLogger("simulator")

# A bin whose count confidence is below this is flagged CHECK.
CONFIDENCE_THRESHOLD = 0.4
# A weight change bigger than this with no pick/restock is "unexplained" (≈3x noise).
ANOMALY_THRESHOLD_G = 1.0


# ---------------------------------------------------------------------------
# Simulation speed profiles
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Profile:
    """How fast things happen. Probabilities are per bin, per tick."""
    interval_s: float          # seconds between readings
    p_pick: float              # chance someone picks from a bin
    p_restock_when_low: float  # chance a LOW/empty bin gets refilled (operator reaction time)
    p_foreign_object: float    # chance something lands in the bin (a dropped tool, a glove...)
    drift_scale: float         # multiplies load-cell drift


NORMAL = Profile(interval_s=3.0, p_pick=0.10, p_restock_when_low=0.02, p_foreign_object=0.002, drift_scale=0.3)
DEMO = Profile(interval_s=1.0, p_pick=0.35, p_restock_when_low=0.05, p_foreign_object=0.01, drift_scale=1.5)


# ---------------------------------------------------------------------------
# Sensor model
# ---------------------------------------------------------------------------
class LoadCell:
    """A load cell + 24-bit ADC (like an HX711) that outputs raw 'counts', not grams.

    Every physical cell has a slightly different gain and offset, which is why
    calibrate() is needed. The reading also has random noise (±noise_g) and a
    slow drift (temperature, creep of the metal under load).
    """

    NOMINAL_COUNTS_PER_G = 420.0  # datasheet value; the real one differs by a few %

    def __init__(self, rng: random.Random, noise_g: float, drift_rate_g: float):
        self.rng = rng
        self._gain = self.NOMINAL_COUNTS_PER_G * rng.uniform(0.97, 1.03)  # unknown to the edge
        self._offset = rng.uniform(-20_000, 20_000)                       # unknown to the edge
        self.noise_g = noise_g
        self.drift_rate_g = drift_rate_g  # systematic drift per tick (can be + or -)
        self.drift_g = 0.0
        # Before calibration the edge only knows the datasheet values:
        self.zero_counts = 0.0
        self.scale_g_per_count = 1.0 / self.NOMINAL_COUNTS_PER_G

    def step(self) -> None:
        """Advance drift by one tick: a steady creep plus a small random walk."""
        self.drift_g += self.drift_rate_g + self.rng.gauss(0, abs(self.drift_rate_g) / 2)
        self.drift_g = max(-5.0, min(5.0, self.drift_g))

    def read_counts(self, mass_g: float) -> float:
        """Raw ADC output for a given mass on the platform."""
        noise = self.rng.uniform(-self.noise_g, self.noise_g)
        return self._offset + self._gain * (mass_g + self.drift_g + noise)

    def to_grams(self, counts: float) -> float:
        """Convert raw counts to grams using the current calibration."""
        return (counts - self.zero_counts) * self.scale_g_per_count

    def calibrate(self, ref_mass_g: float = 200.0, samples: int = 10) -> dict:
        """Two-point calibration: tare (empty platform) + a known reference mass.

        1. Remove the bin, average a few readings  -> zero_counts (the offset)
        2. Put a certified reference mass on it    -> ref_counts
        3. scale = ref_mass / (ref_counts - zero_counts)   [grams per count]
        Averaging several samples reduces the effect of noise. Because the zero
        is measured *now*, any drift accumulated so far is also removed.
        """
        zero = statistics.fmean(self.read_counts(0.0) for _ in range(samples))
        ref = statistics.fmean(self.read_counts(ref_mass_g) for _ in range(samples))
        self.zero_counts = zero
        self.scale_g_per_count = ref_mass_g / (ref - zero)
        return {"zero_counts": round(zero, 1), "ref_mass_g": ref_mass_g,
                "ref_counts": round(ref, 1), "scale_g_per_count": self.scale_g_per_count}


def weight_to_count(gross_g: float, tare_g: float, unit_weight_g: float,
                    noise_g: float = SENSOR_NOISE_G) -> tuple[int, float, float]:
    """Turn a gross weight into a part count, with a confidence score.

    count      = round((gross - tare) / unit_weight)
    confidence = 1.0 when the weight is exactly a whole number of parts,
                 0.0 when it is exactly half-way between two counts.
    If the sensor noise is bigger than half a part, single parts cannot be
    resolved at all, so confidence is capped at 0.3 (the M3 washer case).
    Returns (count, confidence, net_weight_g).
    """
    net = gross_g - tare_g
    exact = net / unit_weight_g
    nearest = round(exact)
    confidence = 1.0 - 2.0 * abs(exact - nearest)
    if noise_g > unit_weight_g / 2:
        confidence = min(confidence, 0.3)
    if net < -3 * noise_g:  # clearly negative weight: bin missing or tare wrong
        confidence = 0.0
    return max(0, nearest), round(confidence, 2), net


def classify(count: int, min_stock: int, confidence: float) -> str:
    """Status shown on the dashboard: OUT > LOW > CHECK > OK."""
    if count <= 0:
        return "OUT"
    if count <= min_stock:
        return "LOW"
    if confidence < CONFIDENCE_THRESHOLD:
        return "CHECK"
    return "OK"


# ---------------------------------------------------------------------------
# A bin on the wall
# ---------------------------------------------------------------------------
@dataclass
class BinConfig:
    """One row of bins.csv (master data)."""
    bin_id: str
    location: str
    sku: str
    description: str
    unit_weight_g: float
    tare_weight_g: float
    min_stock: int
    start_qty: int


def load_bins(path=common.BINS_CSV) -> list[BinConfig]:
    """Read master data from bins.csv."""
    with open(path, newline="", encoding="utf-8") as f:
        return [BinConfig(r["bin_id"], r["location"], r["sku"], r["description"],
                          float(r["unit_weight_g"]), float(r["tare_weight_g"]),
                          int(r["min_stock"]), int(r["start_qty"]))
                for r in csv.DictReader(f)]


class SmartBin:
    """One weighing bin: the physical truth plus what the edge can measure."""

    def __init__(self, cfg: BinConfig, profile: Profile, rng: random.Random):
        self.cfg, self.profile, self.rng = cfg, profile, rng
        drift_rate = rng.uniform(-0.01, 0.01) * profile.drift_scale
        self.cell = LoadCell(rng, SENSOR_NOISE_G, drift_rate)
        self.true_qty = cfg.start_qty     # SIMULATION ONLY - the edge can't see this
        self.foreign_g = 0.0              # mass of an unexpected object in the bin
        self._foreign_ticks = 0
        self.last: dict | None = None     # previous reading
        self._alerted = set()             # alerts already sent since the last restock

    def measure(self) -> dict:
        """Take one reading, exactly as the edge device would."""
        c = self.cfg
        mass = c.tare_weight_g + self.true_qty * c.unit_weight_g + self.foreign_g
        raw_g = self.cell.to_grams(self.cell.read_counts(mass))
        count, confidence, net = weight_to_count(raw_g, c.tare_weight_g, c.unit_weight_g)
        now = time.time()
        return {
            "bin_id": c.bin_id, "location": c.location, "sku": c.sku, "description": c.description,
            "timestamp": datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="seconds"),
            "ts": now,
            "raw_weight_g": round(raw_g, 2), "net_weight_g": round(net, 2),
            "count": count, "confidence": confidence,
            "status": classify(count, c.min_stock, confidence),
            "min_stock": c.min_stock,
        }

    def _event(self, reading: dict, etype: str, qty: int, message: str) -> dict:
        return {"bin_id": self.cfg.bin_id, "sku": self.cfg.sku, "location": self.cfg.location,
                "timestamp": reading["timestamp"], "ts": reading["ts"], "type": etype,
                "qty": qty, "count_after": reading["count"], "message": message}

    def tick(self) -> tuple[dict, list[dict]]:
        """Advance the simulation by one step. Returns (reading, events)."""
        p, rng, c = self.profile, self.rng, self.cfg
        self.cell.step()

        # 1. Foreign objects: rarely something lands in the bin, then gets removed later.
        if self._foreign_ticks > 0:
            self._foreign_ticks -= 1
            if self._foreign_ticks == 0:
                self.foreign_g = 0.0
        elif rng.random() < p.p_foreign_object:
            self.foreign_g = rng.uniform(3.0, 25.0)
            self._foreign_ticks = rng.randint(10, 40)

        # 2. Operator actions: a pick, or a restock when the bin is running low.
        action, taken, added = None, 0, 0
        if self.true_qty > 0 and rng.random() < p.p_pick:
            taken = min(rng.randint(1, 10), self.true_qty)
            self.true_qty -= taken
            action = "pick"
        elif self.true_qty <= c.min_stock and rng.random() < p.p_restock_when_low:
            added = c.start_qty - self.true_qty
            self.true_qty = c.start_qty
            action = "restock"

        # 3. Measure and turn changes into events.
        r = self.measure()
        events: list[dict] = []
        prev = self.last
        if prev is not None:
            delta = r["count"] - prev["count"]
            if action == "pick":
                # The edge sees a disturbance, waits for the weight to settle,
                # then works out how many parts left from the weight difference.
                if delta < 0:
                    events.append(self._event(r, "pick", -delta, f"Picked {-delta} x {c.sku}"))
                else:
                    events.append(self._event(r, "anomaly", 0,
                                              "Pick detected but weight change too small to count"))
            elif action == "restock":
                # Restocks are confirmed by the operator (e.g. scanning the delivery).
                events.append(self._event(r, "restock", added, f"Restocked +{added} x {c.sku}"))
                self._alerted.clear()
            elif abs(r["net_weight_g"] - prev["net_weight_g"]) > ANOMALY_THRESHOLD_G:
                diff = r["net_weight_g"] - prev["net_weight_g"]
                events.append(self._event(r, "anomaly", 0,
                                          f"Unexplained weight change {diff:+.1f} g (foreign object?)"))
                if r["status"] != "OUT":
                    r["status"] = "CHECK"

        # 4. Stock alerts, sent once each until the bin is restocked.
        if r["count"] <= 0 and "stock_out" not in self._alerted:
            events.append(self._event(r, "stock_out", 0, f"STOCK-OUT: {c.description} at {c.location}"))
            self._alerted.update({"stock_out", "low_stock"})
        elif 0 < r["count"] <= c.min_stock and "low_stock" not in self._alerted:
            events.append(self._event(r, "low_stock", r["count"],
                                      f"Low stock: {r['count']} left (min {c.min_stock})"))
            self._alerted.add("low_stock")

        self.last = r
        return r, events


# ---------------------------------------------------------------------------
# MQTT uplink with offline buffer
# ---------------------------------------------------------------------------
class MqttLink:
    """Publishes JSON to MQTT. If the connection is down, messages are kept in a
    local buffer and sent (in order, with their original timestamps) once it is back.
    paho-mqtt's background thread reconnects automatically after a drop.
    """

    def __init__(self, broker: str, port: int, max_buffer: int = 50_000):
        self.broker, self.port = broker, port
        self.buffer: deque[tuple[str, str, bool]] = deque(maxlen=max_buffer)  # oldest dropped if full
        self.connected = threading.Event()
        self._stopping = False
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                                  client_id=f"smartbin-sim-{common.get_site_id()}-{random.randint(0, 9999)}")
        # Last Will: if we vanish without saying goodbye, the broker announces "offline" for us.
        self.client.will_set(common.gateway_topic(), json.dumps({"state": "offline"}), qos=1, retain=True)
        self.client.reconnect_delay_set(min_delay=1, max_delay=30)
        self.client.on_connect = self._on_connect
        self.client.on_disconnect = self._on_disconnect

    def start(self) -> None:
        """Connect in the background, so the wall keeps working even if the broker is unreachable."""
        self.client.connect_async(self.broker, self.port, keepalive=30)
        self.client.loop_start()

    def _on_connect(self, client, userdata, flags, reason_code, properties):
        if reason_code.is_failure:
            log.warning("MQTT connect refused: %s", reason_code)
            return
        log.info("MQTT connected to %s:%s", self.broker, self.port)
        client.publish(common.gateway_topic(), json.dumps({"state": "online"}), qos=1, retain=True)
        self.connected.set()

    def _on_disconnect(self, client, userdata, flags, reason_code, properties):
        self.connected.clear()
        if not self._stopping:
            log.warning("MQTT disconnected (%s) - buffering locally", reason_code)

    def publish(self, topic: str, payload: dict, retain: bool = False) -> None:
        """Queue a message, then send everything we can."""
        self.buffer.append((topic, json.dumps(payload), retain))
        self.flush()

    def flush(self) -> None:
        """Send buffered messages oldest-first while we are connected."""
        sent = 0
        while self.connected.is_set() and self.buffer:
            topic, payload, retain = self.buffer[0]
            info = self.client.publish(topic, payload, qos=1, retain=retain)
            if info.rc != mqtt.MQTT_ERR_SUCCESS:
                break
            self.buffer.popleft()
            sent += 1
        if sent > 20:  # only mention big catch-ups (normal ticks send ~5-10 messages)
            log.info("Flushed %d buffered messages to the broker", sent)

    def go_offline(self) -> None:
        """Demo helper: drop the connection on purpose (like pulling the network cable)."""
        log.warning(">>> SIMULATED NETWORK OUTAGE: disconnecting from broker")
        self.client.publish(common.gateway_topic(), json.dumps({"state": "offline"}), qos=1, retain=True)
        self.connected.clear()
        self.client.disconnect()
        self.client.loop_stop()

    def go_online(self) -> None:
        log.warning(">>> Network back: reconnecting (%d messages buffered)", len(self.buffer))
        self.start()

    def stop(self) -> None:
        self._stopping = True
        if self.connected.is_set():
            self.client.publish(common.gateway_topic(), json.dumps({"state": "offline"}),
                                qos=1, retain=True).wait_for_publish(timeout=3)
        self.client.disconnect()
        self.client.loop_stop()


# ---------------------------------------------------------------------------
# Local storage
# ---------------------------------------------------------------------------
class Storage:
    """Writes every reading, event and calibration to SQLite (smartbin.db)."""

    def __init__(self, run_id: str):
        self.run_id = run_id
        self.conn = common.open_db()

    def reading(self, r: dict, true_qty: int) -> None:
        self.conn.execute("INSERT INTO readings VALUES (?,?,?,?,?,?,?,?,?)",
                          (self.run_id, r["ts"], r["bin_id"], r["raw_weight_g"], r["net_weight_g"],
                           r["count"], r["confidence"], r["status"], true_qty))

    def event(self, e: dict) -> None:
        self.conn.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?)",
                          (self.run_id, e["ts"], e["bin_id"], e["type"], e["qty"],
                           e["count_after"], e["message"]))

    def calibration(self, bin_id: str, rec: dict) -> None:
        self.conn.execute("INSERT INTO calibrations VALUES (?,?,?,?,?,?,?)",
                          (self.run_id, time.time(), bin_id, rec["zero_counts"], rec["ref_mass_g"],
                           rec["ref_counts"], rec["scale_g_per_count"]))

    def commit(self) -> None:
        self.conn.commit()

    def close(self) -> None:
        self.conn.commit()
        self.conn.close()


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------
def calibrate_all(bins: list[SmartBin], storage: Storage) -> None:
    """Calibrate every load cell at start-up and log a calibration record."""
    log.info("Calibrating load cells (tare + 200 g reference mass)...")
    for b in bins:
        before = b.cell.to_grams(b.cell.read_counts(b.cfg.tare_weight_g))
        rec = b.cell.calibrate()
        after = b.cell.to_grams(b.cell.read_counts(b.cfg.tare_weight_g))
        storage.calibration(b.cfg.bin_id, rec)
        log.info("  %s  scale=%.6f g/count  empty bin (%.0f g) read %9.1f g before, %6.1f g after",
                 b.cfg.bin_id, rec["scale_g_per_count"], b.cfg.tare_weight_g, before, after)
    storage.commit()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--demo", action="store_true", help="speed up time so alerts appear within ~1 minute")
    ap.add_argument("--broker", default=common.DEFAULT_BROKER, help="MQTT broker host (default: %(default)s)")
    ap.add_argument("--port", type=int, default=common.DEFAULT_PORT)
    ap.add_argument("--interval", type=float, help="seconds between readings (overrides the profile)")
    ap.add_argument("--seed", type=int, help="random seed for a repeatable run")
    ap.add_argument("--outage", action="store_true", help="simulate a 20 s network outage after 30 s")
    ap.add_argument("--duration", type=float, help="stop after this many seconds (default: run until Ctrl+C)")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s  %(message)s", datefmt="%H:%M:%S")
    profile = DEMO if args.demo else NORMAL
    interval = args.interval or profile.interval_s
    rng = random.Random(args.seed)

    run_id = datetime.now().strftime("%Y%m%d-%H%M%S")
    storage = Storage(run_id)
    bins = [SmartBin(cfg, profile, rng) for cfg in load_bins()]
    calibrate_all(bins, storage)

    link = MqttLink(args.broker, args.port)
    link.start()
    log.info("Run %s | %s mode | broker %s:%s | topics %s/#",
             run_id, "DEMO" if args.demo else "normal", args.broker, args.port, common.topic_root())
    log.info("Start the dashboard in a second terminal:  streamlit run dashboard.py")

    start = time.monotonic()
    outage_at, outage_end = (30.0, 50.0) if args.outage else (None, None)
    tick = 0
    try:
        while args.duration is None or time.monotonic() - start < args.duration:
            t0 = time.monotonic()
            for b in bins:
                reading, events = b.tick()
                storage.reading(reading, b.true_qty)
                link.publish(common.state_topic(b.cfg.bin_id), reading, retain=True)
                for e in events:
                    storage.event(e)
                    link.publish(common.event_topic(b.cfg.bin_id), e)
                    if e["type"] != "pick":  # picks are frequent; log the interesting ones
                        log.info("  [%s] %-9s %s", e["bin_id"], e["type"], e["message"])
            storage.commit()
            link.flush()  # also retries anything buffered from a previous outage

            elapsed = time.monotonic() - start
            if outage_at is not None and elapsed >= outage_at:
                link.go_offline()
                outage_at = None
            elif outage_end is not None and outage_at is None and elapsed >= outage_end:
                link.go_online()
                outage_end = None

            tick += 1
            if tick % 10 == 0:
                summary = "  ".join(f"{b.cfg.bin_id}:{b.last['count']}({b.last['status']})" for b in bins)
                state = "online" if link.connected.is_set() else f"OFFLINE, {len(link.buffer)} buffered"
                log.info("%s  | mqtt %s", summary, state)
            time.sleep(max(0.0, interval - (time.monotonic() - t0)))
    except KeyboardInterrupt:
        log.info("Stopping...")
    finally:
        link.stop()
        storage.close()
        log.info("Data saved to %s (run %s). Try: python kpis.py", common.DB_PATH.name, run_id)


if __name__ == "__main__":
    main()
