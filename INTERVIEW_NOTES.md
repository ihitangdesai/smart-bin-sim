# Interview notes: smart-bin-sim

**One-line pitch:** "I simulated a smart-inventory wall end to end: load cells that count parts by weight,
an edge layer that calibrates and decides stock status, MQTT to a live dashboard, and a stocktake that
measures inventory accuracy and explains *why* counts go wrong."

## How each part maps to a real system

| Demo part | Real smart-inventory system |
|---|---|
| `bins.csv` | SKU/location master data migrated from the ERP or spreadsheet |
| `LoadCell` (counts, gain, offset, noise, drift) | Load cell + HX711 ADC under each bin |
| `calibrate()` (tare + 200 g reference) | Commissioning step done by a technician with a certified test weight |
| `weight_to_count()` + status + events | Firmware on an ESP32 / edge gateway on the wall |
| Offline buffer + auto-reconnect + Last Will | The wall keeps working when Wi-Fi drops and catches up afterwards |
| MQTT topics `workshop/wall-a/bin/<id>/state` | The plant's message bus / Unified Namespace |
| Streamlit dashboard | The cloud dashboard that supervisors and purchasing use |
| SQLite log + `kpis.py` | Historian / cloud database and reporting |
| Stocktake | A periodic cycle count that checks the system matches reality |

## Design decisions (and why)

- **MQTT, not HTTP:** devices push small messages to one broker. It's lightweight, works on unreliable
  networks, and many consumers (dashboard, database, ERP) can subscribe without changing the device.
- **Retained state + separate events:** state = "what is true now" (a new dashboard sees it immediately);
  events = "what happened" (picks, alerts), which feed the KPIs.
- **Logic at the edge:** the wall turns weight into count and status itself, so it still works offline and only
  sends meaningful data.
- **Confidence, not just a count:** a number without a quality flag is dangerous. The washer shows the physics limit:
  0.4 g part vs ±0.3 g noise means single parts can't be resolved.
- **Pure KPI functions + tests:** formulas are separate from I/O, so they are easy to check and reuse.
- **Kept simple on purpose:** one file per role, no frameworks beyond what's needed.

## 5 likely questions, with short answers

**1. Why does the washer bin always say CHECK?**
Count = weight ÷ unit weight. The noise (±0.3 g) is bigger than half a washer (0.2 g), so the reading can't tell
200 washers from 199 or 201. Fixes: average many samples, use a more sensitive load cell, put the washers in a smaller bin,
or manage them by weight (grams) instead of by count.

**2. What happens if the Wi-Fi goes down?**
The wall keeps weighing and logging locally. Messages queue in order with their original timestamps and are sent
when the connection returns (`--outage` shows 135 messages catching up). The broker's Last Will tells the
dashboard the wall is offline, so nobody trusts stale numbers.

**3. How do you calibrate, and how often?**
Two-point: zero with the platform empty, then a known reference mass, giving grams per ADC count. Do it at
installation, after moving or knocking a bin, and periodically, because of drift. The stocktake tells you when: a
small mass error on a bin points to drift and a re-tare.

**4. How do you measure inventory accuracy, and what's a good number?**
Bins where the system count equals the physical count, divided by bins counted. Good warehouses aim for 95-99 %+.
The useful part is the *reason* for each mismatch (drift, foreign object, unit weight too small), so you fix
the root cause instead of just correcting the number.

**5. How would you scale this to a real factory?**
Real ESP32 + HX711 hardware publishing the same JSON. TLS and authentication on the broker. A time-series database
instead of SQLite. Link picks to work orders, so material use is booked against jobs automatically. Bring machine
data in through OPC UA/Modbus or a CT clamp for machine state, using the same topic structure.

**Numbers to remember:** 5 bins · ±0.3 g noise · 200 g calibration mass · CHECK below 0.4 confidence ·
anomaly above a 1 g unexplained change · 22 unit tests.
