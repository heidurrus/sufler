"""Sufler — a live prompter for stakeholder role-plays.

  setup      download the speech + embedding models (one-off)
  devices    list audio inputs
  cards      show how the scenario files were cut into cards
  index      (re)build anticipated questions and the search index
  ask        type questions in the terminal and see which card would pop up
  run        start listening and open the UI
"""
from __future__ import annotations

import argparse
import sys
import tarfile
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

from . import config as config_mod
from .cards import load_scenarios

RELEASES = "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/"


def _download(url: str, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    with urllib.request.urlopen(url) as r, open(tmp, "wb") as f:
        total, done, last = int(r.headers.get("Content-Length") or 0), 0, 0.0
        while chunk := r.read(1 << 20):
            f.write(chunk)
            done += len(chunk)
            if time.time() - last > 1:
                last = time.time()
                pct = f"{done * 100 // total}%" if total else f"{done >> 20} MB"
                print(f"\r  {dest.name}: {pct}   ", end="", flush=True)
    tmp.rename(dest)
    print(f"\r  {dest.name}: done      ")


def cmd_setup(cfg, args) -> int:
    models = cfg.path("models_dir")
    models.mkdir(parents=True, exist_ok=True)
    if not (models / "silero_vad.onnx").exists():
        print("Downloading voice-activity model...")
        _download(RELEASES + "silero_vad.onnx", models / "silero_vad.onnx")
    if not (models / cfg.stt_model / "tokens.txt").exists():
        print(f"Downloading speech model {cfg.stt_model} (~480 MB)...")
        arc = models / (cfg.stt_model + ".tar.bz2")
        _download(RELEASES + cfg.stt_model + ".tar.bz2", arc)
        with tarfile.open(arc) as t:
            t.extractall(models, filter="data")
        arc.unlink()
    print(f"Downloading embedding model {cfg.embed_model}...")
    from .embed import Embedder
    try:
        Embedder(cfg.embed_model, models, cfg.path("cache_dir")).embed(["warm up"])
    except Exception as e:
        print(f"[!] Could not load the embedding model: {e}\n    Check the internet connection and run setup again.")
        return 1
    from .llm import Ollama
    llm = Ollama(cfg.ollama_url, cfg.llm_model)
    if llm.check():
        print(f"Ollama: OK, model {cfg.llm_model} is ready.")
    else:
        print(f"Ollama: {llm.reason}\n  The tool works without it, but matching drifted questions is much weaker.\n"
              f"  Fix:  brew install ollama && ollama serve &   then   ollama pull {cfg.llm_model}")
    print("Setup finished.")
    return 0


def cmd_devices(cfg, args) -> int:
    from .audio import list_devices
    for d in list_devices():
        mark = "  <- mentee_device" if cfg.mentee_device and cfg.mentee_device.lower() in d["name"].lower() else ""
        print(f"[{d['index']:>2}] {d['name']}  ({d['channels']} ch, {d['rate']} Hz){mark}")
    return 0


def _load_cards(cfg, only: list[str] | None):
    folder = cfg.path("scenarios_dir")
    scen = load_scenarios(folder) if folder.exists() else {}
    if not scen:
        examples = config_mod.ROOT / "examples"
        scen = load_scenarios(examples) if examples.exists() else {}
        if not scen:
            sys.exit(f"No .md scenarios found in {folder}")
        print(f"[i] {folder} has no scenarios yet — showing the bundled example from {examples}")
    if only:
        missing = [s for s in only if s not in scen]
        if missing:
            sys.exit(f"Unknown scenario(s): {', '.join(missing)}. Available: {', '.join(scen)}")
    return scen


def cmd_cards(cfg, args) -> int:
    scen = _load_cards(cfg, args.scenario)
    for name, cards in scen.items():
        if args.scenario and name not in args.scenario:
            continue
        print(f"\n=== {name}: {len(cards)} cards ===")
        for c in cards:
            print(f"  {c.id:<28} {len(c.text.split()):>4} words  {c.crumb}")
    return 0


def build(cfg, force_questions: bool = False, quiet: bool = False, say=None):
    from .embed import Embedder
    from .index import Index
    from .llm import Ollama
    from .retriever import Retriever
    say = say or ((lambda *a: None) if quiet else print)
    scen = _load_cards(cfg, None)
    cards = [c for cs in scen.values() for c in cs]
    say(f"Scenarios: {len(scen)}, cards: {len(cards)}")
    llm = Ollama(cfg.ollama_url, cfg.llm_model, cfg.llm_timeout)
    if not llm.check():
        say(f"[!] Local LLM off: {llm.reason}")
    Index.generate_questions(cards, llm, cfg.path("cache_dir"), cfg.questions_per_card, say, force_questions,
                             mix=cfg.mix_generated_questions)
    missing = sum(1 for c in cards if not c.questions and not c.fallback)
    if missing:
        say(f"[!] {missing} of {len(cards)} cards have no anticipated questions — matching falls back to card text.")
    say("Loading embedding model...")
    emb = Embedder(cfg.embed_model, cfg.path("models_dir"), cfg.path("cache_dir"))
    index = Index(cards).build(emb)
    say(f"Index ready: {len(index.q_text)} questions (same-card similarity {index.s_hi:.2f}, "
        f"other-card {index.s_lo:.2f})")
    return Retriever(index, emb, llm if llm.ok else None, cfg.show_threshold, cfg.hint_threshold)


def cmd_index(cfg, args) -> int:
    build(cfg, force_questions=args.rebuild)
    return 0


def cmd_ask(cfg, args) -> int:
    r = build(cfg)
    if args.scenario:
        r.set_active(args.scenario)
    print("\nType what a mentee might say (empty line to quit).")
    prev = ""
    while True:
        try:
            q = input("\nmentee> ").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if not q:
            break
        t = time.perf_counter()
        hits = r.search(q, prev)
        ms = (time.perf_counter() - t) * 1000
        print(f"  search: {r.level(hits)} ({ms:.0f} ms)")
        for h in hits:
            print(f"   {h.conf:5.2f}  {r.index.cards[h.idx].crumb}   ~ \"{h.matched}\"")
        if r.llm:
            t = time.perf_counter()
            ids = r.route([("mentee", prev), ("mentee", q)] if prev else [("mentee", q)])
            names = [r.index.cards[i].crumb for i in ids] if ids else ids
            print(f"  LLM referee ({(time.perf_counter() - t) * 1000:.0f} ms): {names}")
        prev = q
    return 0


def cmd_run(cfg, args) -> int:
    import uvicorn
    from .audio import WavSource
    from .server import AudioManager, Engine, UI_KEYS, create_app, load_ui_settings
    from .stt import load_recognizer

    models = cfg.path("models_dir")
    if not (models / cfg.stt_model / "tokens.txt").exists():
        sys.exit("Speech model is missing — run:  ./sufler.sh setup")

    # choices made in the UI last time win over config.toml; command-line flags win over both
    ui = load_ui_settings(cfg)
    for k in UI_KEYS:
        if k in ui:
            setattr(cfg, k, ui[k])
    if args.mentee_device is not None:
        cfg.mentee_device = args.mentee_device
    if args.coach_device is not None:
        cfg.coach_device = args.coach_device
    if args.trigger:
        cfg.trigger = args.trigger

    r = build(cfg)
    scen_names = list(dict.fromkeys(c.scenario for c in r.index.cards))
    if args.scenario:
        r.set_active(args.scenario)
    elif [n for n in ui.get("active", []) if n in scen_names]:
        r.set_active([n for n in ui["active"] if n in scen_names])
    elif len(scen_names) > 1:
        r.set_active([scen_names[0]])          # never mix scenarios by default: their facts differ
    engine = Engine(cfg, r, save_transcript=args.save_transcript)
    engine.builder = lambda say: build(cfg, say=say)

    print("Loading speech model...")
    rec = load_recognizer(models / cfg.stt_model, cfg.stt_threads)

    if args.wav:
        mgr = AudioManager(cfg, engine, rec, models / "silero_vad.onnx")
        engine.sources.append(WavSource(Path(args.wav), mgr.transcriber("mentee").feed, realtime=not args.fast))
        print(f"Dry run from {args.wav}")
    else:
        engine.audio = AudioManager(cfg, engine, rec, models / "silero_vad.onnx")

    if r.llm and cfg.llm_router:
        print("Warming up the local LLM...")
        threading.Thread(target=lambda: (setattr(r, 'route_timeout', 60.0), r.warm_up(), setattr(r, 'route_timeout', 6.0)),
                         daemon=True).start()

    url = f"http://{cfg.host}:{cfg.port}"
    app = create_app(engine)

    def start_audio():
        time.sleep(1.0)
        if engine.audio:
            engine.audio.start()
            print(f"Call audio: {engine.audio.mentee_name or 'none'}"
                  + (f" | your microphone: {engine.audio.coach_name}" if engine.audio.coach_name else ""))
            if engine.audio.warning:
                print(f"[!] {engine.audio.warning}")
        else:
            for s in engine.sources:
                s.start()
        if cfg.open_browser and not args.no_browser:
            webbrowser.open(url)

    threading.Thread(target=start_audio, daemon=True).start()
    print(f"\nSufler is live at {url}   (Ctrl+C to stop)\n")
    uvicorn.run(app, host=cfg.host, port=cfg.port, log_level="warning")
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="sufler", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", type=Path, help="path to config.toml")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("setup")
    sub.add_parser("devices")
    c = sub.add_parser("cards"); c.add_argument("scenario", nargs="*")
    i = sub.add_parser("index"); i.add_argument("--rebuild", action="store_true", help="regenerate all questions")
    a = sub.add_parser("ask"); a.add_argument("scenario", nargs="*")
    r = sub.add_parser("run")
    r.add_argument("scenario", nargs="*", help="scenario file name(s) without .md; default: all")
    r.add_argument("--mentee-device", help="input device carrying the call audio (name part or index)")
    r.add_argument("--coach-device", help="your microphone (optional)")
    r.add_argument("--trigger", choices=["mentee", "all"])
    r.add_argument("--wav", help="dry run: feed a 16-bit wav instead of live audio")
    r.add_argument("--fast", action="store_true", help="with --wav: do not wait in real time")
    r.add_argument("--save-transcript", action="store_true", help="write the session to sessions/*.jsonl")
    r.add_argument("--no-browser", action="store_true")
    args = p.parse_args(argv)
    cfg = config_mod.load(args.config)
    return {"setup": cmd_setup, "devices": cmd_devices, "cards": cmd_cards, "index": cmd_index,
            "ask": cmd_ask, "run": cmd_run}[args.cmd](cfg, args)


if __name__ == "__main__":
    sys.exit(main())
