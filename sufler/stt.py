"""Live speech-to-text: Silero VAD cuts utterances, Parakeet decodes them (and re-decodes while you talk)."""
from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Callable

import numpy as np
import sherpa_onnx

SR = 16000


def load_recognizer(model_dir: Path, threads: int) -> sherpa_onnx.OfflineRecognizer:
    def f(name: str) -> str:
        for cand in (f"{name}.int8.onnx", f"{name}.onnx"):
            if (model_dir / cand).exists():
                return str(model_dir / cand)
        raise FileNotFoundError(f"{name} not found in {model_dir} — run: ./sufler.sh setup")
    return sherpa_onnx.OfflineRecognizer.from_transducer(
        encoder=f("encoder"), decoder=f("decoder"), joiner=f("joiner"), tokens=str(model_dir / "tokens.txt"),
        num_threads=threads, model_type="nemo_transducer", decoding_method="greedy_search")


class Transcriber:
    """One per audio source. feed() 16 kHz mono float32; callbacks fire from the caller's thread."""

    def __init__(self, recognizer, lock: threading.Lock, vad_model: Path, on_partial: Callable[[str], None],
                 on_final: Callable[[str, float], None], min_silence: float = 0.55, threshold: float = 0.5,
                 max_utterance: float = 25.0, partial_interval: float = 0.7):
        cfg = sherpa_onnx.VadModelConfig()
        cfg.silero_vad.model = str(vad_model)
        cfg.silero_vad.threshold = threshold
        cfg.silero_vad.min_silence_duration = min_silence
        cfg.silero_vad.min_speech_duration = 0.25
        cfg.silero_vad.max_speech_duration = max_utterance
        cfg.sample_rate = SR
        self.vad = sherpa_onnx.VoiceActivityDetector(cfg, buffer_size_in_seconds=90)
        self.window = cfg.silero_vad.window_size
        self.rec, self.lock = recognizer, lock
        self.on_partial, self.on_final = on_partial, on_final
        self.partial_interval = partial_interval
        self.buf = np.zeros(0, dtype=np.float32)
        self.offset = 0
        self.started = False
        self.last_partial = 0.0
        self.decode_cost = 0.0
        self.last_text = ""

    def _decode(self, samples: np.ndarray) -> str:
        t = time.perf_counter()
        with self.lock:
            s = self.rec.create_stream()
            s.accept_waveform(SR, samples)
            self.rec.decode_stream(s)
        self.decode_cost = time.perf_counter() - t
        return s.result.text.strip()

    def feed(self, samples: np.ndarray, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        self.buf = np.concatenate([self.buf, samples])
        while self.offset + self.window <= len(self.buf):
            self.vad.accept_waveform(self.buf[self.offset:self.offset + self.window])
            if not self.started and self.vad.is_speech_detected():
                self.started = True
                self.last_partial = now
            self.offset += self.window

        if not self.started:                                    # keep a short pre-roll only
            keep = 12 * self.window
            if len(self.buf) > keep:
                self.offset -= len(self.buf) - keep
                self.buf = self.buf[-keep:]

        # live partial: re-decode what we have so far, not more often than the machine can afford
        gap = max(self.partial_interval, 2.5 * self.decode_cost)
        if self.started and self.vad.empty() and now - self.last_partial >= gap and len(self.buf) > SR * 0.6:
            text = self._decode(self.buf)
            self.last_partial = now
            if text and text != self.last_text:
                self.last_text = text
                self.on_partial(text)

        while not self.vad.empty():                             # utterance finished
            seg = np.asarray(self.vad.front.samples, dtype=np.float32)
            self.vad.pop()
            text = self._decode(seg)
            if text:
                self.on_final(text, len(seg) / SR)
            self.buf = self.buf[self.offset:] if self.vad.is_speech_detected() else np.zeros(0, dtype=np.float32)
            self.offset = 0 if not len(self.buf) else len(self.buf)
            self.started = self.vad.is_speech_detected()
            self.last_text = ""
            self.last_partial = now

    def flush(self) -> None:
        self.vad.flush()
        while not self.vad.empty():
            seg = np.asarray(self.vad.front.samples, dtype=np.float32)
            self.vad.pop()
            text = self._decode(seg)
            if text:
                self.on_final(text, len(seg) / SR)
