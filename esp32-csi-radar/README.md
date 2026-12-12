# Single-ESP32 Wi-Fi CSI motion & breathing sensor

One ESP32 + your existing Wi-Fi router. The ESP32 pings the router 50 times a
second and reads the **Channel State Information (CSI)** from every reply, which
gives amplitude and phase across 64 OFDM subcarriers. A person moving near the
router→ESP32 path changes the multipath, and the CSI changes with it.

* **On the ESP32:** motion detection → OLED status + graph, alert LED, buzzer, calibrate button.
* **On the PC (Python HUD):** live subcarrier heatmap, motion score, and a
  **breathing-rate FFT** (0.15–0.50 Hz → 9–30 breaths/min) for when someone is sitting or lying still.

![HUD on simulated data](docs/hud-simulated.png)

## What it can and can't do

The poster calls it a "through-wall radar". That oversells it, so here's what to expect:

| Works | Doesn't work |
|---|---|
| Detecting that *someone is moving* in the room, including through a drywall partition | Showing *where* someone is, how far away, or how many people there are. It's not imaging radar. |
| Breathing rate of **one still person** sitting or lying roughly between the router and the ESP32, within ~1–3 m of that path | Breathing while anyone is moving, or a person far off the path |
| Detecting a room going from empty to occupied | Telling a person from a pet, a fan or a swinging door |

Results depend heavily on the room, the router and where things are placed. Expect to
recalibrate and move the ESP32 around. Use it only in spaces you control, with the
consent of the people in them.

## Parts

| Qty | Part | Note |
|---|---|---|
| 1 | ESP32 DevKit V1 (30-pin, ESP32-WROOM-32) | Classic ESP32. Not S2/S3/C3 without code changes. |
| 1 | 0.96" I2C OLED 128×64, **SSD1306** | 1.3" modules are usually **SH1106**. Pick that in menuconfig. |
| 1 | Red 5 mm LED + **220 Ω** resistor | |
| 1 | 3.3 V **active** buzzer | Small ones (<20 mA) can go direct to the GPIO. Louder ones need an NPN transistor (S8050/2N2222 + 1 kΩ base resistor). |
| 1 | Tactile push button | Optional: set the button GPIO to 0 to use the board's BOOT button instead. |
| – | Breadboard, jumpers, **data** USB cable | |

## Wiring

The poster has a few errors. This is the corrected version:

| From | ESP32 pin | Notes |
|---|---|---|
| OLED VCC | 3V3 | |
| OLED GND | GND | |
| OLED SDA | GPIO 21 | |
| OLED SCL | GPIO 22 | |
| LED anode (long leg) → 220 Ω | GPIO 2 | LED cathode → GND. GPIO 2 also drives the on-board blue LED. |
| Buzzer + | GPIO 25 | Buzzer − → GND |
| Button, one leg | **GPIO 27** | Other leg → GND. Uses the internal pull-up, so no resistor. |
| USB | micro-USB | Power plus the serial link to the PC at 921600 baud |

Corrections to the poster:
* It puts the **buzzer and the button both on GPIO 25**, which can't work. The button is on **GPIO 27** here.
* "2200" resistor → **220 Ω**.
* "SSO1300" → **SSD1306** (or SH1106).
* "56 Hz ping" → **50 Hz**.

All pins can be changed in `idf.py menuconfig → CSI Radar → Pins`.

## Firmware (ESP-IDF)

Built and tested against **ESP-IDF v5.3.2**. Any v5.2+ should work, since it uses the new I2C master driver.

```bash
cd firmware
idf.py set-target esp32
idf.py menuconfig          # CSI Radar → Wi-Fi SSID / password (+ pins, sensitivity)
idf.py build flash monitor # Ctrl-] to leave the monitor
```

Your router needs a **2.4 GHz** network (the ESP32 has no 5 GHz). If the router
uses one combined name for both bands, that's normally fine. If the ESP32 won't
connect, set up a 2.4 GHz-only SSID.

### Using it

1. Power on with the room **empty and still**. It calibrates for 10 s (`CALIB xx%` on the OLED).
2. The OLED then shows **CLEAR** or **MOTION**, plus a scrolling motion graph with the threshold as a dotted line.
   The LED lights while there's motion. The buzzer beeps once when motion starts.
