# AI Usage Widget — Codex + Claude Code

Widget flutuante e discreto que mostra, para **Codex** e **Claude Code**:

- **Janela de 5 horas** — % usado (anel), quanto **resta** e em quanto tempo reinicia;
- **Janela semanal** — % usado.

**100% = acesso esgotado.** Se qualquer janela (5h ou semanal) chegar a 100%, o card fica
vermelho, mostra **"Esgotado"** e **"volta em …"** com o tempo até a liberação.

**Todos os percentuais são "quanto já foi USADO"** (barras enchem conforme o uso; 100% = esgotado).

Dois modos de visualização (botão direito → *Cartões compactos* / *Linha única*):

- **Cartões compactos** (228×84 px a 100%): logo, plano, e duas linhas — *5 horas* e *Semana* —
  cada uma com barra, % USADO e tempo até REINICIAR.
- **Linha única** (28 px de altura): `USADO │ Codex 5h ▬ 55% ⏱2h24 · 7d ▬ 80% │ Claude Code 5h ▬ 15% ⏱4h07 · 7d ▬ 74%`.

Visual: desenho com antialiasing (Pillow, supersampling 4×), cantos arredondados de verdade
(extensão SHAPE no X11; cor-chave no Windows) e logos oficiais em `assets/`:
`claude.svg/png` (SVG oficial publicado pela Anthropic em platform.claude.com) e `codex.png`
(ícone oficial do Codex distribuído pela OpenAI na extensão Codex/ChatGPT para VS Code).

Um arquivo Python + pasta `assets/`. Dependências: `tkinter` e **Pillow** (Debian: `python3-pil`;
Windows: `pip install pillow` — os instaladores cuidam disso). Funciona no Debian/Ubuntu
(X11 ou Wayland via XWayland) e no Windows 10/11.

## De onde vêm os dados

| Provedor | Fonte | Observação |
|---|---|---|
| Claude Code | `~/.claude/.credentials.json` → `GET https://api.anthropic.com/api/oauth/usage` | Mesmo dado do `/usage` do Claude Code (`five_hour`, `seven_day`). |
| Codex | Login ChatGPT válido mais recente entre `~/.codex/auth.json` (Codex CLI/IDE) e `~/.hermes/auth.json` → `providers.openai-codex` (Hermes Agent, inclusive perfis) → `GET https://chatgpt.com/backend-api/wham/usage` | Tokens expirados são ignorados. Se a API falhar, usa o último evento `rate_limits` em `~/.codex/sessions/**/*.jsonl` (marcado como **estimado**). |

- O widget **só lê** as credenciais; nunca renova nem grava tokens. Quando o token expira,
  o card avisa ("abra o Claude Code" / "rode `codex login`"); assim que a CLI renovar o
  arquivo, o widget percebe a mudança e consulta de novo.
- Os provedores expõem **percentuais**, não quantidades de tokens; por isso o widget
  mostra "Resta 94,2%" em vez de "2,48M / 5,00M tokens".
- Leitura cujo horário de reinício já passou = **desconhecido** ("—"), qualquer que seja a
  fonte (pode ter havido consumo depois); o widget dispara uma nova consulta na hora.
- 100% só aparece quando a janela está de fato esgotada (99,97% é exibido como 99,9%).
- `--json` expõe apenas `effective_used` (% usado), sem campo de "restante".
- Variáveis respeitadas: `CLAUDE_CONFIG_DIR`, `CODEX_HOME`, `HERMES_HOME`.

## Indicadores

- **Bolinha de status**: verde = API ok · amarela = dado local/cache (passe o mouse para ver o motivo) · vermelha = sem dados.
- **Cores**: acento do provedor até 85% · amarelo de 85% a 99,9% · vermelho em 100%.
- Passe o mouse sobre o card / trecho da linha para ver detalhes (horários exatos de reinício, plano, fonte).

## Instalação

### Debian / Ubuntu

```bash
cd ~/Documentos/ai-usage-widget
./install_linux.sh            # instala python3-tk se faltar, ativa autostart e abre o widget
# ou apenas executar:
python3 ai_usage_widget.py
```

### Windows 11

1. Copie a pasta para o Windows (ex.: `C:\Users\<você>\ai-usage-widget`).
2. PowerShell:
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\install_windows.ps1
   ```
   (instala Python via `winget` se faltar, registra autostart em `HKCU\...\Run` com `pythonw`, abre o widget).
3. Opcional — executável único: `build_windows_exe.bat` → `dist\AIUsageWidget.exe`.

O Claude Code e o Codex precisam estar logados **no próprio Windows** (`%USERPROFILE%\.claude`, `%USERPROFILE%\.codex`).

## Uso

- **Arrastar**: clique e arraste o card (posição salva).
- **Alfinete**: fixa/desfixa sobre as outras janelas.
- **X**: oculta o card (reabra pelo menu); na linha única, fecha o widget.
- **Botão direito**: Atualizar agora · Cartões compactos / Linha única · Tamanho (Pequeno 85%, Normal, Médio 125%, Grande 150%) · Mostrar Codex/Claude Code · Iniciar com o sistema · Reposicionar · Sair.

### Linha de comando

```bash
python3 ai_usage_widget.py --json              # uso atual em JSON (diagnóstico/scripts)
python3 ai_usage_widget.py --scale 0.85        # tamanho da interface (salvo)
python3 ai_usage_widget.py --layout line       # linha única (ou: cards)
python3 ai_usage_widget.py --reset-positions
python3 ai_usage_widget.py --install-autostart | --remove-autostart
python3 ai_usage_widget.py --demo              # dados fictícios, só para ver o visual
```

Configuração: `~/.config/ai-usage-widget/config.json` (Linux) ou
`%APPDATA%\ai-usage-widget\config.json` (Windows) — `refresh_seconds` (padrão 120, mínimo 30),
`scale`, `opacity`, `layout`, posição/visibilidade por provedor.

Escala: no Windows a escala de exibição do sistema (125%, 150%…) é aplicada automaticamente.
No Linux só vale `scale` — o DPI informado pelo X11 costuma vir errado em multi-monitor.

## Limitações conhecidas

- Os endpoints de uso são internos dos provedores (os mesmos usados pelas CLIs) e podem mudar.
- GNOME Wayland: o widget roda via XWayland; "sempre no topo" é mantido reerguendo a janela a cada 2 s.
- Consultas muito frequentes podem receber HTTP 429; o widget respeita `Retry-After` e mantém o último dado.
