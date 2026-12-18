#!/bin/bash
cd "$(dirname "$0")" || exit 1
export PATH="$HOME/.local/bin:/opt/homebrew/bin:$PATH"
if command -v ollama >/dev/null 2>&1; then
  pgrep -x ollama >/dev/null 2>&1 || (ollama serve >/dev/null 2>&1 &)
fi
bash ./sufler.sh run "$@"
echo
read -r -p "Sufler stopped. Press Enter to close this window. "
