"""Live dashboard for the smart-bin wall.

Subscribes to the simulator's MQTT topics and shows bin cards, alerts, KPIs,
a count-over-time chart and a stocktake (inventory accuracy) check.

Run:
    streamlit run dashboard.py
    streamlit run dashboard.py -- --broker localhost     # local Mosquitto
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import threading
import time
from collections import defaultdict, deque
from datetime import datetime

import altair as alt
import pandas as pd
import paho.mqtt.client as mqtt
import streamlit as st

import common
import kpis

# Status -> (colour, icon, text colour). Colour never carries meaning alone: icon + label too.
STATUS_STYLE = {
    "OK": ("#0aac23", "✅", "#ffffff"),
    "LOW": ("#fbb315", "⚠️", "#0b0b0b"),
    "CHECK": ("#f18a59", "❓", "#ffffff"),
    "OUT": ("#dc3c3d", "⛔", "#ffffff"),
}
ALERT_TYPES = {"low_stock", "stock_out", "anomaly"}


# ---------------------------------------------------------------------------
# MQTT listener (runs in a background thread, survives Streamlit reruns)
# ---------------------------------------------------------------------------
class MqttListener:
    """Keeps the latest state of every bin, plus recent history and events."""

    def __init__(self, broker: str, port: int):
        self.broker, self.port = broker, port
        self.lock = threading.Lock()
        self.bins: dict[str, dict] = {}                                   # bin_id -> latest state
        self.history = defaultdict(lambda: deque(maxlen=3000))            # bin_id -> [(ts, count)]
        self.events: deque[dict] = deque(maxlen=2000)
        self.gateway = "unknown"
        self.connected = False
        self.started = time.time()
        self.last_msg_ts: float | None = None

        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                                  client_id=f"smartbin-dash-{common.get_site_id()}-{random.randint(0, 9999)}")
        self.client.on_connect = self._on_connect
        self.client.on_disconnect = self._on_disconnect
        self.client.on_message = self._on_message
        self.client.reconnect_delay_set(min_delay=1, max_delay=30)
        self.client.connect_async(broker, port, keepalive=30)
        self.client.loop_start()  # background thread; reconnects automatically

    def _on_connect(self, client, userdata, flags, reason_code, properties):
        if not reason_code.is_failure:
            self.connected = True
            # Subscribing again on every (re)connect is what makes reconnects transparent.
            client.subscribe(f"{common.topic_root()}/#", qos=1)

    def _on_disconnect(self, client, userdata, flags, reason_code, properties):
        self.connected = False

    def _on_message(self, client, userdata, msg):
        try:
            data = json.loads(msg.payload)
        except ValueError:
            return
        with self.lock:
            self.last_msg_ts = time.time()
            if msg.topic.endswith("/state"):
                self.bins[data["bin_id"]] = data
                self.history[data["bin_id"]].append((data["ts"], data["count"]))
            elif msg.topic.endswith("/event"):
                self.events.append(data)
            elif msg.topic.endswith("/gateway/status"):
                self.gateway = data.get("state", "unknown")

    def snapshot(self) -> dict:
        """Thread-safe copy of everything the UI needs."""
        with self.lock:
            return {"bins": dict(self.bins), "events": list(self.events),
                    "history": {k: list(v) for k, v in self.history.items()},
                    "gateway": self.gateway, "connected": self.connected,
                    "started": self.started, "last_msg_ts": self.last_msg_ts}


@st.cache_resource
def get_listener(broker: str, port: int) -> MqttListener:
    """Created once per dashboard process (not on every rerun)."""
    return MqttListener(broker, port)


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser()
    ap.add_argument("--broker", default=common.DEFAULT_BROKER)
    ap.add_argument("--port", type=int, default=common.DEFAULT_PORT)
    return ap.parse_known_args(sys.argv[1:])[0]


# ---------------------------------------------------------------------------
# UI pieces
# ---------------------------------------------------------------------------
def fmt_time(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%H:%M:%S")


def bin_card(b: dict, now: float) -> str:
    """HTML for one bin card."""
    colour, icon, text = STATUS_STYLE.get(b["status"], ("#888888", "•", "#ffffff"))
    age = now - b["ts"]
    stale = " (stale)" if age > 30 else ""
    return f"""
