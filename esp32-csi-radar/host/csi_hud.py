#!/usr/bin/env python3
"""Python DSP HUD for the single-ESP32 Wi-Fi CSI sensor.

  python csi_hud.py --port /dev/ttyUSB0          # live from the ESP32 (COM5 on Windows)
  python csi_hud.py --simulate                   # no hardware: synthetic stream
  python csi_hud.py --port COM5 --record a.csilog
  python csi_hud.py --replay a.csilog
  python csi_hud.py --simulate --snapshot hud.png --seconds 75   # headless render

Keys in the window:  c = recalibrate (keep the room still)   q = quit
"""
from __future__ import annotations

import argparse
import queue
import sys
import threading
import time

import numpy as np

from dsp import BREATH_BAND, NUM_SC, Pipeline, parse_line

CYAN, AMBER, RED, GREEN, DIM = "#38d6ff", "#ffb020", "#ff4d5a", "#3ddc84", "#5b6b84"
BG, PANEL = "#07101f", "#0c1a30"


# ----------------------------------------------------------------- sources --

def serial_source(port: str, baud: int, out: queue.Queue, record=None, stop=None):
    import serial  # pyserial
    with serial.Serial(port, baud, timeout=1) as ser:
        ser.reset_input_buffer()
        while not (stop and stop.is_set()):
            raw = ser.readline()
            if not raw:
                continue
            line = raw.decode("ascii", "ignore")
            if record:
                record.write(line)
            out.put(line)


def replay_source(path: str, out: queue.Queue, speed: float = 1.0, stop=None):
    t0_wall, t0_dev = time.monotonic(), None
    with open(path) as fh:
        for line in fh:
            if stop and stop.is_set():
                return
            if line.startswith("CSI,"):
                ms = int(line.split(",", 2)[1])
                t0_dev = ms if t0_dev is None else t0_dev
                lag = (ms - t0_dev) / 1000 / speed - (time.monotonic() - t0_wall)
                if lag > 0:
                    time.sleep(lag)
            out.put(line)


def sim_source(out: queue.Queue, bpm: float, stop=None):
    from sim import CsiSimulator
    start = time.monotonic()
    for t, line in CsiSimulator(bpm=bpm).lines(None):
        if stop and stop.is_set():
            return
        lag = t - (time.monotonic() - start)
        if lag > 0:
            time.sleep(lag)
        out.put(line)


# --------------------------------------------------------------------- HUD --

