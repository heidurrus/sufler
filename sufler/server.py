"""The live engine + local web UI (FastAPI, websocket)."""
from __future__ import annotations

import asyncio
import json
import re
import subprocess
import sys
import threading
import time
import traceback
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse
from markdown_it import MarkdownIt

from .config import Config, ROOT
from .retriever import Hit, Retriever, classify, looks_unfinished

UI_KEYS = ("mentee_device", "coach_device", "trigger", "llm_router", "show_threshold", "card_mode", "hold_seconds",
           "mix_generated_questions", "save_log")

MD = MarkdownIt("commonmark", {"html": False}).enable("table")


def load_ui_settings(cfg: Config) -> dict:
    """Choices made in the UI (devices, sensitivity, scenario...) survive restarts in .cache/ui.json."""
    try:
        return json.loads((cfg.path("cache_dir") / "ui.json").read_text(encoding="utf-8"))
    except Exception:
        return {}


class AudioManager:
    """Owns the live input devices; lets the UI switch them without restarting."""

    def __init__(self, cfg: Config, engine: "Engine", recognizer, vad_model: Path):
        self.cfg, self.engine, self.rec, self.vad = cfg, engine, recognizer, vad_model
        self.lock = threading.Lock()
        self.warning = ""
        self.mentee_name = ""           # what is actually open right now
        self.coach_name = ""

    def transcriber(self, label: str):
        from .stt import Transcriber
        box = {}

        # an error while choosing a card must never kill the audio thread: the transcript has to keep running
        def on_final(text, dur):
            try:
                self.engine.on_final(label, text, dur, box["t"].decode_cost * 1000)
            except Exception:
                traceback.print_exc()

        def on_partial(text):
            try:
                self.engine.on_partial(label, text)
            except Exception:
                traceback.print_exc()
        box["t"] = Transcriber(self.rec, self.lock, self.vad, on_partial, on_final,
                               self.cfg.vad_min_silence, self.cfg.vad_threshold, self.cfg.max_utterance,
                               self.cfg.partial_interval)
        return box["t"]

    def devices(self) -> list[dict]:
        from .audio import list_devices
        try:
            return list_devices()
        except Exception as e:
            self.warning = f"Cannot list audio devices: {e}"
            return []

    def stop(self) -> None:
        for s in self.engine.sources:
            s.stop_flag.set()
        for s in self.engine.sources:
            if s.is_alive():
                s.join(timeout=2)
        self.engine.sources = []

    def start(self, rescan: bool = False) -> None:
        """(Re)open the devices named in cfg.mentee_device / cfg.coach_device."""
        from .audio import DeviceSource, find_device
        self.stop()
        if rescan:                                   # pick up headphones plugged in after start
            try:
                import sounddevice as sd
                sd._terminate()
                sd._initialize()
            except Exception:
                pass
        self.warning = ""
        try:
            mentee = find_device(self.cfg.mentee_device)
            fallback = find_device("") if mentee is None else None
        except Exception as e:                       # no audio backend at all
            self.warning = f"Audio is unavailable: {e}"
            self.mentee_name = self.coach_name = ""
            return
        if mentee is None:
            if fallback is None:
                self.warning = "No audio input devices found."
                self.mentee_name = self.coach_name = ""
                return
            self.warning = (f"No input device matching '{self.cfg.mentee_device}'. Listening to "
                            f"'{fallback['name']}' instead: every voice it hears shows cards.")
            mentee = fallback
        src = DeviceSource(mentee, self.transcriber("mentee").feed, "mentee")
        src.paused = self.engine.paused
        self.engine.sources.append(src)
        self.mentee_name = mentee["name"]
        self.coach_name = ""
        if self.cfg.coach_device:
            coach = find_device(self.cfg.coach_device)
            if coach and coach["index"] != mentee["index"]:
                c = DeviceSource(coach, self.transcriber("coach").feed, "coach")
                c.paused = self.engine.paused
                self.engine.sources.append(c)
                self.coach_name = coach["name"]
        for s in self.engine.sources:
            s.start()