3. **Short press** the button to recalibrate (leave the room first). **Hold it for 2 s** to mute or unmute the buzzer (`M` in the corner).
4. The OLED header shows the channel, RSSI and CSI packets per second. That figure should sit near **50 Hz**.
   If it's much lower, the router is rate-limiting ping. Lower `Router ping rate` in menuconfig.

### Tuning

| Symptom | Fix |
|---|---|
| False alarms in an empty room | Recalibrate, raise `Detection threshold` (e.g. 40 → 60), and keep the ESP32 away from fans and curtains |
| Misses people | Lower the threshold (40 → 25), and place the ESP32 so people cross the router↔ESP32 line |
| Low pkt/s | Move closer to the router (1.5–3 m is the sweet spot), or lower the ping rate |

## PC HUD (Python)

```bash
cd host
pip install -r requirements.txt
python csi_hud.py --port COM5            # Windows (check Device Manager)
python csi_hud.py --port /dev/ttyUSB0    # Linux  (/dev/cu.usbserial-* on macOS)
```

Close `idf.py monitor` first, because only one program can hold the port.
Keys in the window: **c** = recalibrate, **q** = quit.

You can also run it with no hardware, record a session, or replay one:

```bash
python csi_hud.py --simulate                       # synthetic walk/breathe scenario
python csi_hud.py --port COM5 --record lounge.csilog
python csi_hud.py --replay lounge.csilog
```

For breathing, the person has to be **still** for about 15 s. The HUD only shows a
rate when the state is CLEAR (no gross motion) and the spectral peak is
clear enough (confidence ≥ 35%).

## How it works

```
Router ──ICMP echo reply (50 Hz)──▶ ESP32 CSI callback (LLTF, 64 subcarriers, filtered to router MAC)
                                        │
                     ┌──────────────────┴───────────────────┐
              ESP32 detector.c                         USB 921600 → host/dsp.py
  |H_k| for 52 usable subcarriers               same motion detector, plus:
  ÷ median(|H|)   (AGC normalisation)           resample to 10 Hz, band-pass 0.15–0.5 Hz
  std-dev over 1 s window, mean over k          pick the most rhythmic subcarriers
  EMA → compare to mean + K·σ from calibration  PCA → Hann FFT → peak = breaths/min
  → OLED / LED / buzzer
```

* **Median AGC normalisation.** The ESP32's receiver gain jumps in steps, and that
  scales every subcarrier at once. Dividing by the per-frame median cancels it,
  so gain steps don't count as motion.
* **Motion score.** A still room gives a stable spread of subcarrier amplitudes.
  Movement makes them fluctuate. The score is the average per-subcarrier
  fluctuation over the last second.
* **Breathing.** A 4–6 mm chest movement shifts the phase of one reflected path
  by roughly ±0.25 rad at 2.4 GHz. That shows up as a slow, rhythmic ripple on
  some subcarriers and not others. PCA picks out the common rhythm.

### Serial protocol

```
CSI,<ms>,<rssi>,<channel>,<len>,<b0> <b1> … <b127>     # int8 pairs: imaginary, real
STAT,<ms>,<state 0=calib 1=clear 2=motion>,<motion×1e4>,<threshold×1e4>,<pkt/s>
```

The host ignores other lines (boot log, ESP_LOG). Turn off `Stream raw CSI` in
menuconfig to run the ESP32 standalone without a PC.

## Tests

```bash
cd host && python -m pytest -q
```

These run the DSP against the physics-based simulator (`sim.py`). The simulator
models static multipath, a breathing chest reflection, a walking person, AGC
steps, noise and int8 quantisation. The tests also **compile the firmware's
`detector.c` for the PC** and check that it detects walking, ignores a
still-sitting person, and calibrates correctly on the same data.

## Layout

```
firmware/                ESP-IDF project
  main/main.c            Wi-Fi, 50 Hz router ping, CSI capture, tasks, OLED UI, button, buzzer
  main/detector.c/.h     motion detector (pure C, also built on the PC by the tests)
  main/oled.c/.h         minimal SSD1306/SH1106 driver + 5x7 font
  main/Kconfig.projbuild menuconfig options (Wi-Fi, pins, sensitivity…)
  test/detector_harness.c  runs detector.c on a CSI log on a PC
host/
  csi_hud.py             live HUD / record / replay / simulate / headless snapshot
  dsp.py                 parsing, AGC normalisation, detector, breathing FFT
  sim.py                 synthetic CSI generator
  test_pipeline.py       pytest suite
```
