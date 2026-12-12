"""CSI DSP pipeline: parsing, AGC normalisation, motion score, breathing FFT.

Mirrors firmware/main/detector.c for motion so the PC and the ESP32 agree,
and adds breathing-rate estimation, which needs more memory and maths than
the ESP32 comfortably has.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field

import numpy as np

# LLTF subcarrier order in the ESP32 buffer is 0..31, -32..-1.
# Usable: +1..+26 (idx 1..26) and -26..-1 (idx 38..63) -> 52 subcarriers.
USABLE_SC = np.r_[1:27, 38:64]
NUM_SC = len(USABLE_SC)

BREATH_BAND = (0.15, 0.50)   # Hz -> 9..30 breaths/min


@dataclass
class CsiFrame:
    t_ms: int
    rssi: int
    channel: int
    raw: np.ndarray          # int8, 128 values (imag, real) * 64


def parse_line(line: str) -> CsiFrame | None:
    """Parse a 'CSI,<ms>,<rssi>,<ch>,<len>,<b0> <b1> ...' line. None if not CSI."""
    if not line.startswith("CSI,"):
        return None
    try:
        head, _, data = line.strip().rpartition(",")
        _, ms, rssi, ch, length = head.split(",")
        raw = np.array(data.split(), dtype=np.int16)
        if len(raw) != int(length) or len(raw) < 128:
            return None
        return CsiFrame(int(ms), int(rssi), int(ch), raw[:128].astype(np.int8))
    except ValueError:
        return None


def amplitudes(raw: np.ndarray) -> np.ndarray:
    """|H_k| for the 52 usable subcarriers from an int8 (imag, real) buffer."""
    iq = raw[:128].astype(np.float32).reshape(64, 2)
    im, re = iq[:, 0], iq[:, 1]
    return np.hypot(re, im)[USABLE_SC]


def agc_normalize(amp: np.ndarray) -> np.ndarray | None:
    """Divide by the per-frame median to cancel receiver gain (AGC) steps."""
    med = float(np.median(amp))
    if med < 0.5:
        return None
    return amp / med


@dataclass
class Detector:
    """Same algorithm as detector.c: windowed std-dev, EMA, K-sigma threshold."""
    k_sigma: float = 4.0
    window: int = 50
    ema_alpha: float = 0.3
    confirm_frames: int = 3
    hold_ms: int = 3000
    min_margin: float = 1.3

    motion: float = 0.0
    threshold: float = float("inf")
    baseline: float = 0.0
    state: str = "CALIBRATING"
    _calib: list = field(default_factory=list)
    _calib_until_ms: int | None = None
    _calib_ms: int = 10_000
    _above: int = 0
    _last_motion_ms: int = 0

    def calibrate(self, now_ms: int, seconds: float = 10) -> None:
        self.state = "CALIBRATING"
        self._calib = []
        self._calib_ms = int(seconds * 1000)
        self._calib_until_ms = now_ms + self._calib_ms
        self._above = 0

    def update(self, win: np.ndarray, now_ms: int) -> str:
        """win: (n, 52) recent normalised amplitudes."""
        if len(win) < self.window // 2:
            return self.state
        raw = float(np.mean(np.std(win[-self.window:], axis=0)))
        self.motion = raw if self.motion == 0 else (
            self.ema_alpha * raw + (1 - self.ema_alpha) * self.motion)

        if self.state == "CALIBRATING":
            if self._calib_until_ms is None:
                self._calib_until_ms = now_ms + self._calib_ms
            self._calib.append(self.motion)
            if now_ms >= self._calib_until_ms and len(self._calib) > 10:
                c = np.asarray(self._calib)
                self.baseline = float(c.mean())
                self.threshold = max(self.baseline + self.k_sigma * float(c.std(ddof=1)),
                                     self.baseline * self.min_margin)
                self.state = "CLEAR"
            return self.state

        if self.motion > self.threshold:
            self._above += 1
            if self._above >= self.confirm_frames:
                self.state = "MOTION"
                self._last_motion_ms = now_ms
        else:
            self._above = 0
            if self.state == "MOTION" and now_ms - self._last_motion_ms > self.hold_ms:
                self.state = "CLEAR"
        return self.state


@dataclass
class BreathResult:
    rate_bpm: float
    confidence: float          # 0..1, share of in-band energy at the peak
    t: np.ndarray              # waveform time axis (s, relative)
    waveform: np.ndarray       # band-passed first principal component
    freqs: np.ndarray          # spectrum axis (Hz)
    spectrum: np.ndarray       # normalised power


def estimate_breathing(t_s: np.ndarray, X: np.ndarray, fs_out: float = 10.0,
                       top_k: int = 12) -> BreathResult | None:
    """Breathing rate from (n,) timestamps in seconds and (n, 52) normalised amps.

    1. resample every subcarrier onto a uniform grid (ping replies jitter)
    2. FFT band-pass 0.15-0.50 Hz
    3. keep the subcarriers with the most in-band energy relative to total
    4. first principal component across those = the breathing waveform
    5. zero-padded Hann FFT, peak in band -> breaths per minute
    """
    if len(t_s) < 50:
        return None
    dur = t_s[-1] - t_s[0]
    if dur < 12:
        return None
    grid = np.arange(t_s[0], t_s[-1], 1.0 / fs_out)
    n = len(grid)
    Y = np.empty((n, X.shape[1]), dtype=np.float64)
    for k in range(X.shape[1]):
        Y[:, k] = np.interp(grid, t_s, X[:, k])
    Y -= Y.mean(axis=0)
    # linear detrend (slow drift from temperature / furniture)
    tt = np.linspace(-1, 1, n)
    Y -= np.outer(tt, (tt @ Y) / (tt @ tt))

    F = np.fft.rfft(Y, axis=0)
    f = np.fft.rfftfreq(n, 1.0 / fs_out)
    band = (f >= BREATH_BAND[0]) & (f <= BREATH_BAND[1])
    p = np.abs(F) ** 2
    total = p[1:].sum(axis=0) + 1e-12
    ratio = p[band].sum(axis=0) / total
    sel = np.argsort(ratio)[-top_k:]

    Fb = np.zeros_like(F[:, sel])
    Fb[band] = F[band][:, sel]
    B = np.fft.irfft(Fb, n=n, axis=0)
    B /= B.std(axis=0) + 1e-12
    # first principal component (sign-ambiguous, fine for a rate)
    u, s, _ = np.linalg.svd(B, full_matrices=False)
    wave = u[:, 0] * s[0]
    wave /= np.abs(wave).max() + 1e-12

    nfft = 1 << int(np.ceil(np.log2(n * 8)))
    spec = np.abs(np.fft.rfft(wave * np.hanning(n), nfft)) ** 2
    fz = np.fft.rfftfreq(nfft, 1.0 / fs_out)
    inb = (fz >= BREATH_BAND[0]) & (fz <= BREATH_BAND[1])
    if not inb.any():
        return None
    i_pk = np.flatnonzero(inb)[np.argmax(spec[inb])]
    f_pk = fz[i_pk]
    near = inb & (np.abs(fz - f_pk) <= 0.03)
    conf = float(spec[near].sum() / (spec[inb].sum() + 1e-12))

    show = fz <= 1.0
    return BreathResult(
        rate_bpm=float(f_pk * 60.0),
        confidence=conf,
        t=grid - grid[-1],
        waveform=wave,
        freqs=fz[show],
        spectrum=spec[show] / (spec[show].max() + 1e-12),
    )


class Pipeline:
    """Holds the rolling buffers and runs detector + breathing per frame."""

    def __init__(self, history_s: float = 30.0, fs_nominal: float = 50.0,
                 k_sigma: float = 4.0, calib_s: float = 10.0):
        cap = int(history_s * fs_nominal * 1.5)
        self.t = deque(maxlen=cap)          # seconds
        self.amp = deque(maxlen=cap)        # normalised (52,)
        self.motion_hist = deque(maxlen=cap)
        self.history_s = history_s
        self.det = Detector(k_sigma=k_sigma)
        self.det._calib_ms = int(calib_s * 1000)
        self.rssi = 0
        self.channel = 0
        self.frames = 0
        self._recent = deque(maxlen=200)    # arrival ms for packet rate
        self.last_ms = 0

    def push(self, fr: CsiFrame) -> None:
        a = agc_normalize(amplitudes(fr.raw))
        if a is None:
            return
        self.frames += 1
        self.rssi, self.channel, self.last_ms = fr.rssi, fr.channel, fr.t_ms
        self.t.append(fr.t_ms / 1000.0)
        self.amp.append(a)
        self._recent.append(fr.t_ms)
        n = min(len(self.amp), self.det.window)
        win = np.asarray([self.amp[-i] for i in range(n, 0, -1)])
        self.det.update(win, fr.t_ms)
        self.motion_hist.append(self.det.motion)

    @property
    def pps(self) -> float:
        if len(self._recent) < 2:
            return 0.0
        span = (self._recent[-1] - self._recent[0]) / 1000.0
        return (len(self._recent) - 1) / span if span > 0 else 0.0

    def arrays(self, seconds: float | None = None):
        t = np.asarray(self.t)
        X = np.asarray(self.amp)
        m = np.asarray(self.motion_hist)
        if seconds is not None and len(t):
            keep = t >= t[-1] - seconds
            t, X, m = t[keep], X[keep], m[keep]
        return t, X, m

    def breathing(self) -> BreathResult | None:
        t, X, _ = self.arrays(self.history_s)
        if len(t) < 50:
            return None
        return estimate_breathing(t, X)
