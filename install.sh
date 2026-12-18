#!/bin/bash
# One-off install on macOS (Apple Silicon): Python environment, models, optional extras. Safe to re-run.
cd "$(dirname "$0")" || exit 1
export PATH="$HOME/.local/bin:/opt/homebrew/bin:$PATH"

echo "== 1/4 Python environment =="
if ! command -v uv >/dev/null 2>&1; then
  echo "Installing uv (a small Python manager) into ~/.local/bin ..."
  curl -LsSf https://astral.sh/uv/install.sh | sh || true
fi
if command -v uv >/dev/null 2>&1; then
  uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -r requirements.txt || exit 1
else
  PY=""
  for c in python3.13 python3.12 python3.11; do
    if command -v "$c" >/dev/null 2>&1; then PY="$c"; break; fi
  done
  if [ -z "$PY" ]; then
    echo "Could not install uv and no Python 3.11+ found. Install Homebrew, then: brew install uv  and re-run."
    exit 1
  fi
  "$PY" -m venv .venv && .venv/bin/pip install -q -U pip && .venv/bin/pip install -r requirements.txt || exit 1
fi

echo
echo "== 2/4 Speech and embedding models =="
./sufler.sh setup || echo "[!] setup reported a problem, see above"

echo
echo "== 3/4 Local LLM (optional: double-checks every card) =="
if ! command -v ollama >/dev/null 2>&1 && command -v brew >/dev/null 2>&1; then
  read -r -p "Ollama is not installed. Install it with Homebrew now? [Y/n] " a
  if [ -z "$a" ] || [ "$a" = "y" ] || [ "$a" = "Y" ]; then brew install ollama || true; fi
fi
if command -v ollama >/dev/null 2>&1; then
  pgrep -x ollama >/dev/null 2>&1 || (ollama serve >/dev/null 2>&1 &)
  sleep 3
  ollama list 2>/dev/null | grep -q "gemma3:4b" || ollama pull gemma3:4b || true
else
  echo "Skipped. Sufler works without it; install later from https://ollama.com and run: ollama pull gemma3:4b"
fi

echo
echo "== 4/4 Hearing the call (BlackHole) =="
if ./sufler.sh devices 2>/dev/null | grep -qi blackhole; then
  echo "BlackHole is installed."
elif command -v brew >/dev/null 2>&1; then
  read -r -p "BlackHole (virtual audio device) is missing. Install it with Homebrew now? It asks for your Mac password. [Y/n] " a
  if [ -z "$a" ] || [ "$a" = "y" ] || [ "$a" = "Y" ]; then brew install blackhole-2ch || true; fi
else
  echo "BlackHole is missing. Get it from https://existential.audio/blackhole/ (2ch). Until then Sufler listens to the microphone."
fi

echo
echo "== Audio inputs =="
./sufler.sh devices || true
echo
echo "Done. Start with:  ./sufler.sh run   (or double-click 'Start Sufler.command')"
