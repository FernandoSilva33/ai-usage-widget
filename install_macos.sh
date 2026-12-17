#!/usr/bin/env bash
# Verifica dependências (tkinter + Pillow), configura o widget para iniciar com
# o login (LaunchAgent em ~/Library/LaunchAgents) e abre o widget.
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

PY="${PYTHON:-python3}"
if ! command -v "$PY" >/dev/null 2>&1; then
  echo "Python 3 não encontrado. Instale com:  brew install python   (ou baixe em python.org)" >&2
  exit 1
fi

if ! "$PY" -c "import tkinter" 2>/dev/null; then
  echo "tkinter ausente. O Python do Homebrew e o instalador do python.org já o incluem;" >&2
  echo "com pyenv, reinstale após 'brew install tcl-tk'." >&2
  exit 1
fi

if ! "$PY" -c "import PIL" 2>/dev/null; then
  echo "Instalando Pillow…"
  "$PY" -m pip install --user pillow || "$PY" -m pip install pillow
fi

chmod +x "$DIR/ai_usage_widget.py"
"$PY" -I "$DIR/ai_usage_widget.py" --install-autostart
echo "Autostart configurado (LaunchAgent). Iniciando o widget…"
nohup "$PY" -I "$DIR/ai_usage_widget.py" >/dev/null 2>&1 &
echo "Pronto. Clique com o botão direito no widget para opções."
