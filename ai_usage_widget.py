#!/usr/bin/env python3
"""
AI Usage Widget — mostra o consumo das janelas de 5h e semanal do Codex e do
Claude Code num widget flutuante discreto. Roda em Linux (X11/XWayland),
Windows 10/11 e macOS usando tkinter + Pillow.

Fontes de dados (somente leitura; o widget nunca grava credenciais):
  * Claude Code: ~/.claude/.credentials.json  ->  GET api.anthropic.com/api/oauth/usage
  * Codex:       ~/.codex/auth.json           ->  GET chatgpt.com/backend-api/wham/usage
                 fallback: último evento `rate_limits` em ~/.codex/sessions/**/*.jsonl

Os provedores informam apenas PERCENTUAIS (não há total de tokens exposto).
100% em qualquer janela = acesso esgotado até o reinício daquela janela.
"""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import glob
import json
import math
import os
import queue
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from typing import Optional

APP_NAME = "ai-usage-widget"
VERSION = "1.0.0"
IS_WIN = sys.platform.startswith("win")
IS_MAC = sys.platform == "darwin"
SINGLE_INSTANCE_PORT = 47831

CLAUDE_USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
CODEX_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"

FIVE_HOURS = 5 * 3600
ONE_WEEK = 7 * 86400


# --------------------------------------------------------------------------- #
# Caminhos / configuração
# --------------------------------------------------------------------------- #
def config_dir() -> str:
    if IS_WIN:
        base = os.environ.get("APPDATA") or os.path.expanduser(r"~\AppData\Roaming")
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, APP_NAME)


def claude_dir() -> str:
    return os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude")


def codex_dir() -> str:
    return os.environ.get("CODEX_HOME") or os.path.join(os.path.expanduser("~"), ".codex")


DEFAULT_CONFIG = {
    "refresh_seconds": 120,
    "scale": 1.0,
    "opacity": 0.97,
    "layout": "cards",                      # cards | line
    "line": {"pinned": True, "x": None, "y": None},
    "providers": {
        "codex": {"visible": True, "pinned": True, "x": None, "y": None},
        "claude": {"visible": True, "pinned": True, "x": None, "y": None},
    },
}


def _merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in (over or {}).items():
        out[k] = _merge(base[k], v) if isinstance(v, dict) and isinstance(base.get(k), dict) else v
    return out


def _atomic_write_json(path: str, data) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def load_config() -> dict:
    path = os.path.join(config_dir(), "config.json")
    try:
        with open(path, encoding="utf-8") as fh:
            return _merge(DEFAULT_CONFIG, json.load(fh))
    except (OSError, ValueError):
        return json.loads(json.dumps(DEFAULT_CONFIG))


def save_config(cfg: dict) -> None:
    try:
        _atomic_write_json(os.path.join(config_dir(), "config.json"), cfg)
    except OSError:
        pass


# --------------------------------------------------------------------------- #
# Modelo de dados
# --------------------------------------------------------------------------- #
@dataclass
class Window:
    used: float                      # 0..100 no momento da leitura
    resets_at: Optional[float]       # epoch (s)
    window_seconds: Optional[int] = None

    def effective_used(self, now: Optional[float] = None, trust_reset: bool = False) -> Optional[float]:
        """% usado agora. Se o reinício já passou, a leitura ficou velha:
        devolvemos None (desconhecido) — pode ter havido consumo depois do
        reinício — até chegar uma leitura nova (o App força a consulta).
        `trust_reset=True` só existe para testes/diagnóstico."""
        now = now or time.time()
        if self.resets_at and self.resets_at <= now:
            return 0.0 if trust_reset else None
        return max(0.0, min(100.0, float(self.used)))

    def seconds_to_reset(self, now: Optional[float] = None) -> Optional[float]:
        if not self.resets_at:
            return None
        now = now or time.time()
        left = self.resets_at - now
        if left <= 0 and self.window_seconds:
            # janela já reiniciou; a próxima só começa com novo uso
            return None
        return max(0.0, left)


@dataclass
class Usage:
    provider: str
    five_hour: Optional[Window] = None
    weekly: Optional[Window] = None
    plan: Optional[str] = None
    source: str = "api"              # api | local | cache | none
    observed_at: float = field(default_factory=time.time)
    note: Optional[str] = None       # aviso não fatal (ex.: usando dados locais)
    error: Optional[str] = None      # erro fatal (sem dados)

    @property
    def has_data(self) -> bool:
        return self.five_hour is not None or self.weekly is not None

    def used(self, w: Optional[Window], now: Optional[float] = None) -> Optional[float]:
        if w is None:
            return None
        return w.effective_used(now, trust_reset=False)

    def to_dict(self) -> dict:
        d = asdict(self)
        now = time.time()
        for key in ("five_hour", "weekly"):
            w: Optional[Window] = getattr(self, key)
            if w:
                eu = self.used(w, now)
                d[key]["effective_used"] = None if eu is None else round(eu, 2)
                d[key]["seconds_to_reset"] = w.seconds_to_reset(now)
        d["exhausted"] = exhausted(self)
        return d

    @staticmethod
    def from_dict(d: dict) -> "Usage":
        def w(x):
            return Window(x["used"], x.get("resets_at"), x.get("window_seconds")) if x else None
        return Usage(
            provider=d["provider"], five_hour=w(d.get("five_hour")), weekly=w(d.get("weekly")),
            plan=d.get("plan"), source=d.get("source", "cache"),
            observed_at=d.get("observed_at", 0), note=d.get("note"), error=d.get("error"),
        )


def release_seconds(blocked: list, now: Optional[float] = None) -> Optional[float]:
    """Tempo até liberar o acesso: o MAIOR reinício entre as janelas esgotadas
    (None se algum reinício necessário for desconhecido)."""
    resets = [w.seconds_to_reset(now) for w in blocked]
    if not resets or any(r is None for r in resets):
        return None
    return max(resets)


def exhausted(u: Usage) -> bool:
    return any((u.used(w) or 0) >= 100 for w in (u.five_hour, u.weekly))


class ProviderError(Exception):
    def __init__(self, msg: str, *, auth: bool = False, retry_after: Optional[float] = None):
        super().__init__(msg)
        self.auth = auth
        self.retry_after = retry_after


# --------------------------------------------------------------------------- #
# HTTP util
# --------------------------------------------------------------------------- #
def http_json(url: str, headers: dict, timeout: float = 15) -> dict:
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise ProviderError(f"não autorizado (HTTP {e.code})", auth=True) from None
        if e.code == 429:
            ra = e.headers.get("Retry-After") if e.headers else None
            try:
                ra_s = float(ra) if ra else 300.0
            except ValueError:
                ra_s = 300.0
            raise ProviderError("limite de consultas (HTTP 429)", retry_after=ra_s) from None
        raise ProviderError(f"HTTP {e.code}") from None
    except urllib.error.URLError as e:
        raise ProviderError(f"sem conexão ({e.reason})") from None
    except (TimeoutError, socket.timeout):
        raise ProviderError("tempo esgotado") from None
    except ValueError:
        raise ProviderError("resposta inválida") from None


def parse_iso(s) -> Optional[float]:
    if not s:
        return None
    if isinstance(s, (int, float)):
        return float(s)
    try:
        s = str(s).replace("Z", "+00:00")
        return dt.datetime.fromisoformat(s).timestamp()
    except ValueError:
        return None


def jwt_exp(token: str) -> Optional[float]:
    try:
        part = token.split(".")[1]
        part += "=" * (-len(part) % 4)
        return float(json.loads(base64.urlsafe_b64decode(part)).get("exp"))
    except Exception:
        return None


# --------------------------------------------------------------------------- #
# Claude Code
# --------------------------------------------------------------------------- #
def claude_credentials_path() -> str:
    return os.path.join(claude_dir(), ".credentials.json")


def fetch_claude() -> Usage:
    path = claude_credentials_path()
    try:
        with open(path, encoding="utf-8") as fh:
            oauth = (json.load(fh) or {}).get("claudeAiOauth") or {}
    except FileNotFoundError:
        raise ProviderError("credenciais não encontradas — faça login no Claude Code", auth=True)
    except (OSError, ValueError):
        raise ProviderError("não foi possível ler as credenciais do Claude Code")

    token = oauth.get("accessToken")
    if not token:
        raise ProviderError("sem token OAuth — faça login no Claude Code (`claude`)", auth=True)
    exp = oauth.get("expiresAt")
    if exp and float(exp) / 1000 < time.time():
        raise ProviderError("token expirado — abra o Claude Code para renová-lo", auth=True)

    data = http_json(CLAUDE_USAGE_URL, {
        "Authorization": f"Bearer {token}",
        "anthropic-beta": "oauth-2025-04-20",
        "Accept": "application/json",
        "User-Agent": f"{APP_NAME}/{VERSION}",
    })

    if not isinstance(data, dict) or "five_hour" not in data or "seven_day" not in data:
        raise ProviderError("formato de resposta inesperado da API do Claude")

    def win(d, secs):
        if d is None:
            return Window(0.0, None, secs)   # null documentado: janela ainda não iniciada
        if not isinstance(d, dict):
            raise ProviderError("formato de janela inesperado da API do Claude")
        u = d.get("utilization_precise")
        if u is None:
            u = d.get("utilization")
        if not isinstance(u, (int, float)):
            raise ProviderError("utilização ausente na resposta do Claude")
        return Window(float(u), parse_iso(d.get("resets_at")), secs)

    return Usage(
        provider="claude",
        five_hour=win(data.get("five_hour"), FIVE_HOURS),
        weekly=win(data.get("seven_day"), ONE_WEEK),
        plan=oauth.get("subscriptionType"),
        source="api",
    )


