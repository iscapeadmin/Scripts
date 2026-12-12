"""Synthetic ESP32 CSI stream in the firmware's serial format.

Physically motivated rather than "random squiggles":
  * a static multipath channel (walls, furniture) across 64 subcarriers
  * a person's chest as an extra reflected path whose length oscillates a few
    millimetres at the breathing rate (phase modulation at 2.4 GHz)
  * walking: a strong reflected path whose length and gain wander quickly
  * AGC gain steps, thermal noise and int8 quantisation as on the ESP32

Default scenario (repeats every 90 s):
   0-20 s  empty room          (calibrate here)
  20-35 s  someone walks around
  35-90 s  someone sits still, breathing at --bpm
"""
from __future__ import annotations

import argparse
import sys
import time
from typing import Iterator

import numpy as np

C = 3e8
F0 = 2.437e9                      # channel 6
DF = 312.5e3                      # subcarrier spacing
LAMBDA = C / F0
SC_IDX = np.r_[0:32, -32:0]       # buffer order 0..31, -32..-1
FREQS = F0 + SC_IDX * DF
GUARD = (np.abs(SC_IDX) > 26) | (SC_IDX == 0)


def _path(length_m: np.ndarray | float, gain: float) -> np.ndarray:
    return gain * np.exp(-2j * np.pi * FREQS * np.asarray(length_m)[..., None] / C)


class CsiSimulator:
    def __init__(self, fs: float = 50.0, bpm: float = 15.0, seed: int = 1,
                 period_s: float = 90.0):
        self.fs = fs
        self.bpm = bpm
        self.period = period_s
        self.rng = np.random.default_rng(seed)
        r = self.rng
        # static multipath: direct path + reflections
        lengths = np.r_[3.0, r.uniform(4, 15, 7)]
        gains = np.r_[1.0, r.uniform(0.15, 0.6, 7)]
        self.static = sum(_path(L, g) for L, g in zip(lengths, gains))
        self.chest_len = 4.2
        self.walk_len = 5.0
        self.walk_v = 0.0
        self.agc = 1.0
        self.next_agc = 8.0

    def scene(self, t: float) -> str:
        u = t % self.period
        return "empty" if u < 20 else "walking" if u < 35 else "breathing"

    def frame(self, t: float) -> np.ndarray:
        r = self.rng
        H = self.static.copy()
        sc = self.scene(t)
        if sc == "breathing":
            # 5 mm chest excursion + slow posture drift
            d = 0.005 * np.sin(2 * np.pi * self.bpm / 60 * t) + 0.002 * np.sin(0.05 * t)
            H = H + _path(self.chest_len + 2 * d, 0.35)
        elif sc == "walking":
            self.walk_v = 0.9 * self.walk_v + r.normal(0, 0.25)
            self.walk_len = np.clip(self.walk_len + self.walk_v / self.fs, 3.5, 12)
            H = H + _path(self.walk_len, 0.5 + 0.2 * np.sin(1.3 * t))
        if t >= self.next_agc:                    # receiver gain step
            self.agc = r.choice([0.8, 0.9, 1.1, 1.25])
            self.next_agc = t + r.uniform(5, 15)
        H = H * self.agc * 20
        H = H + (r.normal(0, 0.7, 64) + 1j * r.normal(0, 0.7, 64))
        H[GUARD] = 0
        buf = np.empty(128, dtype=np.int8)
        buf[0::2] = np.clip(np.round(H.imag), -128, 127)
        buf[1::2] = np.clip(np.round(H.real), -128, 127)
        return buf

    def lines(self, duration_s: float | None = None, t0_ms: int = 1000) -> Iterator[tuple[float, str]]:
        """Yield (t_seconds, line). Ping replies arrive with a few ms of jitter."""
        t = 0.0
        while duration_s is None or t < duration_s:
            buf = self.frame(t)
            ms = t0_ms + int(t * 1000)
            rssi = -48 + int(self.rng.integers(-2, 3))
            yield t, f"CSI,{ms},{rssi},6,128," + " ".join(map(str, buf.tolist()))
            t += 1.0 / self.fs + self.rng.normal(0, 0.002)
            if self.rng.random() < 0.02:          # occasional lost reply
                t += 1.0 / self.fs


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--seconds", type=float, default=90)
    ap.add_argument("--bpm", type=float, default=15)
    ap.add_argument("--realtime", action="store_true", help="pace output like a real device")
    a = ap.parse_args()
    start = time.monotonic()
    for t, line in CsiSimulator(bpm=a.bpm).lines(a.seconds):
        if a.realtime:
            time.sleep(max(0.0, t - (time.monotonic() - start)))
        sys.stdout.write(line + "\n")


if __name__ == "__main__":
    main()
