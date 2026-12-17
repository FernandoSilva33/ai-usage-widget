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

Um arquivo Python + pasta `assets/`. Dependências: `tkinter` e **Pillow** (os instaladores
cuidam disso).

## Compatibilidade

| Sistema | Status | Observações |
|---|---|---|
| **Debian / Ubuntu (Linux)** | ✅ Suporte total | X11 nativo ou Wayland via XWayland. Cantos arredondados via extensão SHAPE do X11. |
| **Windows 10/11** | ✅ Suporte total | Transparência por cor-chave (`-transparentcolor`), escala de exibição do sistema aplicada automaticamente, autostart no Registro (`HKCU\...\Run`). |
| **macOS (Intel e Apple Silicon)** | ✅ Funcional | Requer Python 3.9+ com tkinter (o do Homebrew ou do instalador python.org já inclui) e Pillow via `pip`. Cantos **quadrados** (o Tk do macOS não tem o recurso de transparência por cor nem a extensão SHAPE — limitação do toolkit, não do widget); o app aparece no Dock; o "iniciar com o sistema" usa um **LaunchAgent** em `~/Library/LaunchAgents/`. Em telas Retina, ajuste o tamanho com botão direito → Tamanho ou `--scale`. |

Requisitos: Python **3.9+** e Pillow. Credenciais das CLIs (Claude Code / Codex) logadas
na própria máquina — o widget nunca as cria nem renova.

## Instalação

### Debian / Ubuntu

```bash
cd ai-usage-widget
./install_linux.sh            # instala python3-tk/python3-pil se faltar, ativa autostart e abre o widget
# ou apenas executar:
python3 ai_usage_widget.py
```

Em outras distros (Fedora, Arch…): instale `python3-tkinter` e `python3-pillow` pelo
gerenciador da distro e rode `python3 ai_usage_widget.py`. O autostart usa um arquivo
`.desktop` em `~/.config/autostart/` (funciona em GNOME/KDE/XFCE).

### Windows 10/11

1. Copie a pasta para o Windows (ex.: `C:\Users\<você>\ai-usage-widget`).
2. PowerShell:
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\install_windows.ps1
   ```
   (instala Python via `winget` se faltar, instala Pillow, registra autostart em
   `HKCU\...\Run` com `pythonw` e abre o widget).
3. Opcional — executável único: `build_windows_exe.bat` → `dist\AIUsageWidget.exe`.

O Claude Code e o Codex precisam estar logados **no próprio Windows**
(`%USERPROFILE%\.claude`, `%USERPROFILE%\.codex`).

### macOS

1. Tenha um Python 3.9+ com tkinter — o **Homebrew** (`brew install python`) ou o
   instalador do **python.org** já incluem. Com `pyenv`, instale o `tcl-tk` do Homebrew
   antes de compilar (`brew install tcl-tk && PYTHON_CONFIGURE_OPTS="--with-tcltk-libs=…" pyenv install 3.12`).
2. No terminal, dentro da pasta do projeto:
   ```bash
   ./install_macos.sh         # confere tkinter/Pillow (instala Pillow via pip), cria o
                              # LaunchAgent e abre o widget
   # ou apenas executar:
   python3 ai_usage_widget.py
   ```
3. Para remover o autostart: `python3 ai_usage_widget.py --remove-autostart`
   (ou botão direito → desmarque *Iniciar com o sistema*).

O Claude Code e o Codex precisam estar logados **no próprio Mac** (`~/.claude`, `~/.codex`).

## De onde vêm os dados

O widget usa **exatamente as mesmas credenciais e endpoints que as próprias CLIs** usam
para o `/usage` — por isso os números são os oficiais, não estimativas (exceto o fallback
do Codex, marcado como *estimado*).

### Claude Code

1. Lê `~/.claude/.credentials.json` (ou o diretório de `CLAUDE_CONFIG_DIR`) e pega o
   campo `claudeAiOauth`: `accessToken` (OAuth), `expiresAt` e `subscriptionType` (o plano,
   ex. *max*).
2. Se o token estiver expirado, o card avisa "abra o Claude Code para renová-lo" e para
   de consultar — assim que a CLI renovar o arquivo, o widget percebe e tenta de novo.
3. Chama `GET https://api.anthropic.com/api/oauth/usage` com o header
   `Authorization: Bearer <accessToken>` (mesmo endpoint do `/usage` dentro do Claude Code).