class Engine:
    def __init__(self, cfg: Config, retriever: Retriever, save_transcript: bool = False):
        self.cfg, self.r = cfg, retriever
        self.cards = retriever.index.cards
        self.loop: asyncio.AbstractEventLoop | None = None
        self.clients: set[WebSocket] = set()
        self.turns: deque[tuple[str, str, float]] = deque(maxlen=40)
        self.main_dec: dict | None = None     # the decision on screen (a card, or "not in the script")
        self.next_dec: dict | None = None     # a decision waiting its turn
        self.main_since = 0.0
        self.qid = 0                          # one id per question; several utterances can belong to one
        self._last_q: dict | None = None      # {"end", "text", "source", "qid", "prev"} of the latest trigger utterance
        self._timer: threading.Timer | None = None
        self.pinned = False
        self.paused = False
        self.sources: list = []
        self.utt = 0
        self.trigger_utt = 0          # last utterance that asked for a decision (answers for older ones are stale)
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="router")
        self.stats = {"stt_ms": 0, "search_ms": 0, "llm_ms": 0}
        self.log = None
        self.set_logging(save_transcript or cfg.save_log)
        self._state_lock = threading.RLock()
        self._consider_lock = threading.RLock()
        self._defer = None                    # (timer, args) for a half-finished sentence we are waiting on
        self._speaking: dict[str, float] = {}  # source -> when its last live partial arrived
        self.audio: AudioManager | None = None      # None in --wav dry runs
        self.builder = None                          # callable(progress) -> Retriever, set by the CLI
        self.reloading = False

    # ----------------------------------------------------------------- plumbing
    def set_logging(self, on: bool) -> None:
        if on and self.log is None:
            d = self.cfg.path("sessions_dir")
            d.mkdir(parents=True, exist_ok=True)
            self.log = open(d / time.strftime("session-%Y%m%d-%H%M%S.jsonl"), "a", encoding="utf-8")
        elif not on and self.log is not None:
            self.log.close()
            self.log = None

    def _log(self, event: str, **data) -> None:
        if self.log:
            self.log.write(json.dumps({"t": round(time.time(), 2), "event": event, **data}, ensure_ascii=False) + "\n")
            self.log.flush()

    def emit(self, event: dict) -> None:
        if self.loop is None:
            return
        msg = json.dumps(event, ensure_ascii=False)
        asyncio.run_coroutine_threadsafe(self._broadcast(msg), self.loop)

    async def _broadcast(self, msg: str) -> None:
        for ws in list(self.clients):
            try:
                await ws.send_text(msg)
            except Exception:
                self.clients.discard(ws)

    def card_payload(self, i: int) -> dict:
        c = self.cards[i]
        return {"i": i, "id": c.id, "scenario": c.scenario, "scenario_title": c.scenario_title, "path": c.path,
                "title": c.title, "html": MD.render(c.text), "summary": c.summary}

    def init_payload(self) -> dict:
        scen: dict[str, dict] = {}
        for c in self.cards:
            scen.setdefault(c.scenario, {"name": c.scenario, "title": c.scenario_title, "cards": 0})["cards"] += 1
        active = sorted({self.cards[int(i)].scenario for i in self.r.active_idx})
        return {"type": "init", "cards": [self.card_payload(i) for i in range(len(self.cards))],
                "scenarios": list(scen.values()), "active": active, "main": self.main_dec, "next": self.next_dec,
                "pinned": self.pinned,
                "paused": self.paused, "llm": bool(self.r.llm and self.r.llm.ok),
                "llm_model": self.r.llm.model if self.r.llm else "", "questions": self.r.index.has_llm_questions,
                "trigger": self.cfg.trigger, "settings": self.settings_payload()}

    # ----------------------------------------------------------------- speech events (called from audio threads)
    def _triggers(self, source: str) -> bool:
        return self.cfg.trigger == "all" or source == "mentee"

    def _prev_mentee(self) -> str:
        now = time.time()
        for s, t, ts in reversed(self.turns):
            if self._triggers(s) and now - ts < 60:
                return t
        return ""

    def _title(self, i: int | None) -> str:
        return self.cards[i].crumb if i is not None and 0 <= i < len(self.cards) else ""

    def on_partial(self, source: str, text: str) -> None:
        self._speaking[source] = time.time()
        self.emit({"type": "partial", "source": source, "text": text})     # the transcript is live, cards are not

    def on_final(self, source: str, text: str, dur: float, stt_ms: float = 0.0) -> None:
        """One decision per question, and only once the speaker has finished."""
        self.stats["stt_ms"] = int(stt_ms)
        now = time.time()
        spoke_until = now - stt_ms / 1000.0 - self.cfg.vad_min_silence      # when the voice actually stopped
        started = spoke_until - dur
        triggers = self._triggers(source)
        with self._consider_lock:
            last = self._last_q
            # a short pause inside one question must not turn it into two
            cont = bool(triggers and last and last["source"] == source and started - last["end"] < self.cfg.merge_gap)
            waiting, self._defer = self._defer, None
            if waiting is not None:
                waiting[0].cancel()
                if not cont:                                  # the half-sentence we were waiting on stands as it is
                    self._consider(*waiting[1])
            if not triggers:
                self._last_q = None                           # the other side spoke: the question is closed
            prev = last["prev"] if cont else self._prev_mentee()
            self.turns.append((source, text, now))
            self.utt += 1
            utt = self.utt
            self.emit({"type": "final", "source": source, "text": text, "utt": utt})
            self._log("heard", source=source, text=text, utt=utt)
            if not triggers:
                return
            full = (last["text"] + " " + text) if cont else text
            self._last_q = {"end": spoke_until, "text": full, "source": source, "qid": last["qid"] if cont else None,
                            "prev": prev, "utt": utt}
            if len(full.split()) < self.cfg.min_words:
                return
            if looks_unfinished(full):                        # give the speaker a moment to finish the sentence
                self._arm_defer(self.cfg.merge_gap + 0.6, (utt, full, prev), source, now, now + 10)
                return
            self._consider(utt, full, prev)

    def _arm_defer(self, delay: float, args: tuple, source: str, heard_at: float, give_up_at: float) -> None:
        timer = threading.Timer(delay, self._consider_later, args=(args, source, heard_at, give_up_at))
        timer.daemon = True
        self._defer = (timer, args)
        timer.start()

    def _consider_later(self, args: tuple, source: str, heard_at: float, give_up_at: float) -> None:
        with self._consider_lock:
            if self._defer is None or self._defer[1][0] != args[0]:
                return                                        # a continuation arrived and took over
            if self._speaking.get(source, 0) > heard_at and time.time() < give_up_at:
                self._arm_defer(0.7, args, source, heard_at, give_up_at)     # they are talking again: keep waiting
                return
            self._defer = None
            try:
                self._consider(*args)
            except Exception:
                traceback.print_exc()

    def _consider(self, utt: int, full: str, prev: str) -> None:
        """A finished utterance from the side that triggers cards: is it a question, and what answers it?"""
        last = self._last_q
        if last is None or last.get("utt") != utt:
            return
        kind = classify(full)
        t = time.perf_counter()
        hits = self.r.search(full, prev)
        self.stats["search_ms"] = int((time.perf_counter() - t) * 1000)
        level = self.r.level(hits)
        verbatim = bool(hits) and hits[0].sim >= 0.9          # said almost word for word: no need to ask anyone
        if kind == "other" and not verbatim:                  # chatter: nothing on screen changes
            self._log("ignored", utt=utt, text=full, top=self._title(hits[0].idx) if hits else "",
                      conf=round(hits[0].conf, 2) if hits else None)
            return
        if last["qid"] is None:
            self.qid += 1
            last["qid"] = self.qid
        self.trigger_utt = utt
        ctx = {"utt": utt, "q": last["qid"], "text": full, "kind": kind, "hits": hits, "level": level, "strong": verbatim}
        if verbatim or not (self.cfg.llm_router and self.r.llm and self.r.llm.ok):
            self._decide(ctx, None)
        else:                                                 # let the referee settle it, then decide once
            self.emit({"type": "thinking", "utt": utt})
            turns = [(s, x) for s, x, _ in self.turns]
            self.pool.submit(self._route_then_decide, ctx, turns)

    def _route_then_decide(self, ctx: dict, turns) -> None:
        try:
            self._route_then_decide_inner(ctx, turns)
        except Exception:
            traceback.print_exc()
            self._decide(ctx, None)                           # fall back to the plain search result

    def _route_then_decide_inner(self, ctx: dict, turns) -> None:
        if ctx["utt"] != self.trigger_utt:                    # a newer question is already here
            return
        t = time.perf_counter()
        ids = self.r.route(turns)
        self.stats["llm_ms"] = int((time.perf_counter() - t) * 1000)
        if ctx["utt"] != self.trigger_utt:
            return
        if ids == [] and self.r.last_route_kind == "small_talk" and not ctx["strong"]:
            self._log("ignored", utt=ctx["utt"], text=ctx["text"], reason="LLM: small talk")
            self.emit({"type": "thinking", "utt": ctx["utt"], "done": True})
            return
        self._decide(ctx, ids, asked_llm=True)

    def _decide(self, ctx: dict, ids: list[int] | None, asked_llm: bool = False) -> None:
        hits, level, kind = ctx["hits"], ctx["level"], ctx["kind"]
        choice, via, alts = None, "search", hits[:2]
        if ids:                                               # the referee picked a card
            choice, via = ids[0], "llm"
            alts = [Hit(i, self.cards[i].id, 0.0, 1.0, "", "llm") for i in ids[1:]] + [h for h in hits if h.idx not in ids]
        elif hits and level == "show" and (ids is None or ctx["strong"]):
            # no referee (or it failed): trust a confident search. Referee said "nothing": only a strong match survives
            choice, alts = hits[0].idx, hits[1:]
        elif kind != "question":                              # a pitch that matches no card: not our business
            self._log("ignored", utt=ctx["utt"], text=ctx["text"], reason="proposal without a card")
            return
        top = hits[0] if hits else None
        dec = {"q": ctx["q"], "utt": ctx["utt"], "i": choice, "none": choice is None,
               "fallback": self.r.fallback_idx if choice is None else None,
               "alts": [{"i": h.idx, "conf": round(h.conf, 2)} for h in alts[:2]],
               "query": ctx["text"], "via": via, "asked_llm": asked_llm,
               "conf": round(top.conf, 2) if top else None,
               "matched": top.matched if top and choice == top.idx else ""}
        self._log("decision", utt=ctx["utt"], q=ctx["q"], text=ctx["text"], kind=kind, level=level,
                  shown=self._title(choice) or "NOT IN THE SCRIPT", via=via, llm_ids=[self._title(i) for i in ids or []],
                  llm_asked=asked_llm, search=[{"card": self._title(h.idx), "conf": round(h.conf, 2), "q": h.matched}
                                               for h in hits])
        self._present(dec)

    # ----------------------------------------------------------------- what is on screen
    def _present(self, dec: dict) -> None:
        """Put a decision on screen without yanking away a card that is still being read."""
        with self._state_lock:
            cur = self.main_dec
            same_question = cur is not None and cur.get("q") == dec["q"]
            same_card = cur is not None and not dec["none"] and cur.get("i") == dec["i"]
            manual = self.cfg.card_mode == "manual" or self.pinned
            wait = self.cfg.hold_seconds - (time.time() - self.main_since)
            if cur is None or same_question or same_card or (not manual and wait <= 0):
                self._set_main(dec, flash=not same_card)
                return
            self.next_dec = dec
            self._cancel_timer()
            if not manual:
                self._timer = threading.Timer(wait, self._promote, args=(dec["q"],))
                self._timer.daemon = True
                self._timer.start()
        self.emit({"type": "card", "slot": "next", "dec": dec})

    def _cancel_timer(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _set_main(self, dec: dict, flash: bool = True) -> None:
        with self._state_lock:
            self._cancel_timer()
            self.main_dec, self.main_since = dec, time.time()
            if self.next_dec is not None and (self.next_dec.get("q") == dec.get("q") or self.next_dec is dec):
                self.next_dec = None
            nxt = self.next_dec
        self.emit({"type": "card", "slot": "main", "dec": dec, "flash": flash})
        self.emit({"type": "card", "slot": "next", "dec": nxt})

    def _promote(self, qid=None) -> None:
        """The waiting card takes the screen: hold time is over, or the coach pressed Space."""
        with self._state_lock:
            nxt = self.next_dec
            if nxt is None or (qid is not None and (nxt.get("q") != qid or self.pinned or self.cfg.card_mode == "manual")):
                return
            self.next_dec = None
        self._set_main(nxt)

    # ----------------------------------------------------------------- settings (everything the UI can change)
    def settings_payload(self) -> dict:
        a = self.audio
        return {"type": "settings",
                "devices": [d["name"] for d in a.devices()] if a else [],
                "mentee_device": a.mentee_name if a else "", "coach_device": a.coach_name if a else "",
                "dry_run": a is None, "warning": a.warning if a else "",
                "trigger": self.cfg.trigger, "llm_router": bool(self.cfg.llm_router),
                "llm_available": bool(self.r.llm and self.r.llm.ok),
                "llm_model": self.cfg.llm_model, "show_threshold": round(float(self.r.show_thr), 2),
                "card_mode": self.cfg.card_mode, "hold_seconds": self.cfg.hold_seconds,
                "mix_generated_questions": bool(self.cfg.mix_generated_questions), "save_log": self.log is not None,
                "sessions_dir": str(self.cfg.path("sessions_dir")),
                "has_fallback": self.r.fallback_idx is not None,
                "scenarios_dir": str(self.cfg.path("scenarios_dir")), "reloading": self.reloading}

    def _save_ui(self) -> None:
        data = {k: getattr(self.cfg, k) for k in UI_KEYS}
        data["active"] = [] if self.r.scope.all() else sorted({self.cards[int(i)].scenario for i in self.r.active_idx})
        try:
            d = self.cfg.path("cache_dir")
            d.mkdir(parents=True, exist_ok=True)
            (d / "ui.json").write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        except Exception:
            pass

    def apply_settings(self, msg: dict) -> None:
        restart_audio = False
        for key in ("mentee_device", "coach_device"):
            if key in msg and isinstance(msg[key], str) and msg[key] != getattr(self.cfg, key):
                setattr(self.cfg, key, msg[key])
                restart_audio = True
        if msg.get("trigger") in ("mentee", "all"):
            self.cfg.trigger = msg["trigger"]
        if "llm_router" in msg:
            self.cfg.llm_router = bool(msg["llm_router"])
        if "show_threshold" in msg:
            try:
                v = min(1.5, max(0.1, float(msg["show_threshold"])))
                self.cfg.show_threshold = self.r.show_thr = v
            except (TypeError, ValueError):
                pass
        if msg.get("card_mode") in ("auto", "manual"):
            self.cfg.card_mode = msg["card_mode"]
            if self.cfg.card_mode == "manual":
                self._cancel_timer()
        if "hold_seconds" in msg:
            try:
                self.cfg.hold_seconds = min(30.0, max(0.0, float(msg["hold_seconds"])))
            except (TypeError, ValueError):
                pass
        if "save_log" in msg:
            self.cfg.save_log = bool(msg["save_log"])
            self.set_logging(self.cfg.save_log)
        if "mix_generated_questions" in msg and bool(msg["mix_generated_questions"]) != bool(self.cfg.mix_generated_questions):
            self.cfg.mix_generated_questions = bool(msg["mix_generated_questions"])
            self._save_ui()
            self.reload()                                  # the index has to be rebuilt with the other question set
        if self.audio and (restart_audio or msg.get("rescan")):
            self.audio.start(rescan=bool(msg.get("rescan")))
        self._save_ui()

    def reload(self) -> None:
        """Re-read the scenario files (after editing them) without restarting."""
        if self.reloading or self.builder is None:
            return
        self.reloading = True

        def work():
            try:
                self.emit({"type": "progress", "text": "Reloading scenarios…"})
                active = sorted({self.cards[int(i)].scenario for i in self.r.active_idx})
                was_all = bool(self.r.scope.all())
                r = self.builder(lambda *a: self.emit({"type": "progress", "text": " ".join(map(str, a)).strip()}))
                r.show_thr = self.r.show_thr
                names = {c.scenario for c in r.index.cards}
                keep = [n for n in active if n in names]
                r.set_active(None if was_all or not keep else keep)
                self._cancel_timer()
                self.r, self.cards, self.main_dec, self.next_dec, self._last_q = r, r.index.cards, None, None, None
                self.reloading = False
                self.emit(self.init_payload())
                self.emit({"type": "progress", "text": f"Reloaded: {len(self.cards)} cards.", "done": True})
            except BaseException as e:                    # build() exits when the folder is empty
                self.reloading = False
                self.emit({"type": "progress", "text": f"Reload failed: {e}", "done": True, "error": True})
        threading.Thread(target=work, daemon=True, name="reload").start()

    # ----------------------------------------------------------------- commands from the UI
    def manual_search(self, q: str) -> dict:
        hits = self.r.search(q, k=6) if q.strip() else []
        return {"type": "results", "q": q,
                "hits": [{"i": h.idx, "conf": round(h.conf, 2), "matched": h.matched} for h in hits]}

    def command(self, msg: dict) -> dict | None:
        cmd = msg.get("cmd")
        if cmd == "search":
            return self.manual_search(str(msg.get("q", "")))
        if cmd == "pin":
            self.pinned = bool(msg.get("on"))
            if self.pinned:
                self._cancel_timer()
            self.emit({"type": "state", "pinned": self.pinned, "paused": self.paused})
        elif cmd == "pause":
            self.paused = bool(msg.get("on"))
            for s in self.sources:
                s.paused = self.paused
            self.emit({"type": "state", "pinned": self.pinned, "paused": self.paused})
        elif cmd == "clear":                               # wipe the transcript and the conversation context
            self.turns.clear()
            self._last_q = None
            if self._defer is not None:
                self._defer[0].cancel()
                self._defer = None
            self.trigger_utt = self.utt                    # late referee answers for old lines are dropped
            self._cancel_timer()
            self.next_dec = None
            if msg.get("card"):
                self.main_dec, self.pinned = None, False
            self.emit({"type": "cleared", "card": bool(msg.get("card")), "pinned": self.pinned})
        elif cmd == "pick":                                # the coach chose a card by hand
            i = int(msg.get("i", -1))
            if 0 <= i < len(self.cards):
                self._log("picked_by_hand", card=self._title(i), instead_of=self._title((self.main_dec or {}).get("i")))
                self._set_main({"q": None, "utt": 0, "i": i, "none": False, "fallback": None, "alts": msg.get("alts") or [],
                                "query": "", "via": "hand", "asked_llm": False, "conf": None, "matched": ""}, flash=True)
        elif cmd == "take":                                # Space: the waiting card takes the screen
            self._promote()
        elif cmd == "scenario":
            names = msg.get("names") or None
            self.r.set_active(names)
            self._cancel_timer()
            self.main_dec, self.next_dec, self._last_q = None, None, None
            self._save_ui()
            return self.init_payload()
        elif cmd == "settings":
            return self.settings_payload()
        elif cmd == "set":
            self.apply_settings(msg)
            self.emit(self.settings_payload())
        elif cmd == "reload":
            self.reload()
        elif cmd == "add_scenario":
            return self.add_scenario(str(msg.get("name", "")), msg.get("text"), bool(msg.get("overwrite")))
        elif cmd == "open_folder":
            return self.open_folder(str(msg.get("which", "scenarios")))
        return None

    def add_scenario(self, name: str, text, overwrite: bool) -> dict:
        """Save a file dropped into the UI to the scenarios folder and re-index."""
        stem = re.sub(r"\.(md|markdown|txt)$", "", name.strip(), flags=re.I)
        stem = re.sub(r"[^\w .\-]+", "-", stem, flags=re.U).strip(" .-")[:80]
        if not stem or stem.startswith("_") or not isinstance(text, str) or not text.strip():
            return {"type": "added", "ok": False, "name": name, "error": "Empty file or unusable name."}
        if len(text) > 2_000_000:
            return {"type": "added", "ok": False, "name": name, "error": "File is larger than 2 MB."}
        folder = self.cfg.path("scenarios_dir")
        folder.mkdir(parents=True, exist_ok=True)
        dest = folder / f"{stem}.md"
        if dest.exists() and not overwrite:
            return {"type": "added", "ok": False, "exists": True, "name": dest.name,
                    "error": f"{dest.name} already exists."}
        dest.write_text(text, encoding="utf-8")
        self._log("scenario_added", file=dest.name)
        self.reload()
        return {"type": "added", "ok": True, "name": dest.name}

    def open_folder(self, which: str) -> dict:
        folder = self.cfg.path("sessions_dir" if which == "sessions" else "scenarios_dir")
        folder.mkdir(parents=True, exist_ok=True)
        try:
            if sys.platform == "darwin":
                subprocess.Popen(["open", str(folder)])
            elif sys.platform.startswith("win"):
                subprocess.Popen(["explorer", str(folder)])
            else:
                subprocess.Popen(["xdg-open", str(folder)])
            return {"type": "opened", "ok": True, "path": str(folder)}
        except Exception as e:
            return {"type": "opened", "ok": False, "path": str(folder), "error": str(e)}

    def status(self) -> dict:
        return {"type": "status", "paused": self.paused, "reloading": self.reloading, **self.stats,
                "sources": [{"label": s.label, "level": round(min(1.0, s.level * 12), 3), "error": s.error}
                            for s in self.sources]}


def create_app(engine: Engine) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None)
    html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")

    @app.on_event("startup")
    async def _startup():
        engine.loop = asyncio.get_running_loop()

        async def ticker():
            while True:
                await asyncio.sleep(0.5)
                if engine.clients:
                    await engine._broadcast(json.dumps(engine.status()))
        asyncio.create_task(ticker())

    @app.get("/", response_class=HTMLResponse)
    async def index():
        return html

    @app.websocket("/ws")
    async def ws(sock: WebSocket):
        await sock.accept()
        engine.clients.add(sock)
        try:
            await sock.send_text(json.dumps(engine.init_payload(), ensure_ascii=False))
            while True:
                msg = json.loads(await sock.receive_text())
                reply = await asyncio.get_running_loop().run_in_executor(None, engine.command, msg)
                if reply is not None:
                    if reply.get("type") == "init":
                        await engine._broadcast(json.dumps(reply, ensure_ascii=False))
                    else:
                        await sock.send_text(json.dumps(reply, ensure_ascii=False))
        except WebSocketDisconnect:
            pass
        except Exception:
            pass
        finally:
            engine.clients.discard(sock)

    return app