# --------------------------------------------------------------------------- #
# Codex
# --------------------------------------------------------------------------- #
def _assign_windows(windows: list[Window]) -> tuple[Optional[Window], Optional[Window]]:
    five = weekly = None
    rest = []
    for w in windows:
        if w.window_seconds and w.window_seconds <= 6 * 3600:
            five = five or w
        elif w.window_seconds and w.window_seconds >= 6 * 86400:
            weekly = weekly or w
        else:
            rest.append(w)
    for w in rest:          # sem duração conhecida: primary = 5h, secondary = semanal
        if five is None:
            five = w
        elif weekly is None:
            weekly = w
    return five, weekly


def hermes_dirs() -> list[str]:
    home = os.path.expanduser("~")
    dirs = []
    if os.environ.get("HERMES_HOME"):
        dirs.append(os.environ["HERMES_HOME"])
    dirs.append(os.path.join(home, ".hermes"))
    dirs += sorted(glob.glob(os.path.join(home, ".hermes", "profiles", "*")))
    out, seen = [], set()
    for d in dirs:
        k = os.path.normcase(os.path.abspath(d))
        if k not in seen:
            seen.add(k)
            out.append(d)
    return out


def codex_credential_files() -> list[str]:
    """Arquivos onde pode haver login ChatGPT/Codex (OAuth). O Codex CLI/IDE
    usa ~/.codex/auth.json; o Hermes Agent guarda o seu em
    ~/.hermes/auth.json -> providers.openai-codex (mesma conta ChatGPT)."""
    files = [os.path.join(codex_dir(), "auth.json")]
    files += [os.path.join(d, "auth.json") for d in hermes_dirs()]
    return [f for f in files if os.path.isfile(f)]


def _codex_tokens_from(path: str) -> Optional[dict]:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh) or {}
    except (OSError, ValueError):
        return None
    if isinstance(data.get("tokens"), dict):                      # formato Codex CLI
        return data["tokens"]
    prov = (data.get("providers") or {}).get("openai-codex")      # formato Hermes
    if isinstance(prov, dict) and isinstance(prov.get("tokens"), dict):
        return prov["tokens"]
    return None


def _jwt_claims(token: str) -> dict:
    try:
        part = token.split(".")[1]
        part += "=" * (-len(part) % 4)
        return json.loads(base64.urlsafe_b64decode(part)) or {}
    except Exception:
        return {}


def codex_tokens() -> list[tuple[str, str, Optional[str]]]:
    """[(arquivo, access_token, account_id)] válidos, do token mais novo ao mais velho."""
    now = time.time()
    found = []
    for path in codex_credential_files():
        t = _codex_tokens_from(path)
        if not t or not t.get("access_token"):
            continue
        claims = _jwt_claims(t["access_token"])
        exp = claims.get("exp")
        if exp and float(exp) < now:
            continue
        acct = t.get("account_id") or (claims.get("https://api.openai.com/auth") or {}).get(
            "chatgpt_account_id")
        found.append((float(exp or 0), path, t["access_token"], acct))
    found.sort(key=lambda x: x[0], reverse=True)
    return [(p, tok, acct) for _, p, tok, acct in found]


def fetch_codex_api() -> Usage:
    cands = codex_tokens()
    if not cands:
        raise ProviderError("nenhum login Codex válido — rode `codex login`", auth=True)
    last: Optional[ProviderError] = None
    data = None
    for path, token, acct in cands:
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "User-Agent": "codex_cli_rs",
            "originator": "codex_cli_rs",
        }
        if acct:
            headers["ChatGPT-Account-Id"] = acct
        try:
            data = http_json(CODEX_USAGE_URL, headers)
            break
        except ProviderError as e:
            last = e
            if not e.auth:          # 429/rede: não adianta tentar outro token
                raise
    if data is None:
        raise last or ProviderError("falha ao consultar o Codex")
    if not isinstance(data, dict):
        raise ProviderError("formato de resposta inesperado da API do Codex")

    now = time.time()
    rl = data.get("rate_limit") or {}
    wins = []
    for key in ("primary_window", "secondary_window"):
        w = rl.get(key)
        if not isinstance(w, dict):
            continue
        reset = w.get("reset_at")
        if reset is None and w.get("reset_after_seconds") is not None:
            reset = now + float(w["reset_after_seconds"])
        up = w.get("used_percent")
        if not isinstance(up, (int, float)):
            raise ProviderError("used_percent ausente na resposta do Codex")
        wins.append(Window(float(up), parse_iso(reset), w.get("limit_window_seconds")))
    if not wins:
        raise ProviderError("resposta sem janelas de limite")
    five, weekly = _assign_windows(wins)
    return Usage(provider="codex", five_hour=five, weekly=weekly,
                 plan=data.get("plan_type"), source="api")


def _tail_lines(path: str, max_bytes: int = 4 * 1024 * 1024) -> list[bytes]:
    with open(path, "rb") as fh:
        fh.seek(0, os.SEEK_END)
        size = fh.tell()
        fh.seek(max(0, size - max_bytes))
        chunk = fh.read()
    lines = chunk.split(b"\n")
    if size > max_bytes:
        lines = lines[1:]          # primeira linha provavelmente cortada
    return lines


def fetch_codex_local() -> Optional[Usage]:
    """Último snapshot `rate_limits` gravado pelo Codex nas sessões locais."""
    root = os.path.join(codex_dir(), "sessions")
    files = glob.glob(os.path.join(root, "**", "*.jsonl"), recursive=True)
    if not files:
        return None
    stamped = []
    for p in files:
        try:
            stamped.append((os.path.getmtime(p), p))
        except OSError:          # removido durante a busca
            pass
    stamped.sort(reverse=True)
    best: Optional[Usage] = None
    for mtime, path in stamped[:200]:
        # um evento nunca é mais novo que o mtime do arquivo: se já temos algo
        # mais recente que este arquivo, os demais não podem superá-lo.
        if best is not None and mtime < best.observed_at:
            break
        u = _last_rate_limit_in(path, mtime)
        if u and (best is None or u.observed_at > best.observed_at):
            best = u
    return best


def _last_rate_limit_in(path: str, mtime: float) -> Optional[Usage]:
    try:
        lines = _tail_lines(path)
    except OSError:
        return None
    for raw in reversed(lines):
        if b'"rate_limits"' not in raw:
            continue
        try:
            ev = json.loads(raw)
        except ValueError:
            continue
        payload = ev.get("payload") or ev.get("msg") or {}
        rl = payload.get("rate_limits") or {}
        if not isinstance(rl, dict) or not rl.get("primary"):
            continue
        ts = parse_iso(ev.get("timestamp")) or mtime
        wins = []
        for key in ("primary", "secondary"):
            w = rl.get(key)
            if not isinstance(w, dict):
                continue
            reset = w.get("resets_at")
            if reset is None and w.get("resets_in_seconds") is not None:
                reset = ts + float(w["resets_in_seconds"])
            mins = w.get("window_minutes")
            up = w.get("used_percent")
            if not isinstance(up, (int, float)):
                continue
            wins.append(Window(float(up), parse_iso(reset), int(mins) * 60 if mins else None))
        if not wins:
            continue
        five, weekly = _assign_windows(wins)
        return Usage(provider="codex", five_hour=five, weekly=weekly,
                     plan=rl.get("plan_type"), source="local", observed_at=ts)
    return None


# --------------------------------------------------------------------------- #
# Coletor com cache e backoff
# --------------------------------------------------------------------------- #
PROVIDERS = {
    "codex": {"title": "Codex", "accent": "#8b9dff", "logo": "codex.png"},
    "claude": {"title": "Claude Code", "accent": "#d97757", "logo": "claude.png"},
}


def _cred_mtime(provider: str) -> float:
    paths = codex_credential_files() if provider == "codex" else [claude_credentials_path()]
    m = 0.0
    for p in paths:
        try:
            m = max(m, os.path.getmtime(p))
        except OSError:
            pass
    return m


