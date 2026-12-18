"""Configuration: defaults + optional config.toml in the project root."""
from __future__ import annotations

import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


@dataclass
class Config:
    # where things live
    scenarios_dir: str = "scenarios"
    models_dir: str = "models"
    cache_dir: str = ".cache"
    sessions_dir: str = "sessions"

    # audio: substring of the input device name; "" = system default / not used
    mentee_device: str = "BlackHole"     # system audio (the call) via a loopback device
    coach_device: str = ""               # your microphone; "" = do not transcribe yourself
    trigger: str = "mentee"              # "mentee" = only the mentee's speech shows cards, "all" = any speech

    # speech recognition
    stt_model: str = "sherpa-onnx-nemo-parakeet-tdt-0.6b-v2-int8"
    stt_threads: int = 4
    vad_min_silence: float = 0.8         # seconds of silence that end an utterance
    vad_threshold: float = 0.5
    max_utterance: float = 25.0
    partial_interval: float = 0.7        # seconds between live re-decodes

    # retrieval
    embed_model: str = "BAAI/bge-base-en-v1.5"
    questions_per_card: int = 14
    show_threshold: float = 0.50         # 0..1 confidence needed to replace the main card
    hint_threshold: float = 0.15         # below this the utterance is treated as "not about the scenario"
    min_words: int = 3
    card_mode: str = "auto"               # "auto": a new question replaces the card; "manual": it waits until you take it
    hold_seconds: float = 5.0            # a card stays on screen at least this long before the next one replaces it
    merge_gap: float = 1.6               # a pause shorter than this inside one question does not split it
    mix_generated_questions: bool = False  # add LLM-written questions to cards that already have hand-written ones
    save_log: bool = False               # write every heard line and decision to sessions/*.jsonl

    # local LLM (optional but strongly recommended)
    ollama_url: str = "http://127.0.0.1:11434"
    llm_model: str = "gemma3:4b"
    llm_router: bool = True              # let the LLM double-check the card after every utterance
    llm_timeout: float = 20.0

    # ui
    host: str = "127.0.0.1"
    port: int = 8765
    open_browser: bool = True

    def path(self, name: str) -> Path:
        p = Path(getattr(self, name)).expanduser()
        return p if p.is_absolute() else ROOT / p


def load(path: Path | None = None) -> Config:
    cfg = Config()
    path = path or ROOT / "config.toml"
    if path.exists():
        data = tomllib.loads(path.read_text(encoding="utf-8"))
        known = {f.name for f in fields(Config)}
        for k, v in data.items():
            if k in known:
                setattr(cfg, k, v)
            else:
                print(f"[config] unknown key ignored: {k}")
    return cfg
