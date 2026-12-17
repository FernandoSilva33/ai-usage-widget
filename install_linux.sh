#!/usr/bin/env bash
# Instala dependências (python3-tk) e configura o widget para iniciar com a sessão.
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if ! python3 -c "import tkinter" 2>/dev/null; then
  echo "Instalando python3-tk (requer sudo)…"
  sudo apt-get update -qq && sudo apt-get install -y python3-tk
fi

if ! python3 -I -c "import PIL" 2>/dev/null; then
  echo "Instalando python3-pil (requer sudo)…"
  sudo apt-get install -y python3-pil
fi

chmod +x "$DIR/ai_usage_widget.py"
python3 -I "$DIR/ai_usage_widget.py" --install-autostart
echo "Autostart configurado. Iniciando o widget…"
nohup python3 -I "$DIR/ai_usage_widget.py" >/dev/null 2>&1 &
echo "Pronto. Clique com o botão direito no widget para opções."