class Collector:
    def __init__(self):
        self.cache_path = os.path.join(config_dir(), "cache.json")
        self.cache: dict[str, Usage] = {}
        self.next_api_try: dict[str, float] = {}
        self.rate_block_until: dict[str, float] = {}   # HTTP 429: nem "force" atravessa
        self.cred_mtime: dict[str, float] = {}
        self.last_err: dict[str, Optional[str]] = {}
        try:
            with open(self.cache_path, encoding="utf-8") as fh:
                for k, v in json.load(fh).items():
                    self.cache[k] = Usage.from_dict(v)
        except (OSError, ValueError, KeyError, TypeError):
            pass

    def _save_cache(self):
        try:
            _atomic_write_json(self.cache_path, {k: asdict(v) for k, v in self.cache.items()})
        except OSError:
            pass

    def collect(self, provider: str, force: bool = False) -> Usage:
        now = time.time()
        mtime = _cred_mtime(provider)
        creds_changed = mtime != self.cred_mtime.get(provider)
        self.cred_mtime[provider] = mtime
        api_err: Optional[str] = None

        rate_blocked = now < self.rate_block_until.get(provider, 0)
        if not rate_blocked and (force or creds_changed
                                 or now >= self.next_api_try.get(provider, 0)):
            try:
                u = fetch_claude() if provider == "claude" else fetch_codex_api()
                self.cache[provider] = u
                self.next_api_try.pop(provider, None)
                self._save_cache()
                return u
            except ProviderError as e:
                api_err = str(e)
                delay = e.retry_after or (600 if e.auth else 60)
                self.next_api_try[provider] = now + delay
                if e.retry_after:
                    self.rate_block_until[provider] = now + e.retry_after
        else:
            api_err = self.last_err.get(provider)
        self.last_err[provider] = api_err

        if provider == "codex":
            local = fetch_codex_local()
            cached = self.cache.get("codex")
            if local and (not cached or local.observed_at >= cached.observed_at):
                local.note = api_err
                return local

        cached = self.cache.get(provider)
        if cached:
            c = Usage(**{**cached.__dict__})
            c.source = "cache"
            c.note = api_err
            return c
        return Usage(provider=provider, source="none", error=api_err or "sem dados")


# --------------------------------------------------------------------------- #
# Formatação pt-BR
# --------------------------------------------------------------------------- #
def _cap_below_100(v: float, step: float) -> float:
    """Nunca exibir 100% para algo que ainda não esgotou (99,97 -> 99,9)."""
    return min(v, 100 - step) if v < 100 else v


def fmt_pct(v: float) -> str:
    return f"{_cap_below_100(v, 0.1):.1f}".replace(".", ",") + "%"


def fmt_delta(secs: Optional[float]) -> str:
    if secs is None:
        return "—"
    secs = int(secs)
    if secs < 60:
        return "<1min"
    d, rem = divmod(secs, 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    if d:
        return f"{d}d {h}h"
    if h:
        return f"{h}h {m:02d}min"
    return f"{m}min"


def fmt_when(ts: float) -> str:
    t = dt.datetime.fromtimestamp(ts)
    if t.date() == dt.date.today():
        return t.strftime("%H:%M")
    return t.strftime("%d/%m %H:%M")


# --------------------------------------------------------------------------- #
# Autostart
# --------------------------------------------------------------------------- #
def _launch_command() -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable]
    exe = sys.executable
    if IS_WIN:
        w = os.path.join(os.path.dirname(exe), "pythonw.exe")
        if os.path.exists(w):
            exe = w
    return [exe, os.path.abspath(__file__)]


def autostart_enabled() -> bool:
    if IS_WIN:
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                r"Software\Microsoft\Windows\CurrentVersion\Run") as k:
                winreg.QueryValueEx(k, APP_NAME)
                return True
        except OSError:
            return False
    if IS_MAC:
        return os.path.exists(_launchagent_path())
    return os.path.exists(_desktop_autostart_path())


LAUNCH_AGENT_LABEL = "dev." + APP_NAME


def _launchagent_path() -> str:
    return os.path.join(os.path.expanduser("~"), "Library", "LaunchAgents",
                        f"{LAUNCH_AGENT_LABEL}.plist")


def _launchctl(args: list[str]) -> None:
    try:
        subprocess.run(["launchctl", *args], capture_output=True, timeout=10)
    except Exception:
        pass


def _write_launchagent(enable: bool) -> str:
    path = _launchagent_path()
    domain = f"gui/{os.getuid()}"
    target = f"{domain}/{LAUNCH_AGENT_LABEL}"
    if enable:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        from xml.sax.saxutils import escape
        args = "\n".join(f"    <string>{escape(c)}</string>" for c in _launch_command())
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(
                '<?xml version="1.0" encoding="UTF-8"?>\n'
                '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
                '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
                '<plist version="1.0">\n<dict>\n'
                f"  <key>Label</key><string>{LAUNCH_AGENT_LABEL}</string>\n"
                "  <key>ProgramArguments</key>\n"
                f"  <array>\n{args}\n  </array>\n"
                "  <key>RunAtLoad</key><true/>\n"
                "</dict>\n</plist>\n"
            )
        _launchctl(["bootout", target])          # recarrega se já estava registrado
        _launchctl(["bootstrap", domain, path])
    else:
        _launchctl(["bootout", target])
        if os.path.exists(path):
            os.remove(path)
    return path


def _desktop_autostart_path() -> str:
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, "autostart", f"{APP_NAME}.desktop")


def set_autostart(enable: bool) -> str:
    cmd = _launch_command()
    if IS_WIN:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Run", 0,
                            winreg.KEY_SET_VALUE) as k:
            if enable:
                winreg.SetValueEx(k, APP_NAME, 0, winreg.REG_SZ,
                                  " ".join(f'"{c}"' for c in cmd))
            else:
                try:
                    winreg.DeleteValue(k, APP_NAME)
                except FileNotFoundError:
                    pass
        return r"HKCU\Software\Microsoft\Windows\CurrentVersion\Run\\" + APP_NAME
    if IS_MAC:
        return _write_launchagent(enable)
    path = _desktop_autostart_path()
    if enable:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        exec_line = " ".join(f'"{c}"' if " " in c else c for c in cmd)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(
                "[Desktop Entry]\nType=Application\nName=AI Usage Widget\n"
                "Comment=Uso das janelas Codex / Claude Code\n"
                f"Exec={exec_line}\nX-GNOME-Autostart-enabled=true\n"
                "X-GNOME-Autostart-Delay=10\nTerminal=false\n"
            )
    elif os.path.exists(path):
        os.remove(path)
    return path


# --------------------------------------------------------------------------- #
# UI (tkinter + Pillow: desenho com antialiasing por supersampling)
# --------------------------------------------------------------------------- #
C = {
    "bg": "#10151c", "bg2": "#151b24", "border": "#2a3342", "track": "#232b38",
    "text": "#eef1f6", "muted": "#8d97a8", "dim": "#5d687a",
    "ok": "#3ecf8e", "warn": "#f5b942", "danger": "#ff5a65",
}
SIZE_PRESETS = [("Pequeno", 0.85), ("Normal", 1.0), ("Médio", 1.25), ("Grande", 1.5)]
WIN_KEY = "#ff00fe"          # cor-chave de transparência (cantos) no Windows


def asset_path(name: str) -> str:
    base = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, "assets", name)


def fmt_delta_short(secs: Optional[float]) -> str:
    if secs is None:
        return "—"
    secs = int(secs)
    if secs < 60:
        return "<1m"
    d, rem = divmod(secs, 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    if d:
        return f"{d}d {h}h"
    if h:
        return f"{h}h{m:02d}"
    return f"{m}min"


def fmt_pct_short(v: float) -> str:
    """Percentual compacto: inteiro quando exato, senão 1 casa."""
    v = _cap_below_100(v, 0.1)
    return (f"{v:.0f}" if abs(v - round(v)) < 0.05 else f"{v:.1f}".replace(".", ",")) + "%"


def level_color(used: Optional[float], accent: str) -> str:
    if used is None:
        return C["dim"]
    if used >= 100:
        return C["danger"]
    if used >= 85:
        return C["warn"]
    return accent


def _rgb(hex_color: str, alpha: int = 255) -> tuple:
    h = hex_color.lstrip("#")
    return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16), alpha)