<div style="border:1px solid rgba(128,128,128,.3);border-left:8px solid {colour};
            border-radius:8px;padding:10px 12px;margin-bottom:8px">
  <div style="display:flex;justify-content:space-between;align-items:center">
    <b>{b['bin_id']}</b>
    <span style="background:{colour};color:{text};border-radius:4px;padding:1px 8px;
                 font-size:.8em;font-weight:600">{icon} {b['status']}</span>
  </div>
  <div style="font-size:.8em;opacity:.75">{b['location']}</div>
  <div style="font-size:.9em;margin-top:4px">{b['description']}</div>
  <div style="font-size:2em;font-weight:700;line-height:1.2">{b['count']}
     <span style="font-size:.4em;font-weight:400;opacity:.7">pcs (min {b['min_stock']})</span></div>
  <div style="font-size:.75em;opacity:.75">net {b['net_weight_g']:.1f} g · confidence {b['confidence']:.2f}</div>
  <div style="font-size:.75em;opacity:.75">updated {fmt_time(b['ts'])} ({age:.0f}s ago){stale}</div>
</div>"""


def count_chart(hist: list[tuple[float, int]], min_stock: int) -> alt.LayerChart:
    """Count over time with a dashed min-stock reference line and a hover tooltip."""
    df = pd.DataFrame(hist, columns=["ts", "count"])
    df["time"] = [datetime.fromtimestamp(t) for t in df["ts"]]  # local time
    base = alt.Chart(df).encode(x=alt.X("time:T", title=None, axis=alt.Axis(format="%H:%M:%S")))
    line = base.mark_line(strokeWidth=2, interpolate="step-after", color="#2a78d6").encode(
        y=alt.Y("count:Q", title="parts in bin", scale=alt.Scale(zero=True)))
    hover = alt.selection_point(fields=["time"], nearest=True, on="pointerover", empty=False)
    points = base.mark_point(size=80, filled=True, color="#2a78d6").encode(
        y="count:Q",
        opacity=alt.condition(hover, alt.value(1), alt.value(0)),
        tooltip=[alt.Tooltip("time:T", format="%H:%M:%S"), "count:Q"]).add_params(hover)
    rule = alt.Chart(pd.DataFrame({"y": [min_stock]})).mark_rule(
        strokeDash=[4, 4], color="#888888").encode(y="y:Q")
    label = alt.Chart(pd.DataFrame({"y": [min_stock], "t": ["min stock"]})).mark_text(
        align="left", dx=4, dy=-6, color="#888888").encode(y="y:Q", text="t:N", x=alt.value(0))
    return (line + rule + label + points).properties(height=260)


def run_stocktake() -> None:
    """Simulate a physical count and compare it with the weight-based counts."""
    conn = common.open_db()
    try:
        run_id = kpis.latest_run_id(conn)
        if run_id is None:
            st.session_state["stocktake"] = None
            return
        bins = pd.read_csv(common.BINS_CSV)
        table, acc = kpis.stocktake(kpis.load_stocktake_input(conn, bins, run_id))
    finally:
        conn.close()
    st.session_state["stocktake"] = {"table": table, "accuracy": acc, "ts": time.time()}


# ---------------------------------------------------------------------------
# Page
# ---------------------------------------------------------------------------
st.set_page_config(page_title="Smart-bin wall", page_icon="📦", layout="wide")
args = parse_args()
listener = get_listener(args.broker, args.port)

st.title("📦 Smart-bin wall · WALL-A")
st.caption(f"Broker `{args.broker}:{args.port}` · topics `{common.topic_root()}/#`")


@st.fragment(run_every=2)
def live_view() -> None:
    """Everything in here redraws every 2 seconds from the latest MQTT data."""
    snap = listener.snapshot()
    now = time.time()
    bins, events = snap["bins"], snap["events"]

    # Connection status line
    mqtt_txt = "🟢 dashboard connected" if snap["connected"] else "🔴 dashboard not connected"
    gw = {"online": "🟢 wall online", "offline": "🔴 wall OFFLINE (buffering locally)"}.get(
        snap["gateway"], "⚪ wall status unknown")
    last = f"last message {now - snap['last_msg_ts']:.0f}s ago" if snap["last_msg_ts"] else "no messages yet"
    st.markdown(f"{mqtt_txt} &nbsp;·&nbsp; {gw} &nbsp;·&nbsp; {last}")

    if not bins:
        st.info("Waiting for data... Is the simulator running?  `python simulator.py --demo`")
        return

    # KPI row (events are counted since this dashboard started)
    picks = [e for e in events if e["type"] == "pick"]
    stocktake = st.session_state.get("stocktake")
    k1, k2, k3, k4 = st.columns(4)
    k1.metric("Stock-outs", kpis.count_stockouts(e["type"] for e in events),
              help="Bins that reached 0 parts (since dashboard start)")
    k2.metric("Inventory accuracy",
              f"{stocktake['accuracy']:.0f}%" if stocktake else "—",
              help="Bins where system count == physical count / bins counted × 100. Run a stocktake below.")
    k3.metric("Picks per hour",
              f"{kpis.picks_per_hour([e['ts'] for e in picks], snap['started'], now):,.0f}",
              help="Pick events in the last hour (or since dashboard start). Inflated in --demo mode.")
    k4.metric("Avg pick size", f"{kpis.average_pick_size(e['qty'] for e in picks):.1f} pcs")

    # Bin cards
    cols = st.columns(len(bins))
    for col, bin_id in zip(cols, sorted(bins)):
        col.markdown(bin_card(bins[bin_id], now), unsafe_allow_html=True)

    left, right = st.columns([1, 1])
    with left:
        st.subheader("Alerts")
        problem = [b for b in bins.values() if b["status"] != "OK"]
        for b in sorted(problem, key=lambda b: ["OUT", "LOW", "CHECK"].index(b["status"])):
            colour, icon, _ = STATUS_STYLE[b["status"]]
            st.markdown(f"{icon} **{b['status']}** · {b['bin_id']} {b['description']} "
                        f"({b['location']}): **{b['count']}** pcs")
        if not problem:
            st.success("All bins OK")
        recent = [e for e in reversed(events) if e["type"] in ALERT_TYPES][:12]
        if recent:
            st.caption("Recent alert events")
            st.dataframe(pd.DataFrame([{"time": fmt_time(e["ts"]), "bin": e["bin_id"],
                                        "type": e["type"], "message": e["message"]} for e in recent]),
                         hide_index=True, width="stretch")
    with right:
        bin_id = st.selectbox("Count over time", sorted(bins), key="chart_bin",
                              format_func=lambda b: f"{b} · {bins[b]['description']}")
        hist = snap["history"].get(bin_id, [])
        if len(hist) > 1:
            st.altair_chart(count_chart(hist, bins[bin_id]["min_stock"]), width="stretch")
        else:
            st.caption("Collecting history...")


live_view()

# Stocktake: not in the fragment, so the result stays until the next button press.
st.divider()
st.subheader("Stocktake: inventory accuracy check")
st.caption("Simulates a person physically counting every bin (the simulator knows the true quantity) "
           "and compares it with the weight-based count.")
if st.button("🧮 Run stocktake now", type="primary"):
    run_stocktake()

result = st.session_state.get("stocktake")
if result is None and "stocktake" in st.session_state:
    st.warning("No readings in the database yet.")
elif result:
    t = result["table"]
    st.markdown(f"**Inventory accuracy: {result['accuracy']:.0f}%** "
                f"({int(t['match'].sum())} of {len(t)} bins match) · counted at {fmt_time(result['ts'])}")
    view = t.assign(result=t["match"].map({True: "✅ match", False: "❌ mismatch"}))[
        ["bin_id", "sku", "location", "count", "physical_count", "difference", "result", "likely_reason"]]
    view = view.rename(columns={"count": "system count"})
    st.dataframe(view, hide_index=True, width="stretch")
