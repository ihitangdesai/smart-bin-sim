# smart-bin-sim

A small, end-to-end simulation of a **connected smart-inventory wall**: weighing bins
that count parts by weight, publish their stock level over **MQTT**, and feed a live
**dashboard** with alerts, KPIs and an inventory-accuracy (stocktake) check.

Built as a portfolio demo for digital manufacturing / automation. It runs on any laptop
with Python 3.10+. No hardware needed.

## Architecture

```mermaid
flowchart LR
    subgraph Wall["Workshop wall (edge) - simulator.py"]
        LC["5 x load cell + ADC<br/>(noise, drift, foreign objects)"] --> EDGE["Edge logic<br/>calibration, weight -> count,<br/>status + events"]
        EDGE --> BUF["Offline buffer"]
        EDGE --> DB[("SQLite<br/>smartbin.db")]
        CSV["bins.csv<br/>(SKU / location master data)"] --> EDGE
    end
    BUF -- "JSON over MQTT<br/>.../bin/&lt;id&gt;/state<br/>.../bin/&lt;id&gt;/event" --> BROKER(["MQTT broker<br/>test.mosquitto.org<br/>or local Mosquitto"])
    BROKER --> DASH["dashboard.py<br/>(Streamlit)<br/>cards, alerts, KPIs, chart"]
    DB --> KPI["kpis.py<br/>KPIs + stocktake"]
    KPI --> DASH
```

The same thing in plain text:

```
 [load cells] -> [edge: calibrate, weight->count, status/events] --MQTT--> [broker] --> [dashboard]
                        |                                                                   ^
                        +--> [SQLite log] --> [kpis.py: KPIs + stocktake] -------------------+
```

| File | What it does |
|---|---|
| `bins.csv` | Master data: bin ID, location, SKU, description, unit weight, tare, min stock, start qty |
| `simulator.py` | Sensor model (`LoadCell`), `calibrate()`, `weight_to_count()`, picks/restocks/foreign objects, MQTT publishing with offline buffer, SQLite logging |
| `dashboard.py` | Streamlit app: subscribes to MQTT, shows bin cards, alerts, KPIs, a count chart and a stocktake button |
| `kpis.py` | KPI formulas (pure functions) + `python kpis.py` report from the database |
| `common.py` | Shared settings: broker, topic names, database schema |
| `test_kpis.py`, `test_simulator.py` | pytest unit tests |

### MQTT topics

The prefix includes a random site ID (stored in `.site_id`), so you don't clash with other users of the public broker:

```
smartbin-<site>/workshop/wall-a/bin/<bin_id>/state   (retained) latest reading
smartbin-<site>/workshop/wall-a/bin/<bin_id>/event   pick | restock | low_stock | stock_out | anomaly
smartbin-<site>/workshop/wall-a/gateway/status       online / offline (MQTT Last Will)
```

Example state message:

```json
{"bin_id": "B01", "location": "WALL-A / R1-C1", "sku": "FAS-M3X10-SHCS",
 "description": "M3x10 socket head bolt (steel)", "timestamp": "2026-12-06T12:14:02+00:00",
 "ts": 1796559242.1, "raw_weight_g": 208.71, "net_weight_g": 123.71, "count": 103,
 "confidence": 0.82, "status": "OK", "min_stock": 30}
```

## How to run

You need **Python 3.10 or newer** (`python --version`). Setup takes 2-3 minutes, most of it `pip install`.

### Windows (PowerShell)

```powershell
cd smart-bin-sim          # the project folder (wherever you cloned or copied it)
python -m venv .venv
.venv\Scripts\Activate.ps1          # if blocked: Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
pip install -r requirements.txt

# Terminal 1 - the wall
python simulator.py --demo

# Terminal 2 - the dashboard (opens http://localhost:8501)
cd smart-bin-sim          # the project folder (wherever you cloned or copied it)
.venv\Scripts\Activate.ps1
streamlit run dashboard.py
```

### macOS (Terminal)

```bash
cd smart-bin-sim          # the project folder (wherever you cloned or copied it)
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# Terminal 1 - the wall
python simulator.py --demo

# Terminal 2 - the dashboard (opens http://localhost:8501)
cd smart-bin-sim          # the project folder (wherever you cloned or copied it)
source .venv/bin/activate
streamlit run dashboard.py
```

### Useful options

| Command | Effect |
|---|---|
| `python simulator.py --demo` | Fast mode: low-stock, stock-outs and anomalies within ~1 minute |
| `python simulator.py` | Realistic pace (a reading every 3 s, fewer picks) |
| `python simulator.py --demo --outage` | After 30 s, drops the network for 20 s: watch it buffer and then catch up |
| `python simulator.py --seed 42` | Repeatable random run |
| `python simulator.py --broker localhost` + `streamlit run dashboard.py -- --broker localhost` | Use a local Mosquitto broker (the dashboard needs the same broker) |
| `python kpis.py` | KPI report + stocktake for the latest run, from SQLite |
| `pytest -q` | Run the unit tests |

**If nothing arrives on the dashboard:** some networks (corporate or university Wi-Fi) block port 1883.
Try a phone hotspot, another public broker (`--broker broker.hivemq.com` on **both** programs),
or a local Mosquitto (`brew install mosquitto` on a Mac, or the Windows installer from mosquitto.org).

## How it works

### Sensor model
Each bin sits on a simulated **load cell + 24-bit ADC** (like an HX711) that outputs raw counts:

```
counts = offset + gain x (mass + drift + noise)
```

- `gain` and `offset` differ per cell and are unknown, so readings are wrong until calibrated.
- `noise`: uniform ±0.3 g on each reading.
- `drift`: a slow creep (temperature, material creep) plus a small random walk.
- A **foreign object** (3-25 g) occasionally lands in a bin and is removed again later.

### Calibration (`LoadCell.calibrate`)
Two-point calibration, logged to the `calibrations` table:

1. With the platform empty, average 10 readings → `zero_counts` (removes the offset and any drift so far).
2. Place a 200 g reference mass, average 10 readings → `ref_counts`.
3. `scale = 200 g / (ref_counts − zero_counts)` grams per count.

### Weight → count
```
net        = gross − tare
count      = round(net / unit_weight)
confidence = 1 − 2 × |net/unit_weight − count|    (1 = exact whole number, 0 = half-way)
```
If the sensor noise is more than half a unit weight, single parts can't be told apart, so confidence is capped at 0.3.
That is always true for the **M3 washer (0.4 g vs ±0.3 g noise)**, on purpose.

**Status** (in priority order): `OUT` (count = 0) → `LOW` (count ≤ min_stock) → `CHECK` (confidence < 0.4 or an
unexplained weight change > 1 g) → `OK`.

**Events**: `pick` (quantity from the weight difference after the bin settles), `restock` (confirmed by
the operator), `low_stock` / `stock_out` (sent once until the next restock), `anomaly` (unexplained weight change).

### Offline behaviour
The simulator connects in the background, so it starts even without a broker. Each message goes into a
local queue and is sent oldest-first whenever the connection is up. paho-mqtt reconnects automatically,
with a back-off of 1 s up to 30 s. Readings keep their original timestamps, so history is correct after a catch-up.
The broker publishes `offline` for the gateway (MQTT **Last Will**) if the wall vanishes unexpectedly.
SQLite logging never depends on the network.

## KPI formulas

| KPI | Formula |
|---|---|
| **Inventory accuracy** | bins where system count = physical count ÷ bins counted × 100 % |
| **Stock-outs** | number of `stock_out` events (a bin reaching 0) |
| **Picks per hour** | pick events in the last 60 min ÷ hours observed (max 1 h) |
| **Average pick size** | Σ parts picked ÷ number of picks |

**Stocktake:** the "physical count" is the simulator's true quantity, standing in for a person counting the bin.
Each mismatch gets a likely reason, based on the mass error = (system − physical) × unit weight:

| Mass error | Likely reason |
|---|---|
| ≥ +3 g | extra mass: foreign object or wrong part in bin |
| ≤ −3 g | missing mass: negative drift or wrong tare |
| small, and unit weight < 2 × noise | unit weight too small to resolve single parts |
| small otherwise | load-cell drift: re-tare / recalibrate |

On the dashboard, stock-outs and picks are counted **since the dashboard started** (they come live over MQTT);
`python kpis.py` calculates them over the whole run from the database.

## Known limitations

- It's a simulation: noise is uniform and independent, and the drift model is simple. Real load cells also have
  temperature coefficients, creep under constant load, vibration and settling time.
- Pick detection assumes one pick per bin per reading. Two people picking at once, or a pick during
  a restock, isn't modelled.
- Restock quantity is "operator-confirmed". In reality you'd need a scan or button press to tell a restock from a foreign object.
- `--demo` inflates picks per hour (thousands per hour) because time is compressed.
- The public broker has no authentication or encryption. Anyone who knows the topic can read it, and it's
  not suitable for real data. Production would use TLS (port 8883), credentials or certificates, and ACLs.
- The dashboard keeps history in memory only (since it started). Restarting it clears the chart.
- Stocktake uses simulator ground truth. A real stocktake needs a handheld/app workflow for the person counting.
- SQLite is fine for one wall. Many walls would need a time-series database or cloud storage.

## What I'd do next with real hardware

1. **HX711 + load cell on an ESP32:** one 24-bit ADC per bin (or a multiplexer), firmware in Arduino/ESP-IDF or
   MicroPython. Use the same calibration procedure, store calibration factors in flash, publish the same JSON over Wi-Fi MQTT,
   and buffer to flash/SD when offline. Add a temperature sensor to compensate for drift.
2. **Better counting:** average/median filtering and "settled" detection (weight stable for N ms) before counting;
   auto re-zero when a bin is known empty; a sample-based unit weight ("put 20 parts in") instead of the datasheet value.
   Very light parts get bigger bins or a higher-resolution cell, or are counted by weight in grams.
3. **CT clamp for machine state:** a current transformer on a machine's supply tells you idle / running / off.
   Combined with part consumption, that gives OEE-style utilisation and lets you predict when a bin will run out.
4. **Link picks to digital work orders:** a scan or button selects the active work order, so every pick is booked
   against a job. That gives automatic material consumption, job costing and traceability. Low stock triggers a
   replenishment request (kanban) in the ERP.
5. **OPC UA / Modbus for machines:** read machine data from PLCs and CNCs with standard industrial protocols
   (e.g. `asyncua`, `pymodbus`) and publish into the same MQTT namespace (a Unified Namespace), so inventory and
   machine data live side by side.
6. **Production hardening:** TLS + authentication, device provisioning, over-the-air updates, Sparkplug B or a
   versioned JSON schema, and a time-series database (InfluxDB/TimescaleDB) with Grafana for long-term trends.