class Snapshot:
    """Valores já calculados de um provedor para desenhar. Todos os % são USADO."""

    def __init__(self, provider: str, usage: Optional[Usage], loading: bool):
        now = time.time()
        self.provider = provider
        self.meta = PROVIDERS[provider]
        self.u = usage
        self.loading = loading and usage is None
        self.has = bool(usage and usage.has_data)
        self.five = usage.five_hour if usage else None
        self.weekly = usage.weekly if usage else None
        self.used5 = usage.used(self.five, now) if usage else None
        self.usedw = usage.used(self.weekly, now) if usage else None
        self.blocked_wins = [w for w, v in ((self.five, self.used5), (self.weekly, self.usedw))
                             if v is not None and v >= 100]
        self.blocked = bool(self.blocked_wins)
        self.release_secs = release_seconds(self.blocked_wins, now) if self.blocked else None
        self.reset5 = self._reset(self.five, self.used5, now)
        self.resetw = self._reset(self.weekly, self.usedw, now)
        if self.loading:
            self.dot = C["dim"]
        elif not self.has:
            self.dot = C["danger"]
        elif usage.source == "api" and not usage.note:
            self.dot = C["ok"]
        else:
            self.dot = C["warn"]

    @staticmethod
    def _reset(w: Optional[Window], used: Optional[float], now: float) -> str:
        if w is None or used is None:
            return "—"
        left = w.seconds_to_reset(now)
        if left is None:
            return "livre" if used == 0 else "—"
        return fmt_delta_short(left)

    def status_text(self) -> str:
        u = self.u
        if self.loading:
            return "Consultando…"
        if not u:
            return "Sem dados"
        src = {"api": "API do provedor", "local": "log local do Codex",
               "cache": "último dado salvo", "none": "—"}.get(u.source, u.source)
        lines = [f"Fonte: {src}"]
        if u.has_data:
            lines.append(f"Observado em: {fmt_when(u.observed_at)}")
        if u.note:
            lines.append(f"Aviso: {u.note}")
        if u.error:
            lines.append(f"Erro: {u.error}")
        return "\n".join(lines)

    def detail_text(self) -> str:
        u = self.u
        head = self.meta["title"] + (f" · plano {u.plan}" if u and u.plan else "")
        if not self.has:
            return head + "\n" + self.status_text()
        now = time.time()
        out = [head, "Percentuais = quanto já foi USADO (100% = acesso esgotado)"]
        for label, w in (("Janela de 5 horas", self.five), ("Janela semanal", self.weekly)):
            if w is None:
                out.append(f"{label}: sem dados")
                continue
            eu = u.used(w, now)
            if eu is None:
                out.append(f"{label}: desconhecido (reiniciou após a última leitura)")
                continue
            left = w.seconds_to_reset(now)
            out.append(f"{label}: {fmt_pct(eu)} usado"
                       + (f" · reinicia em {fmt_delta(left)} ({fmt_when(w.resets_at)})" if left else ""))
        if self.blocked:
            out.append(f"ACESSO ESGOTADO — volta em {fmt_delta(self.release_secs)}")
        out.append(self.status_text())
        return "\n".join(out)


class Painter:
    """Acumula operações em unidades base e rasteriza com antialiasing.

    Formas são desenhadas em SS× e reduzidas com LANCZOS; textos e logos são
    aplicados depois, já na resolução final (nitidez máxima)."""
    SS = 4

    def __init__(self, app: "App"):
        self.app = app
        self.s = app.s
        self.shapes: list = []
        self.overlays: list = []

    # medidas
    def font(self, size: float, bold: bool = False):
        return self.app.pil_font(size, bold)

    def measure(self, text: str, size: float, bold: bool = False) -> float:
        text = self.app.safe_text(text)
        return self.font(size, bold).getlength(text) / self.s

    # operações de forma (unidades base)
    def rrect(self, x1, y1, x2, y2, r, fill=None, outline=None, width=1.0):
        self.shapes.append(("rrect", (x1, y1, x2, y2, r, fill, outline, width)))

    def line(self, x1, y1, x2, y2, color, width=1.0, round_caps=True):
        self.shapes.append(("line", (x1, y1, x2, y2, color, width, round_caps)))

    def ellipse(self, cx, cy, r, fill=None, outline=None, width=1.0):
        self.shapes.append(("ellipse", (cx, cy, r, fill, outline, width)))

    def polygon(self, pts, fill=None, outline=None, width=1.0):
        self.shapes.append(("poly", (pts, fill, outline, width)))

    def bar(self, x1, y, x2, h, frac, color):
        self.rrect(x1, y, x2, y + h, h / 2, fill=C["track"])
        frac = max(0.0, min(1.0, frac))
        if frac > 0:
            self.rrect(x1, y, x1 + max(h, (x2 - x1) * frac), y + h, h / 2, fill=color)

    # sobreposições na resolução final
    def text(self, x, y, s, size, color=None, bold=False, anchor="lm") -> float:
        self.overlays.append(("text", (x, y, s, size, color or C["text"], bold, anchor)))
        return self.measure(s, size, bold)

    def logo(self, provider, cx, cy, size):
        self.overlays.append(("logo", (provider, cx, cy, size)))

    # ícones vetoriais
    def clock(self, cx, cy, color, r=3.6):
        self.ellipse(cx, cy, r, outline=color, width=1.05)
        self.line(cx, cy, cx, cy - r * 0.55, color, 1.05)
        self.line(cx, cy, cx + r * 0.45, cy + r * 0.2, color, 1.05)

    def pin(self, cx, cy, on):
        col = C["text"] if on else C["dim"]
        # alfinete: cabeça arredondada + haste
        self.rrect(cx - 3.2, cy - 5.2, cx + 3.2, cy - 3.6, 0.8, fill=col)
        self.polygon([(cx - 2.2, cy - 3.6), (cx + 2.2, cy - 3.6), (cx + 3.4, cy + 0.6),
                      (cx - 3.4, cy + 0.6)], fill=col if on else None, outline=col, width=1.0)
        self.line(cx, cy + 0.6, cx, cy + 5.2, col, 1.2)

    def close(self, cx, cy, d=3.2):
        self.line(cx - d, cy - d, cx + d, cy + d, C["muted"], 1.25)
        self.line(cx - d, cy + d, cx + d, cy - d, C["muted"], 1.25)

    def dot(self, cx, cy, color, r=2.6):
        self.ellipse(cx, cy, r + 1.6, fill=_rgb(color, 48))
        self.ellipse(cx, cy, r, fill=color)

    def pill(self, x, cy, text, size, fg, bg, bold=True, pad=4.0, h=13.0) -> float:
        w = self.measure(text, size, bold) + 2 * pad
        self.rrect(x, cy - h / 2, x + w, cy + h / 2, h / 2, fill=bg)
        self.text(x + pad, cy + 0.3, text, size, fg, bold)
        return w

    # rasterização
    def render(self, w: float, h: float, radius: float):
        from PIL import Image, ImageDraw
        s, SS = self.s, self.SS
        W, H = max(1, round(w * s)), max(1, round(h * s))
        k = s * SS

        def col(c):
            return _rgb(c) if isinstance(c, str) else c

        big = Image.new("RGBA", (W * SS, H * SS), (0, 0, 0, 0))
        d = ImageDraw.Draw(big)
        for kind, a in self.shapes:
            if kind == "rrect":
                x1, y1, x2, y2, r, fill, outline, width = a
                box = [x1 * k, y1 * k, x2 * k - 1, y2 * k - 1]
                if box[2] <= box[0] or box[3] <= box[1]:
                    continue
                d.rounded_rectangle(box, radius=max(0, r * k),
                                    fill=col(fill) if fill else None,
                                    outline=col(outline) if outline else None,
                                    width=max(1, round(width * k)) if outline else 0)
            elif kind == "line":
                x1, y1, x2, y2, color, width, caps = a
                wpx = max(1, round(width * k))
                c = col(color)
                d.line([x1 * k, y1 * k, x2 * k, y2 * k], fill=c, width=wpx)
                if caps:
                    rr = wpx / 2
                    for px, py in ((x1 * k, y1 * k), (x2 * k, y2 * k)):
                        d.ellipse([px - rr, py - rr, px + rr, py + rr], fill=c)
            elif kind == "ellipse":
                cx, cy, r, fill, outline, width = a
                d.ellipse([(cx - r) * k, (cy - r) * k, (cx + r) * k, (cy + r) * k],
                          fill=col(fill) if fill else None,
                          outline=col(outline) if outline else None,
                          width=max(1, round(width * k)) if outline else 0)
            elif kind == "poly":
                pts, fill, outline, width = a
                d.polygon([(x * k, y * k) for x, y in pts], fill=col(fill) if fill else None,
                          outline=col(outline) if outline else None,
                          width=max(1, round(width * k)) if outline else 0)
        img = big.resize((W, H), Image.LANCZOS)

        d = ImageDraw.Draw(img)
        for kind, a in self.overlays:
            if kind == "text":
                x, y, text, size, color, bold, anchor = a
                font = self.font(size, bold)
                text = self.app.safe_text(text)
                try:
                    d.text((x * s, y * s), text, font=font, fill=col(color), anchor=anchor)
                except ValueError:          # fonte bitmap não aceita anchor
                    d.text((x * s, y * s - size * s / 2), text, font=font, fill=col(color))
            elif kind == "logo":
                prov, cx, cy, size = a
                lg = self.app.logo(prov, max(1, round(size * s)))
                if lg is not None:
                    img.alpha_composite(lg, (round(cx * s - lg.width / 2), round(cy * s - lg.height / 2)))

        # forma da janela: cantos arredondados com borda "dura" (sem halo)
        mask = Image.new("L", (W * SS, H * SS), 0)
        ImageDraw.Draw(mask).rounded_rectangle([0, 0, W * SS - 1, H * SS - 1], radius=radius * k, fill=255)
        mask = mask.resize((W, H), Image.LANCZOS).point(lambda v: 255 if v >= 128 else 0)
        outside = _rgb(WIN_KEY) if IS_WIN else _rgb(C["bg"])
        base = Image.new("RGBA", (W, H), _rgb(C["bg"]))   # bordas AA sobre a cor do cartão
        base.paste(img, (0, 0), img)
        flat = Image.new("RGBA", (W, H), outside)
        flat.paste(base, (0, 0), mask)
        return flat.convert("RGB"), mask