class Hud:
    def __init__(self, pipe: Pipeline, title: str):
        import matplotlib.pyplot as plt
        from matplotlib.gridspec import GridSpec

        self.pipe = pipe
        self.fw_stat = None
        plt.rcParams.update({
            "figure.facecolor": BG, "axes.facecolor": PANEL, "axes.edgecolor": "#1d3557",
            "axes.labelcolor": "#9fb3c8", "xtick.color": "#7f93ab", "ytick.color": "#7f93ab",
            "text.color": "#e6f1ff", "font.family": "DejaVu Sans Mono", "font.size": 9,
            "axes.titlecolor": CYAN, "axes.titleweight": "bold", "axes.titlesize": 10,
            "axes.titlelocation": "left", "grid.color": "#16294a",
        })
        self.fig = plt.figure(figsize=(13, 7.5))
        self.fig.canvas.manager.set_window_title(title) if self.fig.canvas.manager else None
        gs = GridSpec(3, 2, figure=self.fig, height_ratios=[0.42, 1, 1],
                      hspace=0.45, wspace=0.18, left=0.06, right=0.97, top=0.95, bottom=0.07)

        self.ax_status = self.fig.add_subplot(gs[0, :])
        self.ax_status.axis("off")
        self.txt_state = self.ax_status.text(0.0, 0.62, "", fontsize=26, fontweight="bold",
                                             transform=self.ax_status.transAxes, va="center")
        self.txt_info = self.ax_status.text(0.0, 0.05, "", fontsize=10, color="#9fb3c8",
                                            transform=self.ax_status.transAxes, va="center")
        self.txt_breath = self.ax_status.text(1.0, 0.62, "", fontsize=22, fontweight="bold",
                                              transform=self.ax_status.transAxes, ha="right", va="center")
        self.txt_breath2 = self.ax_status.text(1.0, 0.05, "", fontsize=10, color="#9fb3c8",
                                               transform=self.ax_status.transAxes, ha="right", va="center")

        self.ax_heat = self.fig.add_subplot(gs[1, 0])
        self.ax_heat.set_title("CSI AMPLITUDE  (52 subcarriers, AGC-normalised)")
        self.ax_heat.set_xlabel("seconds")
        self.ax_heat.set_ylabel("subcarrier")
        self.im = self.ax_heat.imshow(np.zeros((NUM_SC, 10)), aspect="auto", origin="lower",
                                      cmap="magma", extent=(-10, 0, 0, NUM_SC), vmin=0.3, vmax=1.8)

        self.ax_mot = self.fig.add_subplot(gs[1, 1])
        self.ax_mot.set_title("MOTION SCORE")
        self.ax_mot.set_xlabel("seconds")
        self.ax_mot.grid(True)
        (self.l_mot,) = self.ax_mot.plot([], [], color=CYAN, lw=1.6)
        self.l_thr = self.ax_mot.axhline(np.nan, color=RED, ls="--", lw=1, label="threshold")
        self.ax_mot.set_xlim(-30, 0)
        self.ax_mot.legend(loc="upper left", frameon=False, fontsize=8)

        self.ax_wave = self.fig.add_subplot(gs[2, 0])
        self.ax_wave.set_title(f"BREATHING WAVEFORM  (band-pass {BREATH_BAND[0]}-{BREATH_BAND[1]} Hz, PCA)")
        self.ax_wave.set_xlabel("seconds")
        self.ax_wave.grid(True)
        (self.l_wave,) = self.ax_wave.plot([], [], color=GREEN, lw=1.5)
        self.ax_wave.set_xlim(-30, 0)
        self.ax_wave.set_ylim(-1.1, 1.1)

        self.ax_fft = self.fig.add_subplot(gs[2, 1])
        self.ax_fft.set_title("BREATH FFT")
        self.ax_fft.set_xlabel("breaths / min")
        self.ax_fft.grid(True)
        self.ax_fft.axvspan(BREATH_BAND[0] * 60, BREATH_BAND[1] * 60, color=AMBER, alpha=0.08)
        (self.l_fft,) = self.ax_fft.plot([], [], color=AMBER, lw=1.5)
        self.l_peak = self.ax_fft.axvline(np.nan, color=RED, lw=1)
        self.ax_fft.set_xlim(0, 60)
        self.ax_fft.set_ylim(0, 1.05)

        self._breath = None
        self._breath_at = 0.0

    def on_key(self, ev):
        if ev.key == "c" and self.pipe.last_ms:
            self.pipe.det.calibrate(self.pipe.last_ms, self.pipe.det._calib_ms / 1000)
        elif ev.key == "q":
            import matplotlib.pyplot as plt
            plt.close(self.fig)

    def redraw(self):
        p = self.pipe
        t, X, m = p.arrays(30)
        if len(t) < 5:
            self.txt_state.set_text("WAITING FOR CSI...")
            self.txt_state.set_color(DIM)
            return
        tr = t - t[-1]

        st = p.det.state
        colour = {"CALIBRATING": AMBER, "CLEAR": GREEN, "MOTION": RED}[st]
        label = st
        if st == "CALIBRATING" and p.det._calib_until_ms:
            left = max(0, (p.det._calib_until_ms - p.last_ms) / 1000)
            label = f"CALIBRATING  {left:4.1f}s  keep still"
        self.txt_state.set_text(label)
        self.txt_state.set_color(colour)
        fw = ""
        if self.fw_stat:
            fw = f"   ESP32: {['CALIBRATING', 'CLEAR', 'MOTION'][self.fw_stat[0]]}"
        self.txt_info.set_text(
            f"ch {p.channel}   RSSI {p.rssi} dBm   {p.pps:4.1f} pkt/s   frames {p.frames}"
            f"   motion {p.det.motion:.4f} / thr {p.det.threshold:.4f}{fw}")

        # heatmap: last 10 s
        k10 = tr >= -10
        if k10.sum() > 2:
            Z = X[k10].T
            self.im.set_data(Z)
            lo, hi = np.percentile(Z, [2, 98])
            self.im.set_clim(lo, hi if hi > lo else lo + 1e-3)
            self.im.set_extent((tr[k10][0], 0, 0, NUM_SC))
            self.ax_heat.set_xlim(-10, 0)

        self.l_mot.set_data(tr, m)
        thr = p.det.threshold if np.isfinite(p.det.threshold) else np.nan
        self.l_thr.set_ydata([thr, thr])
        top = np.nanmax([np.max(m) if len(m) else 0, (thr if np.isfinite(thr) else 0) * 1.6, 1e-3])
        self.ax_mot.set_ylim(0, top * 1.1)

        # breathing: recompute at 2 Hz
        now = time.monotonic()
        if now - self._breath_at > 0.5:
            self._breath_at = now
            self._breath = p.breathing()
        b = self._breath
        if b is not None:
            self.l_wave.set_data(b.t, b.waveform)
            self.l_fft.set_data(b.freqs * 60, b.spectrum)
            self.l_peak.set_xdata([b.rate_bpm, b.rate_bpm])
        still = st == "CLEAR"
        if b is not None and still and b.confidence >= 0.35:
            self.txt_breath.set_text(f"{b.rate_bpm:4.1f} br/min")
            self.txt_breath.set_color(GREEN)
            self.txt_breath2.set_text(f"breathing confidence {b.confidence:.0%}")
        else:
            self.txt_breath.set_text("-- br/min")
            self.txt_breath.set_color(DIM)
            why = ("moving - breathing hidden" if st == "MOTION" else
                   "calibrating" if st == "CALIBRATING" else
                   "collecting 15 s of data" if b is None else
                   f"no clear rhythm ({b.confidence:.0%})")
            self.txt_breath2.set_text(why)


