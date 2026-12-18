"""Audio in: live devices (sounddevice) or a wav file for dry runs. Everything comes out as 16 kHz mono float32."""
from __future__ import annotations

import queue
import threading
import time
import wave
from pathlib import Path

import numpy as np

SR = 16000


class Resampler:
    """Streaming resampler to 16 kHz: windowed-sinc low-pass + linear interpolation, state kept across blocks."""

    def __init__(self, src_rate: int, taps: int = 63):
        self.src = int(src_rate)
        self.ratio = self.src / SR
        self.identity = self.src == SR
        if not self.identity:
            cutoff = min(0.5, 0.5 / self.ratio) * 0.92
            n = np.arange(taps) - (taps - 1) / 2
            h = 2 * cutoff * np.sinc(2 * cutoff * n) * np.hamming(taps)
            self.h = (h / h.sum()).astype(np.float32)
            self.tail = np.zeros(taps - 1, dtype=np.float32)
            self.pos = 0.0                       # fractional read position into the filtered stream
            self.carry = np.zeros(0, dtype=np.float32)

    def __call__(self, x: np.ndarray) -> np.ndarray:
        if self.identity or not len(x):
            return x.astype(np.float32, copy=False)
        y = np.convolve(np.concatenate([self.tail, x]), self.h, mode="valid").astype(np.float32)
        self.tail = np.concatenate([self.tail, x])[-(len(self.h) - 1):]
        y = np.concatenate([self.carry, y])
        if len(y) < 2:
            self.carry = y
            return np.zeros(0, dtype=np.float32)
        idx = np.arange(self.pos, len(y) - 1, self.ratio)
        out = np.interp(idx, np.arange(len(y)), y).astype(np.float32)
        nxt = (idx[-1] + self.ratio) if len(idx) else self.pos
        keep_from = int(np.floor(nxt))
        self.carry = y[keep_from:]
        self.pos = nxt - keep_from
        return out


def list_devices() -> list[dict]:
    import sounddevice as sd
    out = []
    for i, d in enumerate(sd.query_devices()):
        if d["max_input_channels"] > 0:
            out.append({"index": i, "name": d["name"], "channels": d["max_input_channels"],
                        "rate": int(d["default_samplerate"])})
    return out


def find_device(name: str) -> dict | None:
    """Substring match on the name, or a numeric index. '' / 'default' -> system default input."""
    import sounddevice as sd
    devs = list_devices()
    if name in ("", "default"):
        try:
            i = sd.default.device[0]
            return next((d for d in devs if d["index"] == i), devs[0] if devs else None)
        except Exception:
            return devs[0] if devs else None
    if name.isdigit():
        return next((d for d in devs if d["index"] == int(name)), None)
    return next((d for d in devs if name.lower() in d["name"].lower()), None)


class DeviceSource(threading.Thread):
    """Reads one input device and hands 16 kHz mono blocks to `sink(samples)`."""

    def __init__(self, device: dict, sink, label: str):
        super().__init__(daemon=True, name=f"audio-{label}")
        self.device, self.sink, self.label = device, sink, label
        self.q: queue.Queue[np.ndarray] = queue.Queue(maxsize=400)
        self.stop_flag = threading.Event()
        self.paused = False
        self.level = 0.0
        self.error = ""

    def run(self) -> None:
        import sounddevice as sd
        rate = self.device["rate"]
        rs = Resampler(rate)

        def cb(indata, frames, t, status):
            try:
                self.q.put_nowait(indata.mean(axis=1).astype(np.float32))
            except queue.Full:
                pass

        try:
            with sd.InputStream(device=self.device["index"], channels=min(2, self.device["channels"]),
                                samplerate=rate, blocksize=int(rate * 0.1), dtype="float32", callback=cb):
                while not self.stop_flag.is_set():
                    try:
                        x = self.q.get(timeout=0.3)
                    except queue.Empty:
                        continue
                    self.level = float(np.sqrt(np.mean(x * x))) if len(x) else 0.0
                    if not self.paused:
                        self.sink(rs(x))
        except Exception as e:                      # device unplugged, permission denied...
            self.error = str(e)
            print(f"[audio:{self.label}] {e}")


def read_wav(path: Path) -> np.ndarray:
    with wave.open(str(path), "rb") as w:
        n, ch, sw, rate = w.getnframes(), w.getnchannels(), w.getsampwidth(), w.getframerate()
        raw = w.readframes(n)
    if sw != 2:
        raise ValueError("wav must be 16-bit PCM")
    x = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    if ch > 1:
        x = x.reshape(-1, ch).mean(axis=1)
    return Resampler(rate)(x) if rate != SR else x


class WavSource(threading.Thread):
    """Plays a wav into the pipeline as if it were the mentee — for dry runs without a call."""

    def __init__(self, path: Path, sink, realtime: bool = True, on_done=None):
        super().__init__(daemon=True, name="audio-wav")
        self.x, self.sink, self.realtime, self.on_done = read_wav(path), sink, realtime, on_done
        self.stop_flag = threading.Event()
        self.paused, self.level, self.error, self.label = False, 0.0, "", "mentee"

    def run(self) -> None:
        step = SR // 10
        t0 = time.monotonic()
        for n, i in enumerate(range(0, len(self.x), step)):
            if self.stop_flag.is_set():
                return
            if self.realtime:
                time.sleep(max(0.0, t0 + n * 0.1 - time.monotonic()))
            self.sink(self.x[i:i + step])
        self.sink(np.zeros(SR, dtype=np.float32))            # trailing silence closes the last utterance
        if self.on_done:
            self.on_done()