class X11Shape:
    """Recorta a janela (cantos arredondados) com a extensão SHAPE do X11."""

    def __init__(self):
        self.ok = False
        if IS_WIN or sys.platform == "darwin":
            return
        try:
            import ctypes
            import ctypes.util
            self.ct = ctypes
            self.x11 = ctypes.cdll.LoadLibrary(ctypes.util.find_library("X11") or "libX11.so.6")
            self.xext = ctypes.cdll.LoadLibrary(ctypes.util.find_library("Xext") or "libXext.so.6")
            self.x11.XOpenDisplay.restype = ctypes.c_void_p
            self.x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
            self.x11.XFlush.argtypes = [ctypes.c_void_p]
            self.x11.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
            self.x11.XInternAtom.restype = ctypes.c_ulong
            self.x11.XChangeProperty.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong,
                                                ctypes.c_ulong, ctypes.c_int, ctypes.c_int,
                                                ctypes.c_void_p, ctypes.c_int]
            self.x11.XQueryTree.argtypes = [ctypes.c_void_p, ctypes.c_ulong,
                                            ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_ulong),
                                            ctypes.POINTER(ctypes.POINTER(ctypes.c_ulong)),
                                            ctypes.POINTER(ctypes.c_uint)]
            self.x11.XFree.argtypes = [ctypes.c_void_p]

            class XRect(ctypes.Structure):
                _fields_ = [("x", ctypes.c_short), ("y", ctypes.c_short),
                            ("width", ctypes.c_ushort), ("height", ctypes.c_ushort)]
            self.XRect = XRect
            self.xext.XShapeCombineRectangles.argtypes = [
                ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int]
            disp = os.environ.get("DISPLAY")
            self.dpy = self.x11.XOpenDisplay(disp.encode() if disp else None)
            self.ok = bool(self.dpy)
        except Exception:
            self.ok = False

    def wrapper(self, win):
        root, parent = self.ct.c_ulong(), self.ct.c_ulong()
        children = self.ct.POINTER(self.ct.c_ulong)()
        count = self.ct.c_uint()
        ok = self.x11.XQueryTree(self.dpy, win.winfo_id(), self.ct.byref(root),
                                 self.ct.byref(parent), self.ct.byref(children), self.ct.byref(count))
        if children:
            self.x11.XFree(children)
        return parent.value if ok else None

    def undecorate(self, wid):
        """Solicita ao gerenciador X11 uma janela sem decoração, mas gerenciada."""
        atom = self.x11.XInternAtom(self.dpy, b"_MOTIF_WM_HINTS", False)
        hints = (self.ct.c_ulong * 5)(2, 0, 0, 0, 0)  # MWM_HINTS_DECORATIONS
        self.x11.XChangeProperty(self.dpy, wid, atom, atom, 32, 0,
                                 self.ct.cast(hints, self.ct.c_void_p), 5)
        self.x11.XFlush(self.dpy)

    def apply(self, win, mask, wid=None) -> bool:
        if not self.ok:
            return False
        try:
            win.update_idletasks()
            wid = wid or int(win.wm_frame(), 16)
            W, H = mask.size
            px = mask.load()
            rects = []
            for y in range(H):
                x = 0
                while x < W:
                    while x < W and px[x, y] == 0:
                        x += 1
                    if x >= W:
                        break
                    x0 = x
                    while x < W and px[x, y]:
                        x += 1
                    rects.append((x0, y, x - x0, 1))
            # junta linhas idênticas consecutivas (o miolo vira um retângulo só)
            merged = []
            for r in rects:
                if merged and merged[-1][0] == r[0] and merged[-1][2] == r[2] \
                        and merged[-1][1] + merged[-1][3] == r[1]:
                    m = merged[-1]
                    merged[-1] = (m[0], m[1], m[2], m[3] + 1)
                else:
                    merged.append(r)
            arr = (self.XRect * len(merged))(*[self.XRect(*r) for r in merged])
            # ShapeBounding=0, ShapeSet=0, Unsorted=0
            self.xext.XShapeCombineRectangles(self.dpy, wid, 0, 0, 0, self.ct.byref(arr),
                                              len(merged), 0, 0)
            self.x11.XFlush(self.dpy)
            return True
        except Exception:
            return False


