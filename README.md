# Sufler

A live prompter for stakeholder role-plays. You play the stakeholder, someone interviews you, and Sufler listens to the call, shows a running transcript and pulls up the scenario card that holds the answer to what was just asked.

Everything runs locally on a Mac: audio, speech recognition, search and the optional LLM. Nothing is sent anywhere.

![Sufler during a session](docs/screenshot.png)

## How it works

1. Your scenario is a Markdown file. Sufler cuts it into small **cards** by heading.
2. Each card carries a list of **questions people might ask** about it, in their words rather than the scenario's. You write them; a local LLM fills in for cards that have none.
3. During the call, speech is transcribed live. Nothing on screen changes while someone is still talking.
4. When the speaker has finished, Sufler decides **once per question**: small talk is ignored, a question or a pitch is matched against the cards (meaning-based, plus keywords), and a local LLM referee confirms or corrects the match.
5. If no card answers the question, you get an explicit **Not in the script** card instead of the nearest wrong one, so you know not to invent facts.
6. A card stays on screen for a few seconds at least. One that arrives sooner waits as **Next**; Space brings it up.

## Requirements

- Mac with Apple Silicon, 16 GB RAM is enough
- [BlackHole 2ch](https://existential.audio/blackhole/) to capture call audio (optional: without it Sufler listens to the microphone)
- [Ollama](https://ollama.com) with a small model (optional: the referee and automatic question writing)

## Install

Double-click **Install Sufler.command**, or run:

```bash
bash install.sh
```

The script installs `uv`, builds a Python environment in `.venv`, downloads the speech model (~480 MB) and the embedding model (~210 MB), and offers to install Ollama (`gemma3:4b`, ~3 GB) and BlackHole through Homebrew.

## Hearing the call

macOS does not let apps record system audio directly, so the call is routed through BlackHole:

1. Open **Audio MIDI Setup** → "+" → **Create Multi-Output Device**.
2. Tick your headphones (or speakers) and **BlackHole 2ch**. Keep the headphones as the primary device.
3. In Teams / Zoom / Meet set **Speaker = Multi-Output Device**. Leave the microphone as it is.

You hear the call as usual and Sufler gets a copy. On first run macOS asks whether the terminal may use the microphone: allow it.

Check with `./sufler.sh devices`; in the UI the `call` meter should move when the other side talks.

Without BlackHole, Sufler falls back to the default microphone and reacts to every voice it hears, including yours.

## Run

Double-click **Start Sufler.command**, or:

```bash
./sufler.sh run                 # every scenario in scenarios/
./sufler.sh run my-scenario     # one file, name without .md
```

The UI opens at `http://127.0.0.1:8765`. After that everything is controlled from the window, no commands needed.

- **Scenario** (top left): only the cards of the selected scenario are searched. With several files in `scenarios/` the first one is selected, never all of them at once, because their facts differ.
- **Next**: a card that arrived while you were still reading the current one. It takes over by itself after the hold time, or at once when you press Space. In manual mode it waits for Space.
- **Clear**: wipes the transcript and the conversation context. Shift+click also clears the card.
- **Settings**: call audio device, your microphone, whether your own voice may trigger cards, whether a new card appears by itself or on Space, how long a card stays, how eagerly cards switch, LLM referee on/off, session log, reload scenarios after editing a file, rescan audio devices after plugging in headphones. Choices are remembered between runs.

| Key | Action |
|---|---|
| `Space` | show the waiting Next card now |
| `/` | search the scenario by hand (by meaning) |
| `B` | browse all cards |
| `1` `2` | switch to a neighbouring card |
| `←` | previous card |
| `C` | clear the transcript (`Shift+C` also clears the card) |
| `P` | pin the current card |
| `M` | pause listening |
| `,` | settings |

Clicking a line in the transcript searches for it.

## Adding your own scenarios

One `.md` file per scenario. Add it from the window: **Settings → Add file…**, or drop the file onto the window. Sufler copies it into `scenarios/` and re-indexes; **Open folder** shows that folder in Finder. You can also put files there by hand and press **Reload scenarios**.

While `scenarios/` is empty, Sufler shows the fictional example from `examples/`.

**`scenarios/` is git-ignored on purpose.** Scenario files usually contain material you should not publish, so nothing in that folder is ever committed. Keep it that way unless you are sure.

### File format

```markdown
# Acme Corp — warehouse returns          <- scenario name, shown in the drop-down

## Money                                 <- optional group; becomes the coloured label on the card
### Budget                               <- one card
> "Two hundred and forty thousand, approved for this year."

- covers software, services and internal time
- do not reveal next year's figure unless asked about follow-on funding

<!-- ask:
How much can you spend on this?
What funding do we have?
Is there money set aside?
Could there be more in a later phase?
-->

### Timeline
...
```

Rules:

- `#` is the scenario title. Every lower heading with text under it becomes a card. A section longer than ~170 words is split at paragraph breaks, so prefer many small headings.
- If you use two heading levels, the upper one is the group label shown on the card. Each group name gets its own colour, so you can tell at a glance what kind of card came up.
- The `<!-- ask: ... -->` block holds one question per line. It is never displayed. These lines are what the card is found by, so write them the way people actually talk: short, vague, with different vocabulary than the card. Statements work as well as questions ("We could just replace the scanners").
- A card that contains `<!-- fallback -->` is the scenario's **Not in the script** card: it is never matched, it is shown when a question has no answer in the scenario. Put there what the character says when they do not know, and who to send people to. Without one, Sufler shows a generic note.
- Files whose name starts with `_` are skipped. Use that for notes and drafts.
- After editing a file press **Settings → Reload scenarios**.

### Checking a scenario without a call

```bash
./sufler.sh cards        # how the files were cut into cards
./sufler.sh ask          # type what an interviewer might say, see which card comes up
./sufler.sh run --wav recording.wav     # replay a 16-bit wav as if it were the call
```

### Tuning

The reliable loop: a question missed its card during a session → add that question, in the words that were used, to the card's `ask` block → Settings → Reload scenarios.

To find misses after a session, turn on **Settings → Session log**: `sessions/*.jsonl` then holds every heard line, what the search and the referee proposed, and what was shown.

With Ollama running, Sufler writes ~14 questions for every card that has no hand-written ones (5–10 s per card, cached in `.cache/`). Hand-written questions are more precise, so by default generated ones are not mixed into cards that already have their own; Settings can change that.

## Configuration

Most things are set in the Settings panel. `config.toml` (copy `config.example.toml`) is for the rest:

- `scenarios_dir`: another folder for your scenarios
- `mentee_device`, `coach_device`: part of an input device name; `coach_device` adds your own microphone to the transcript without letting it trigger cards
- `vad_min_silence`, `merge_gap`: raise if questions get cut at pauses
- `llm_model`, `llm_router`: any model from `ollama list`; avoid models with a thinking mode, they make the referee slow

## Models

| Job | Model | Runs on |
|---|---|---|
| Speech recognition | NVIDIA Parakeet TDT 0.6b v2 (English) via sherpa-onnx | CPU |
| Utterance boundaries | Silero VAD | CPU |
| Semantic search | BAAI bge-base-en-v1.5 via fastembed | CPU |
| Referee, question writing | gemma3:4b via Ollama (optional) | GPU |

Roughly 1.2 GB of memory for speech, 0.5 GB for embeddings and 4 GB for the LLM.

## Privacy

Internet is needed only to download models during install. The transcript lives in memory and is gone when you close Sufler. The session log (Settings, off by default) writes it to `sessions/*.jsonl`, which is git-ignored; a red “● log” in the header shows it is on. Tell the other side before you use it.

## Troubleshooting

- **`call` meter does not move**: the call app is not playing into the Multi-Output Device, or the terminal has no microphone permission (System Settings → Privacy & Security → Microphone).
- **"LLM off" in the header**: Ollama is not running or the model is not pulled. `ollama serve`, `ollama pull gemma3:4b`, restart.
- **Card comes late**: the referee is slow on this machine. Turn it off in Settings; the search then decides at once, but “Not in the script” becomes less reliable.
- **Wrong card**: press `1` / `2` or `/`. If it keeps happening, the section is probably too broad: split it with sub-headings and add `ask` lines.
- **Volume keys stop working**: a macOS limitation of Multi-Output Devices. Adjust volume in the call app or on the headphones.

## Status

English only. Built and tested on Linux with synthesized and recorded speech; audio capture through BlackHole and the Ollama referee have had little real-world use so far. Do a dry run before a session that matters.

## License

The code is under the MIT License, see [LICENSE](LICENSE). The speech, embedding and LLM models are not part of this repository: the installer downloads them, and each comes under its own licence.