4. Da resposta lê `five_hour` e `seven_day`; cada janela traz `utilization_precise`
   (fallback: `utilization`) = **% já usado** e `resets_at` = quando a janela reinicia.
   `null` = a janela ainda não começou (mostrado como 0%).

### Codex

1. Procura logins ChatGPT/Codex válidos nos arquivos:
   - `~/.codex/auth.json` — Codex CLI/IDE (campo `tokens.access_token`);
   - `~/.hermes/auth.json` e `~/.hermes/profiles/*/auth.json` — Hermes Agent
     (campo `providers.openai-codex.tokens`, mesma conta ChatGPT).
   (Diretórios ajustáveis por `CODEX_HOME` e `HERMES_HOME`.)
2. Decodifica o claim `exp` do JWT de cada token, **descarta os expirados** e usa o
   login mais novo; pega o `account_id` (ou `chatgpt_account_id` do JWT).
3. Chama `GET https://chatgpt.com/backend-api/wham/usage` com `Authorization: Bearer`,
   headers `originator: codex_cli_rs` e `ChatGPT-Account-Id` (mesmo endpoint que o Codex
   usa). Responde `rate_limit.primary_window` / `secondary_window` com `used_percent`,
   `reset_at` (ou `reset_after_seconds`) e `limit_window_seconds`; as janelas são atribuídas
   a 5h/semanal pela duração. O plano vem de `plan_type`.
4. **Fallback (estimado):** se a API falhar por motivo que não seja autenticação, o widget
   lê o último evento `rate_limits` gravado pelo Codex em `~/.codex/sessions/**/*.jsonl`
   e mostra o dado com a bolinha amarela (dado local/cache).

### Regras gerais

- O widget **só lê** as credenciais; nunca renova nem grava tokens.
- Os provedores expõem **percentuais**, não quantidades de tokens; por isso o widget
  mostra "Resta 94,2%" em vez de "2,48M / 5,00M tokens".
- Leitura cujo horário de reinício já passou = **desconhecido** ("—"); o widget dispara
  uma nova consulta na hora.
- 100% só aparece quando a janela está de fato esgotada (99,97% é exibido como 99,9%).
- `--json` expõe apenas `effective_used` (% usado), sem campo de "restante".
- Variáveis respeitadas: `CLAUDE_CONFIG_DIR`, `CODEX_HOME`, `HERMES_HOME`.

## Indicadores

- **Bolinha de status**: verde = API ok · amarela = dado local/cache (passe o mouse para ver o motivo) · vermelha = sem dados.
- **Cores**: acento do provedor até 85% · amarelo de 85% a 99,9% · vermelho em 100%.
- Passe o mouse sobre o card / trecho da linha para ver detalhes (horários exatos de reinício, plano, fonte).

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

Configuração: `~/.config/ai-usage-widget/config.json` (Linux e macOS) ou
`%APPDATA%\ai-usage-widget\config.json` (Windows) — `refresh_seconds` (padrão 120, mínimo 30),
`scale`, `opacity`, `layout`, posição/visibilidade por provedor.

Escala: no Windows a escala de exibição do sistema (125%, 150%…) é aplicada automaticamente.
No Linux e macOS só vale `scale` — o DPI informado pelo servidor gráfico costuma vir errado
em multi-monitor (Linux) ou em telas Retina (macOS).

## Limitações conhecidas

- Os endpoints de uso são internos dos provedores (os mesmos usados pelas CLIs) e podem mudar.
- GNOME Wayland: o widget roda via XWayland; "sempre no topo" é mantido reerguendo a janela a cada 2 s.
- macOS: cantos quadrados e ícone no Dock (limitações do Tk no Aqua); em Retina o texto pode
  precisar de `--scale` ajustado conforme a versão do Tk.
- Consultas muito frequentes podem receber HTTP 429; o widget respeita `Retry-After` e mantém o último dado.

## Licença

[MIT](LICENSE) — use, modifique e distribua livremente, sem garantia.