class Surface:
    """Janela flutuante sem bordas exibindo uma imagem renderizada."""
    RADIUS = 9.0

    def __init__(self, app: "App", key: str, pos_cfg: dict):
        import tkinter as tk
        self.tk, self.app, self.key, self.pos = tk, app, key, pos_cfg
        self.s = app.s
        self.W = self.H = 0
        self.regions: list = []
        self.win = tk.Toplevel(app.root)
        self._x11_window = None
        if app.shaper.ok:
            # O wrapper é criado pelo Tk ao mapear; é nele que o WM lê hints
            # e a extensão SHAPE define o contorno da janela.
            self.win.update_idletasks()
            self._x11_window = app.shaper.wrapper(self.win)
            if self._x11_window:
                app.shaper.undecorate(self._x11_window)
        else:
            self.win.overrideredirect(True)
        self.win.title("AI Usage Widget")
        try:
            self.win.attributes("-alpha", float(app.cfg.get("opacity", 0.97)))
        except tk.TclError:
            pass
        bg = C["bg"]
        if IS_WIN:
            self.win.configure(bg=WIN_KEY)
            self.win.attributes("-transparentcolor", WIN_KEY)
            bg = WIN_KEY
        self.canvas = tk.Canvas(self.win, width=1, height=1, bg=bg, highlightthickness=0, bd=0)
        self.canvas.pack()
        self._img_id = self.canvas.create_image(0, 0, anchor="nw")
        self._photo = None
        self.apply_topmost()
        for ev, fn in (("<ButtonPress-1>", self._on_press), ("<B1-Motion>", self._on_drag),
                       ("<ButtonRelease-1>", self._on_release), ("<Button-3>", self._on_menu),
                       ("<Motion>", self._on_motion)):
            self.canvas.bind(ev, fn)
        self.canvas.bind("<Leave>", lambda e: self._hide_tip())
        self._drag = None
        self._tip = None
        self._tip_key = None
        self._placed = False
        self._xy = (0, 0)

    # --- composição ---
    def present(self, p: Painter, w: float, h: float):
        import io
        img, mask = p.render(w, h, self.RADIUS)
        W, H = img.size
        oldW, sized = self.W, (W, H) != (self.W, self.H)
        if sized:
            self.W, self.H = W, H
            self.canvas.config(width=W, height=H)
        # PNG -> PhotoImage nativo do Tk 8.6 (dispensa PIL.ImageTk)
        buf = io.BytesIO()
        img.save(buf, format="PNG", compress_level=1)
        self._photo = self.tk.PhotoImage(master=self.win, data=base64.b64encode(buf.getvalue()),
                                         format="png")
        self.canvas.itemconfigure(self._img_id, image=self._photo)
        if not self._placed:
            self._place()
            self._placed = True
            sized = True
        elif W != oldW:
            # mantém a borda direita fixa quando o widget está na metade direita
            # (posição rastreada: winfo_x é 0 antes de a janela ser mapeada)
            x, y = self._xy
            if x + oldW / 2 > self.win.winfo_screenwidth() / 2:
                x = max(0, x + oldW - W)
            self._xy = (x, y)
            self.win.geometry(f"{W}x{H}+{x}+{y}")
        elif sized:
            self.win.geometry(f"{W}x{H}")
        if sized:
            self.app.shaper.apply(self.win, mask, self._x11_window)

    def default_xy(self, sw, sh):
        return sw - self.W - round(24 * self.s), sh - self.H - round(60 * self.s)

    def _place(self):
        sw, sh = self.win.winfo_screenwidth(), self.win.winfo_screenheight()
        x, y = self.pos.get("x"), self.pos.get("y")
        if x is None or y is None or x > sw - 40 or y > sh - 20:
            x, y = self.default_xy(sw, sh)
        x = max(0, min(int(x), sw - 40))
        y = max(0, min(int(y), sh - 20))
        self._xy = (x, y)
        self.win.geometry(f"{self.W}x{self.H}+{x}+{y}")

    def reset_position(self):
        self.pos["x"] = self.pos["y"] = None
        self._place()

    def apply_topmost(self):
        try:
            self.win.attributes("-topmost", bool(self.pos.get("pinned", True)))
        except self.tk.TclError:
            pass

    def destroy(self):
        self._hide_tip()
        self.win.destroy()

    # --- regiões clicáveis / tooltips ---
    def region(self, x1, y1, x2, y2, name, tip=None):
        self.regions.append((x1, y1, x2, y2, name, tip))

    def _hit(self, ex, ey):
        x, y = ex / self.s, ey / self.s
        for x1, y1, x2, y2, name, tip in reversed(self.regions):
            if x1 <= x <= x2 and y1 <= y <= y2:
                return name, tip
        return None, None

    def _on_press(self, e):
        self._hide_tip()
        name, _ = self._hit(e.x, e.y)
        if name == "close":
            self.on_close()
            return
        if name == "pin":
            self.pos["pinned"] = not self.pos.get("pinned", True)
            self.apply_topmost()
            save_config(self.app.cfg)
            self.draw()
            return
        self._drag = (e.x_root - self.win.winfo_x(), e.y_root - self.win.winfo_y())

    def _on_drag(self, e):
        if self._drag:
            dx, dy = self._drag
            self.win.geometry(f"+{e.x_root - dx}+{e.y_root - dy}")

    def _on_release(self, e):
        if self._drag:
            self._drag = None
            self.pos["x"], self.pos["y"] = self.win.winfo_x(), self.win.winfo_y()
            self._xy = (self.pos["x"], self.pos["y"])
            save_config(self.app.cfg)

    def _on_menu(self, e):
        self._hide_tip()
        self.app.popup_menu(e.x_root, e.y_root)

    def _on_motion(self, e):
        name, tip = self._hit(e.x, e.y)
        text = tip() if callable(tip) else tip
        if not text:
            self._hide_tip()
            return
        if self._tip_key == (name, text):
            return
        self._hide_tip()
        tk = self.tk
        t = tk.Toplevel(self.win)
        t.overrideredirect(True)
        try:
            t.attributes("-topmost", True)
        except tk.TclError:
            pass
        tk.Label(t, text=text, justify="left", bg="#0b0f14", fg=C["text"],
                 font=self.app.font(10.5), padx=8, pady=6, bd=1, relief="solid").pack()
        t.update_idletasks()
        sw, sh = t.winfo_screenwidth(), t.winfo_screenheight()
        x = min(e.x_root + 12, sw - t.winfo_reqwidth() - 4)
        y = e.y_root + 14
        if y + t.winfo_reqheight() > sh:
            y = e.y_root - t.winfo_reqheight() - 8
        t.geometry(f"+{x}+{y}")
        self._tip, self._tip_key = t, (name, text)

    def _hide_tip(self):
        if self._tip is not None:
            try:
                self._tip.destroy()
            except Exception:
                pass
        self._tip = self._tip_key = None

    # --- a implementar ---
    def draw(self):
        raise NotImplementedError

    def on_close(self):
        raise NotImplementedError

    def controls(self, p: Painter, x_right: float, cy: float):
        """Desenha alfinete + fechar terminando em x_right; devolve x inicial."""
        pinned = self.pos.get("pinned", True)
        p.close(x_right - 8, cy)
        self.region(x_right - 16, cy - 9, x_right, cy + 9, "close",
                    "Ocultar (reabra pelo botão direito)" if self.key != "line" else "Fechar o widget")
        p.pin(x_right - 25, cy, pinned)
        self.region(x_right - 33, cy - 9, x_right - 17, cy + 9, "pin",
                    "Fixado sobre as janelas" if pinned else "Não fixado")
        return x_right - 33


class CardView(Surface):
    """Cartão compacto (um por provedor). Todos os números = % USADO."""
    BW, BH = 228, 84

    def __init__(self, app: "App", provider: str):
        self.provider = provider
        super().__init__(app, provider, app.cfg["providers"][provider])
        self.draw()

    def default_xy(self, sw, sh):
        idx = list(PROVIDERS).index(self.provider)
        gap = round(8 * self.s)
        return (sw - self.W - round(20 * self.s),
                sh - (self.H + gap) * (len(PROVIDERS) - idx) - round(52 * self.s))

    def on_close(self):
        self.app.set_visible(self.provider, False)

    def draw(self):
        snap = self.app.snapshot(self.provider)
        self.regions = []
        p = Painter(self.app)
        W, H = self.BW, self.BH
        acc = snap.meta["accent"]

        # fundo + cabeçalho
        p.rrect(0, 0, W, H, self.RADIUS, fill=C["bg"])
        p.rrect(0, 0, W, 27, self.RADIUS, fill=C["bg2"])
        p.rrect(0, 18, W, 27, 0, fill=C["bg2"])
        p.line(0, 27, W, 27, C["border"], 1, round_caps=False)
        p.rrect(0.5, 0.5, W - 0.5, H - 0.5, self.RADIUS - 0.5, outline=C["border"], width=1)

        p.logo(self.provider, 15, 13.5, 15)
        x = 27 + p.text(27, 13.5, snap.meta["title"], 11.5, bold=True) + 6
        ctrl_x = self.controls(p, W - 4, 13.5)
        if snap.blocked:
            # escolhe o rótulo mais longo que cabe entre o título e os controles
            when = fmt_delta_short(snap.release_secs)
            room = ctrl_x - 6 - x
            label = "ESGOTADO"
            for cand in ("ESGOTADO · volta " + when, "volta " + when, "ESGOTADO"):
                if p.measure(cand, 8, True) + 10 <= room:
                    label = cand
                    break
            pw = p.measure(label, 8, True) + 10
            p.pill(max(x, ctrl_x - 6 - pw), 13.5, label, 8, "#ffffff", C["danger"], pad=5, h=15)
            self.region(ctrl_x - 6 - pw, 4, ctrl_x - 6, 23, "status", snap.detail_text)
        else:
            if snap.u and snap.u.plan:
                p.pill(x, 13.5, snap.u.plan.upper(), 7, C["muted"], C["track"], pad=4, h=12)
            p.dot(ctrl_x - 6, 13.5, snap.dot)
            self.region(ctrl_x - 12, 4, ctrl_x, 23, "status", snap.status_text)

        self.region(0, 28, W, H, "detail", snap.detail_text)
        if not snap.has:
            msg = "Consultando…" if snap.loading else ((snap.u.error if snap.u else None) or "Sem dados")
            col = C["muted"] if snap.loading else C["danger"]
            for i, ln in enumerate(self._wrap(p, msg, 9.5, W - 24)[:3]):
                p.text(12, 44 + i * 13, ln, 9.5, col)
            self.present(p, W, H)
            return

        # cabeçalho das colunas: deixa explícito que é % USADO
        cx_bar1, cx_bar2 = 60, 122
        col_pct, col_reset = 156, W - 12
        p.text(col_pct, 35.5, "USADO", 6.8, C["dim"], bold=True, anchor="rm")
        p.text(col_reset, 35.5, "REINICIA", 6.8, C["dim"], bold=True, anchor="rm")

        rows = (("5 horas", snap.used5, snap.reset5, snap.five), ("Semana", snap.usedw, snap.resetw, snap.weekly))
        for i, (label, used, reset, win) in enumerate(rows):
            y = 52 + i * 19
            blocked_row = used is not None and used >= 100
            c = level_color(used, acc)
            p.text(12, y, label, 9.5, C["muted"])
            p.bar(cx_bar1, y - 2.5, cx_bar2, 5, (used or 0) / 100, c)
            p.text(col_pct, y, "—" if used is None else fmt_pct_short(used), 10.5,
                   C["danger"] if blocked_row else (C["text"] if used is not None else C["dim"]),
                   bold=True, anchor="rm")
            rcol = C["danger"] if blocked_row else C["muted"]
            rw = p.measure(reset, 9, blocked_row)
            p.clock(col_reset - rw - 6.5, y, rcol, r=3.3)
            p.text(col_reset, y, reset, 9, rcol, bold=blocked_row, anchor="rm")

        if snap.u.source != "api" or snap.u.note:
            tag = "estimado" if snap.u.source == "local" else "dado antigo"
            p.text(W - 10, H - 4.5, tag, 6.5, C["warn"], anchor="rs")
        self.present(p, W, H)

    @staticmethod
    def _wrap(p: Painter, text: str, size: float, width: float) -> list:
        out, cur = [], ""
        for word in text.split():
            t = (cur + " " + word).strip()
            if p.measure(t, size) <= width or not cur:
                cur = t
            else:
                out.append(cur)
                cur = word
        if cur:
            out.append(cur)
        return out