def drain(q: queue.Queue, pipe: Pipeline, hud: Hud | None) -> int:
    n = 0
    while True:
        try:
            line = q.get_nowait()
        except queue.Empty:
            return n
        if line.startswith("STAT,") and hud is not None:
            try:
                f = line.strip().split(",")
                hud.fw_stat = (int(f[2]), int(f[3]) / 1e4, int(f[4]) / 1e4, int(f[5]))
            except (ValueError, IndexError):
                pass
            continue
        fr = parse_line(line)
        if fr is not None:
            pipe.push(fr)
            n += 1


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--port", help="serial port, e.g. /dev/ttyUSB0 or COM5")
    src.add_argument("--replay", help="replay a file saved with --record")
    src.add_argument("--simulate", action="store_true", help="synthetic CSI, no hardware")
    ap.add_argument("--baud", type=int, default=921600)
    ap.add_argument("--record", help="save the raw serial stream to this file")
    ap.add_argument("--k", type=float, default=4.0, help="threshold in baseline std-devs (default 4)")
    ap.add_argument("--calib", type=float, default=10.0, help="calibration seconds (default 10)")
    ap.add_argument("--bpm", type=float, default=15.0, help="breathing rate for --simulate")
    ap.add_argument("--snapshot", help="headless: process --seconds of data, save PNG, exit")
    ap.add_argument("--seconds", type=float, default=75.0, help="data length for --snapshot")
    a = ap.parse_args()

    pipe = Pipeline(k_sigma=a.k, calib_s=a.calib)

    if a.snapshot:
        import matplotlib
        matplotlib.use("Agg")
        hud = Hud(pipe, "CSI HUD")
        q: queue.Queue = queue.Queue()
        if a.simulate:
            from sim import CsiSimulator
            for _, line in CsiSimulator(bpm=a.bpm).lines(a.seconds):
                q.put(line)
        elif a.replay:
            with open(a.replay) as fh:
                for line in fh:
                    q.put(line)
        else:
            sys.exit("--snapshot needs --simulate or --replay")
        drain(q, pipe, hud)
        hud._breath_at = 0
        hud.redraw()
        hud.fig.savefig(a.snapshot, dpi=110, facecolor=BG)
        b = pipe.breathing()
        print(f"state={pipe.det.state} motion={pipe.det.motion:.4f} thr={pipe.det.threshold:.4f} "
              f"breath={'%.1f bpm conf %.2f' % (b.rate_bpm, b.confidence) if b else 'n/a'} -> {a.snapshot}")
        return

    import matplotlib.pyplot as plt
    from matplotlib.animation import FuncAnimation

    q = queue.Queue(maxsize=5000)
    stop = threading.Event()
    rec = open(a.record, "w") if a.record else None
    if a.port:
        th = threading.Thread(target=serial_source, args=(a.port, a.baud, q, rec, stop), daemon=True)
        title = f"CSI HUD - {a.port}"
    elif a.replay:
        th = threading.Thread(target=replay_source, args=(a.replay, q, 1.0, stop), daemon=True)
        title = f"CSI HUD - replay {a.replay}"
    else:
        th = threading.Thread(target=sim_source, args=(q, a.bpm, stop), daemon=True)
        title = "CSI HUD - simulated"
    th.start()

    hud = Hud(pipe, title)
    hud.fig.canvas.mpl_connect("key_press_event", hud.on_key)

    def tick(_):
        drain(q, pipe, hud)
        hud.redraw()
        return ()

    _anim = FuncAnimation(hud.fig, tick, interval=200, cache_frame_data=False)  # noqa: F841
    try:
        plt.show()
    finally:
        stop.set()
        if rec:
            rec.close()


if __name__ == "__main__":
    main()