class LineView(Surface):
    """Uma única linha com todos os provedores visíveis (todos os % = USADO)."""
    BH = 28
    RADIUS = 8.0

    def __init__(self, app: "App"):
        app.cfg.setdefault("line", {"x": None, "y": None, "pinned": True})
        super().__init__(app, "line", app.cfg["line"])
        self.draw()

    def on_close(self):
        self.app.quit()

    def draw(self):
        self.regions = []
        p = Painter(self.app)
        H = self.BH
        cy = H / 2
        bg_at = len(p.shapes)            # fundo é inserido no fim (largura variável)
        x = 10
        x += p.text(x, cy, "USADO", 7, C["dim"], bold=True) + 8
        self.region(0, 0, x, H, "legend", "Percentuais = quanto já foi USADO\n100% = acesso esgotado")
        providers = [pr for pr in PROVIDERS if self.app.cfg["providers"][pr].get("visible", True)]
        for pr in providers:
            snap = self.app.snapshot(pr)
            acc = snap.meta["accent"]
            p.line(x, 7, x, H - 7, C["border"], 1, round_caps=False)
            x += 9
            x_start = x
            p.logo(pr, x + 7, cy, 14)
            x += 18
            x += p.text(x, cy, snap.meta["title"], 10, bold=True) + 5
            p.dot(x + 2.6, cy, snap.dot, r=2.2)
            x += 11
            if not snap.has:
                msg = "consultando…" if snap.loading else "sem dados"
                x += p.text(x, cy, msg, 9.5, C["muted"] if snap.loading else C["danger"])
            else:
                rows = (("5h", snap.used5, snap.reset5), ("7d", snap.usedw, None))
                for i, (label, used, reset) in enumerate(rows):
                    blocked_row = used is not None and used >= 100
                    c = level_color(used, acc)
                    x += p.text(x, cy, label, 8.5, C["muted"]) + 4
                    p.bar(x, cy - 2, x + 26, 4, (used or 0) / 100, c)
                    x += 30
                    x += p.text(x, cy, "—" if used is None else fmt_pct_short(used), 10,
                                C["danger"] if blocked_row else C["text"], bold=True) + 5
                    if reset is not None and not snap.blocked:
                        # tempo até reiniciar a janela de 5h, logo após o seu %
                        p.clock(x + 3.3, cy, C["muted"], r=3.3)
                        x += 9
                        x += p.text(x, cy, reset, 9, C["muted"]) + 5
                    if i == 0:
                        p.ellipse(x + 2, cy, 1.1, fill=C["dim"])
                        x += 9
                if snap.blocked:
                    x += 3
                    x += p.pill(x, cy, "volta " + fmt_delta_short(snap.release_secs), 8,
                                "#ffffff", C["danger"], pad=5, h=15)
            x += 9
            self.region(x_start, 0, x, H, f"p:{pr}", snap.detail_text)
        p.line(x, 7, x, H - 7, C["border"], 1, round_caps=False)
        x += 2
        W = x + 35
        self.controls(p, W - 3, cy)
        bg = [("rrect", (0, 0, W, H, self.RADIUS, C["bg"], None, 1.0)),
              ("rrect", (0.5, 0.5, W - 0.5, H - 0.5, self.RADIUS - 0.5, None, C["border"], 1.0))]
        p.shapes[bg_at:bg_at] = bg
        self.present(p, W, H)


def find_font_files() -> dict:
    """TTF regular/negrito para o Pillow (Inter > Segoe UI > Noto > DejaVu)."""
    if IS_WIN:
        fd = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts")
        for reg, bold in (("segoeui.ttf", "seguisb.ttf"), ("segoeui.ttf", "segoeuib.ttf"),
                          ("arial.ttf", "arialbd.ttf")):
            r, b = os.path.join(fd, reg), os.path.join(fd, bold)
            if os.path.exists(r):
                return {"regular": r, "bold": b if os.path.exists(b) else r}
        return {}
    import subprocess
    out = {}
    for key, pattern in (("regular", ":style=Regular"), ("bold", ":style=SemiBold")):
        for fam in ("Inter", "Noto Sans", "Cantarell", "DejaVu Sans"):
            try:
                r = subprocess.run(["fc-match", "-f", "%{family}|%{file}", fam + pattern],
                                   capture_output=True, text=True, timeout=5)
                got_fam, _, path = r.stdout.partition("|")
                if path and fam.lower() in got_fam.lower() and os.path.exists(path):
                    if key == "bold" and "bold" not in path.lower() and "semibold" not in path.lower():
                        r2 = subprocess.run(["fc-match", "-f", "%{file}", fam + ":style=Bold"],
                                            capture_output=True, text=True, timeout=5)
                        path = r2.stdout if os.path.exists(r2.stdout) else path
                    out[key] = path
                    break
            except Exception:
                continue
    return out


class App:
    def __init__(self, demo: bool = False):
        import tkinter as tk
        import tkinter.font as tkfont
        if IS_WIN:
            try:
                import ctypes
                ctypes.windll.shcore.SetProcessDpiAwareness(1)
            except Exception:
                try:
                    import ctypes
                    ctypes.windll.user32.SetProcessDPIAware()
                except Exception:
                    pass
        self.tk, self.tkfont = tk, tkfont
        self.cfg = load_config()
        self.demo = demo
        self.root = tk.Tk()
        self.root.withdraw()
        self.root.title("AI Usage Widget")
        self._compute_scale()
        self.family = self._pick_family()
        self._fonts: dict = {}
        self._pil_fonts: dict = {}
        self._font_files = find_font_files()
        self._logos: dict = {}
        self._logo_src: dict = {}
        self._reset_refreshed: set = set()
        self._menu = None
        self.shaper = X11Shape()
        self.usages: dict[str, Usage] = {}
        self.loading: set = set(PROVIDERS)
        self.views: list[Surface] = []
        self.queue: "queue.Queue[Usage]" = queue.Queue()
        self.refresh_event = threading.Event()
        self.stop_event = threading.Event()
        self.collector = Collector()

        if not any(self.cfg["providers"][p].get("visible", True) for p in PROVIDERS):
            for p in PROVIDERS:
                self.cfg["providers"][p]["visible"] = True
        self.build_views()

        if demo:
            self._load_demo()
        else:
            threading.Thread(target=self._poll_loop, daemon=True).start()
        self.root.after(300, self._drain)
        self.root.after(30_000, self._tick)
        if not IS_WIN:
            self.root.after(2000, self._keep_on_top)

    def _compute_scale(self):
        # No Windows (processo DPI-aware) a escala do sistema é confiável.
        # No X11 o DPI reportado costuma vir errado em multi-monitor
        # (ex.: 143 DPI em dois 1080p), então só a escala do usuário vale.
        sys_scale = 1.0
        if IS_WIN:
            sys_scale = max(1.0, self.root.winfo_fpixels("1i") / 96.0)
        self.s = max(0.5, float(self.cfg.get("scale", 1.0)) * sys_scale)
        if hasattr(self, "_pil_fonts"):
            self._pil_fonts.clear()
            self._logos.clear()

    # fontes
    def _pick_family(self) -> str:
        fams = set(self.tkfont.families(self.root))
        for f in ("Inter", "Segoe UI Variable Text", "Segoe UI", "SF Pro Text", "Cantarell",
                  "Ubuntu", "Noto Sans", "DejaVu Sans", "Liberation Sans", "Helvetica"):
            if f in fams:
                return f
        return "TkDefaultFont"

    def font(self, px: float, bold: bool = False):
        key = (px, bold, self.s)
        if key not in self._fonts:
            self._fonts[key] = self.tkfont.Font(
                root=self.root, family=self.family, size=-max(6, round(px * self.s)),
                weight="bold" if bold else "normal")
        return self._fonts[key]

    def pil_font(self, px: float, bold: bool = False):
        from PIL import ImageFont
        size = max(6, round(px * self.s))
        key = (size, bold)
        if key not in self._pil_fonts:
            path = self._font_files.get("bold" if bold else "regular")
            try:
                f = ImageFont.truetype(path, size) if path else ImageFont.load_default(size)
            except Exception:
                try:
                    f = ImageFont.load_default(size)      # Pillow >= 10.1
                except TypeError:
                    f = ImageFont.load_default()
            self._pil_fonts[key] = f
        return self._pil_fonts[key]

    def safe_text(self, text: str) -> str:
        """Fonte bitmap de reserva (sem TrueType) só cobre Latin-1."""
        if self._font_files.get("regular") or self._font_files.get("bold"):
            return text
        for a, b in (("…", "..."), ("—", "-"), ("·", "-"), ("│", "|")):
            text = text.replace(a, b)
        return text.encode("latin-1", "replace").decode("latin-1")

    def logo(self, provider: str, px: int):
        from PIL import Image
        key = (provider, px)
        if key not in self._logos:
            if provider not in self._logo_src:
                try:
                    self._logo_src[provider] = Image.open(
                        asset_path(PROVIDERS[provider]["logo"])).convert("RGBA")
                except Exception:
                    self._logo_src[provider] = None
            src = self._logo_src[provider]
            self._logos[key] = src.resize((px, px), Image.LANCZOS) if src else None
        return self._logos[key]

    # views
    def build_views(self):
        for v in self.views:
            v.destroy()
        self.views = []
        if self.cfg.get("layout", "cards") == "line":
            self.views.append(LineView(self))
        else:
            for p in PROVIDERS:
                if self.cfg["providers"][p].get("visible", True):
                    self.views.append(CardView(self, p))

    def redraw(self):
        for v in self.views:
            v.draw()

    def snapshot(self, provider: str) -> Snapshot:
        return Snapshot(provider, self.usages.get(provider), provider in self.loading)

    # dados
    def _poll_loop(self):
        while not self.stop_event.is_set():
            force = self.refresh_event.is_set()
            self.refresh_event.clear()
            for p in PROVIDERS:
                if not self.cfg["providers"][p].get("visible", True):
                    continue
                try:
                    u = self.collector.collect(p, force=force)
                except Exception as e:  # nunca derrubar a thread
                    u = Usage(provider=p, source="none", error=f"erro interno: {e}")
                self.queue.put(u)
            self.refresh_event.wait(max(30, int(self.cfg.get("refresh_seconds", 120))))

    def _drain(self):
        changed = False
        try:
            while True:
                u = self.queue.get_nowait()
                self.usages[u.provider] = u
                self.loading.discard(u.provider)
                changed = True
        except queue.Empty:
            pass
        if changed:
            self.redraw()
        self.root.after(500, self._drain)

    def _tick(self):
        # janela reiniciou depois da última leitura: buscar dado novo uma vez
        now = time.time()
        for u in self.usages.values():
            for w in (u.five_hour, u.weekly):
                if w and w.resets_at and w.resets_at <= now \
                        and (u.provider, w.resets_at) not in self._reset_refreshed:
                    self._reset_refreshed.add((u.provider, w.resets_at))
                    self.refresh_event.set()
        self.redraw()           # atualiza contagens regressivas
        self.root.after(30_000, self._tick)

    def _keep_on_top(self):
        # Em plataformas sem gerenciador X11, reforça o estado das janelas fixadas.
        for v in self.views:
            if not self.shaper.ok and v.pos.get("pinned", True):
                try:
                    v.win.lift()
                except Exception:
                    pass
        self.root.after(2000, self._keep_on_top)

    def _load_demo(self):
        now = time.time()
        self.usages = {
            "codex": Usage("codex", Window(49.6, now + 3 * 3600 + 42 * 60, FIVE_HOURS),
                           Window(50.4, now + 4 * 86400, ONE_WEEK), "plus", "api"),
            "claude": Usage("claude", Window(78.6, now + 3 * 3600 + 42 * 60, FIVE_HOURS),
                            Window(21.4, now + 2 * 86400, ONE_WEEK), "max", "api"),
        }
        self.loading.clear()
        self.redraw()

    # ações
    def refresh_now(self):
        self.refresh_event.set()

    def set_visible(self, provider: str, visible: bool):
        self.cfg["providers"][provider]["visible"] = visible
        if not any(self.cfg["providers"][p].get("visible", True) for p in PROVIDERS):
            save_config(self.cfg)
            self.quit()
            return
        save_config(self.cfg)
        self.build_views()
        if visible:
            if provider not in self.usages:
                self.loading.add(provider)
            self.refresh_now()

    def set_layout(self, layout: str):
        self.cfg["layout"] = layout
        save_config(self.cfg)
        self.build_views()

    def set_scale(self, scale: float):
        self.cfg["scale"] = scale
        save_config(self.cfg)
        self._compute_scale()
        self.build_views()

    def popup_menu(self, x, y):
        tk = self.tk
        old = getattr(self, "_menu", None)
        if old is not None:
            try:
                old.destroy()           # destrói também os submenus
            except tk.TclError:
                pass
        m = self._menu = tk.Menu(self.root, tearoff=0)
        m.add_command(label="Atualizar agora", command=self.refresh_now)
        m.add_separator()
        lay = tk.StringVar(value=self.cfg.get("layout", "cards"))
        m.add_radiobutton(label="Cartões compactos", value="cards", variable=lay,
                          command=lambda: self.set_layout("cards"))
        m.add_radiobutton(label="Linha única", value="line", variable=lay,
                          command=lambda: self.set_layout("line"))
        size = tk.Menu(m, tearoff=0)
        sc = tk.DoubleVar(value=float(self.cfg.get("scale", 1.0)))
        for label, val in SIZE_PRESETS:
            size.add_radiobutton(label=label, value=val, variable=sc,
                                 command=lambda v=val: self.set_scale(v))
        m.add_cascade(label="Tamanho", menu=size)
        m.add_separator()
        vis = []
        for p, meta in PROVIDERS.items():
            var = tk.BooleanVar(value=self.cfg["providers"][p].get("visible", True))
            vis.append(var)
            m.add_checkbutton(label=f"Mostrar {meta['title']}", variable=var,
                              command=lambda p=p, v=var: self.set_visible(p, v.get()))
        m.add_separator()
        auto = tk.BooleanVar(value=autostart_enabled())
        m.add_checkbutton(label="Iniciar com o sistema", variable=auto,
                          command=lambda: self._toggle_autostart(auto.get()))
        m.add_command(label="Reposicionar no canto", command=self.reset_positions)
        m.add_separator()
        m.add_command(label="Sair", command=self.quit)
        m._keep = (lay, sc, vis, auto, size)
        try:
            m.tk_popup(x, y)
        finally:
            m.grab_release()

    def _toggle_autostart(self, on: bool):
        try:
            set_autostart(on)
        except Exception as e:
            print(f"autostart: {e}", file=sys.stderr)

    def reset_positions(self):
        for v in self.views:
            v.reset_position()
        save_config(self.cfg)

    def quit(self):
        self.stop_event.set()
        self.refresh_event.set()
        save_config(self.cfg)
        self.root.destroy()

    def run(self):
        self.root.mainloop()


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def acquire_single_instance():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if IS_WIN and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
        s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    try:
        s.bind(("127.0.0.1", SINGLE_INSTANCE_PORT))
        s.listen(1)
        return s
    except OSError:
        return None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Widget de uso Codex / Claude Code")
    ap.add_argument("--json", action="store_true", help="imprime o uso atual em JSON e sai")
    ap.add_argument("--demo", action="store_true", help="abre com dados fictícios (teste visual)")
    ap.add_argument("--install-autostart", action="store_true")
    ap.add_argument("--remove-autostart", action="store_true")
    ap.add_argument("--reset-positions", action="store_true")
    ap.add_argument("--scale", type=float, help="escala da interface (ex.: 0.85, 1.25)")
    ap.add_argument("--layout", choices=["cards", "line"], help="cards (cartões) ou line (linha única)")
    ap.add_argument("--version", action="version", version=VERSION)
    a = ap.parse_args(argv)

    if a.json:
        col = Collector()
        out = {p: col.collect(p, force=True).to_dict() for p in PROVIDERS}
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0
    if a.install_autostart or a.remove_autostart:
        print(set_autostart(bool(a.install_autostart)))
        return 0

    cfg = load_config()
    changed = False
    if a.reset_positions:
        for p in cfg["providers"].values():
            p["x"] = p["y"] = None
        changed = True
    if a.scale:
        cfg["scale"] = a.scale
        changed = True
    if a.layout:
        cfg["layout"] = a.layout
        changed = True
    if changed:
        save_config(cfg)

    lock = None
    if not a.demo:
        lock = acquire_single_instance()
        if lock is None:
            print("AI Usage Widget já está em execução.", file=sys.stderr)
            return 1
    try:
        import tkinter  # noqa: F401
    except ImportError:
        print("tkinter ausente. Debian/Ubuntu: sudo apt install python3-tk", file=sys.stderr)
        return 2
    try:
        from PIL import Image, ImageDraw, ImageFont  # noqa: F401
    except ImportError:
        msg = ("Pillow ausente (necessário para o desenho do widget).\n"
               "Debian/Ubuntu: sudo apt install python3-pil python3-pil.imagetk\n"
               "Windows: py -m pip install --user pillow")
        print(msg, file=sys.stderr)
        try:
            import tkinter as tk
            from tkinter import messagebox
            r = tk.Tk()
            r.withdraw()
            messagebox.showerror("AI Usage Widget", msg)
            r.destroy()
        except Exception:
            pass
        return 2
    App(demo=a.demo).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
