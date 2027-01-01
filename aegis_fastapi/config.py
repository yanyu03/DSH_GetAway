"""Portable, host-agnostic configuration for Aegis FastAPI Gateway (v1.2 Unified Config).

Single source of truth precedence:
    Explicit Environment Variable > aegis.config.json > AEGIS_PROFILE preset defaults.
No hardcoded host paths, no dead variables scattered across modules.
"""
from __future__ import annotations

import json
import os
import re
import socket
import stat
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


PROFILE_PRESETS: dict[str, dict[str, Any]] = {
    "local": {
        "open_cmd_mode": False,
        "byok_only": False,
        "sse_pace_ms": 14.0,
        "initial_concurrency": 2,
        "max_concurrency": 8,
        "rate_window_seconds": 10.0,
        "max_requests_per_window": 24,
        "max_slot_length": 28,
        "ledger_mode": "jsonl",
        "ledger_flush_seconds": 15.0,
        "min_thinking_max_tokens": 8192,
    },
    "sandbox": {
        "open_cmd_mode": True,
        "byok_only": False,
        "sse_pace_ms": 0.0,
        "initial_concurrency": 2,
        "max_concurrency": 10,
        "rate_window_seconds": 60.0,
        "max_requests_per_window": 30,
        "max_slot_length": 64,
        "ledger_mode": "jsonl",
        "ledger_flush_seconds": 15.0,
        "min_thinking_max_tokens": 8192,
    },
    "cloud": {
        "open_cmd_mode": False,
        "byok_only": True,
        "sse_pace_ms": 0.0,
        "initial_concurrency": 2,
        "max_concurrency": 10,
        "rate_window_seconds": 60.0,
        "max_requests_per_window": 10,
        "max_slot_length": 28,
        "ledger_mode": "off",
        "ledger_flush_seconds": 30.0,
        "min_thinking_max_tokens": 0,
    },
}


def resolve_user_path(raw: str) -> Path:
    """Cross-platform path expansion & normalization (macOS / Linux / Windows)."""
    return Path(raw).expanduser().resolve()


def safe_chmod_600(path: str | Path) -> str:
    """Apply 0600 on POSIX; degrade gracefully on Windows without raising."""
    if os.name == "nt":
        return "SKIP_POSIX_CHMOD"
    try:
        os.chmod(str(path), 0o600)
        return "0600"
    except Exception:
        return "CHMOD_WARN"


def check_file_mode_600(path: str | Path) -> str:
    """Inspect file permission safely across POSIX & Windows."""
    if os.name == "nt":
        return "SKIP_POSIX_CHMOD"
    try:
        p = Path(path)
        if not p.exists():
            return "NOT_FOUND"
        mode = stat.S_IMODE(p.stat().st_mode)
        return "OK_0600" if mode == 0o600 else f"WARN_{oct(mode)}"
    except Exception:
        return "CHECK_ERR"


def mask_secret(val: str) -> str:
    """Return strictly redacted secret preview (first 4 + last 4 chars)."""
    s = (val or "").strip()
    if not s:
        return "none"
    if len(s) <= 10:
        return "****"
    return f"{s[:4]}...{s[-4:]}"


def _parse_bool(val: Any, default: bool) -> bool:
    if val is None or val == "":
        return default
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() in ("1", "true", "yes", "on")


def _default_allowed_roots() -> tuple[str, ...]:
    raw = os.environ.get("AEGIS_ALLOWED_ROOTS", "").strip()
    if raw:
        # Support both OS pathsep (':' / ';') and comma-separated lists
        sep_pat = r"[,;]+" if os.name == "nt" else r"[,:]+"
        parts = [
            os.path.realpath(os.path.expanduser(p.strip()))
            for p in re.split(sep_pat, raw)
            if p.strip()
        ]
        if parts:
            return tuple(parts)
    return (os.path.realpath(os.getcwd()),)


def _is_placeholder_key(val: str) -> bool:
    low = val.strip().lower()
    if not low or len(low) < 8:
        return True
    return any(tok in low for tok in ("your_", "_here", "placeholder", "changeme", "xxx", "example"))


def _read_key_from_env_file(path: str, key_names: tuple[str, ...]) -> tuple[str, str]:
    if not os.path.isfile(path):
        return "", ""
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                s = line.strip()
                if not s or s.startswith("#") or "=" not in s:
                    continue
                k, v = s.split("=", 1)
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if k in key_names and v and not _is_placeholder_key(v):
                    return v, f"file:{os.path.basename(path)}:{k}"
    except Exception:
        pass
    return "", ""


def _read_key_from_json_models(path: str) -> tuple[str, str]:
    """Safely inspect WorkBuddy/agent JSON model configs for a non-placeholder DeepSeek key."""
    if not os.path.isfile(path):
        return "", ""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8", errors="ignore"))
        items = data if isinstance(data, list) else (data.get("models") if isinstance(data, dict) else None)
        if not isinstance(items, list):
            return "", ""
        for item in items:
            if not isinstance(item, dict):
                continue
            blob = json.dumps(item, ensure_ascii=False).lower()
            if "deepseek" not in blob:
                continue
            for k in ("apiKey", "api_key", "key"):
                v = str(item.get(k) or "").strip()
                if v and not _is_placeholder_key(v):
                    return v, f"json:{os.path.basename(os.path.dirname(path))}/{os.path.basename(path)}"
    except Exception:
        pass
    return "", ""


def discover_local_clients(home: Path | None = None) -> list[str]:
    """Detect installed local AI clients whose configs/MCP can be inherited."""
    h = (home or Path.home()).expanduser().resolve()
    probes = {
        "dsh": [h / ".dsh"],
        "workbuddy": [h / ".workbuddy"],
        "codex": [h / ".codex"],
        "cursor": [h / ".cursor"],
        "claude-code": [h / ".claude", h / ".claude.json"],
        "claude-desktop": [
            h / "Library" / "Application Support" / "Claude",
            h / ".config" / "Claude",
        ],
        "opencode": [h / ".config" / "opencode", h / ".opencode"],
        "windsurf": [h / ".codeium" / "windsurf"],
    }
    found: list[str] = []
    for name, cands in probes.items():
        if any(p.exists() for p in cands):
            found.append(name)
    return found


def inherit_deepseek_api_key(home: Path | None = None) -> tuple[str, str]:
    """Auto-inherit DeepSeek official API key from env or local DSH / WorkBuddy / Agent configs."""
    key_names = ("DEEPSEEK_API_KEY", "DS_OFFICIAL_KEY", "DS_API_KEY")
    for k in key_names:
        val = os.environ.get(k, "").strip()
        if val and not _is_placeholder_key(val):
            return val, f"env:{k}"

    h = (home or Path.home()).expanduser().resolve()
    candidate_env_files = [
        Path.cwd() / ".env",
        h / ".dsh" / ".env",
        h / ".dsh" / "gateway" / "cloud-gw.env",
        h / ".workbuddy" / ".env",
        h / ".codex" / ".env",
        h / ".config" / "opencode" / ".env",
        h / ".cursor" / ".env",
        h / ".claude" / ".env",
    ]
    for fpath in candidate_env_files:
        val, src = _read_key_from_env_file(str(fpath), key_names)
        if val:
            return val, src

    candidate_json_files = [
        h / ".workbuddy" / "models.json",
        h / ".workbuddy" / "settings.json",
    ]
    for jpath in candidate_json_files:
        val, src = _read_key_from_json_models(str(jpath))
        if val:
            return val, src
    return "", "none"


def load_json_config(path: str | None = None) -> dict[str, Any]:
    cfg_path = path or os.environ.get("AEGIS_CONFIG_FILE") or os.path.join(os.getcwd(), "aegis.config.json")
    if cfg_path and os.path.isfile(cfg_path):
        try:
            with open(cfg_path, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
        except Exception:
            pass
    return {}


def default_providers() -> dict[str, dict[str, Any]]:
    return {
        "ds_official": {
            "display_name": "DeepSeek Official (V4.1-Flash Direct)",
            "base_url": "https://api.deepseek.com/v1",
            "default_model": "deepseek-flash",
            "default_thinking": {"type": "enabled"},
            "default_reasoning_effort": "high",
            "via_cf": False,
            "api_key_env": "DEEPSEEK_API_KEY",
            "description": "Default direct official DeepSeek-V4.1-Flash API (thinking enabled, no CF relay).",
        },
        "dsh_official_test": {
            "display_name": "DSH Official Test (8778 Easy · V4.1-Flash)",
            "base_url": "https://api.deepseek.com/v1",
            "default_model": "deepseek-flash",
            "default_thinking": {"type": "enabled"},
            "default_reasoning_effort": "high",
            "via_cf": False,
            "api_key_env": "DEEPSEEK_API_KEY",
            "governance_mode": "easy_v1_2",
            "window_rollover_tokens": 100000,
            "description": "Official DeepSeek-V4.1-Flash upstream with 8778 Easy governance & default thinking.",
        },
    }


def _resolve_profile(raw: dict[str, Any]) -> str:
    p = (os.environ.get("AEGIS_PROFILE") or str(raw.get("profile") or "local")).strip().lower()
    return p if p in PROFILE_PRESETS else "local"


def _resolve_val(env_key: str, raw: dict[str, Any], raw_key: str, fallback: Any) -> Any:
    ev = os.environ.get(env_key)
    if ev is not None and ev.strip() != "":
        return ev.strip()
    if raw_key in raw and raw[raw_key] is not None and raw[raw_key] != "":
        return raw[raw_key]
    return fallback


@dataclass(frozen=True)
class GatewaySettings:
    profile: str = field(default_factory=lambda: _resolve_profile({}))
    host: str = field(default_factory=lambda: os.environ.get("AEGIS_HOST", "127.0.0.1"))
    port: int = field(default_factory=lambda: int(os.environ.get("AEGIS_PORT", "8778")))
    default_provider: str = field(default_factory=lambda: os.environ.get("AEGIS_DEFAULT_PROVIDER", "ds_official"))
    cf_relay_enabled: bool = field(
        default_factory=lambda: _parse_bool(
            os.environ.get("AEGIS_CF_TRANS_ENABLED") or os.environ.get("AEGIS_CF_RELAY_ENABLED"),
            False,
        )
    )
    cf_relay_base_url: str = field(
        default_factory=lambda: (
            os.environ.get("AEGIS_CF_TRANS_URL")
            or os.environ.get("AEGIS_CF_RELAY_URL")
            or ""
        ).strip()
    )
    open_cmd_mode: bool = field(default_factory=lambda: _parse_bool(os.environ.get("AEGIS_CMD_OPEN_MODE"), False))
    byok_only: bool = field(default_factory=lambda: _parse_bool(os.environ.get("AEGIS_BYOK_ONLY"), False))
    sse_pace_ms: float = field(default_factory=lambda: float(os.environ.get("AEGIS_SSE_PACE_MS", "0")))
    gc_interval_seconds: float = field(default_factory=lambda: float(os.environ.get("AEGIS_GC_INTERVAL", "300")))
    cache_ttl_seconds: float = field(default_factory=lambda: float(os.environ.get("AEGIS_CACHE_TTL", "3600")))
    cache_grace_seconds: float = field(default_factory=lambda: float(os.environ.get("AEGIS_CACHE_GRACE", "1800")))
    ledger_mode: str = field(default_factory=lambda: os.environ.get("AEGIS_LEDGER_MODE", "jsonl").strip().lower())
    ledger_dir: str = field(default_factory=lambda: os.environ.get("AEGIS_LEDGER_DIR", "~/.aegis/ledger").strip())
    ledger_flush_seconds: float = field(default_factory=lambda: float(os.environ.get("AEGIS_LEDGER_FLUSH_SECONDS", "15")))
    min_thinking_max_tokens: int = field(default_factory=lambda: int(os.environ.get("AEGIS_MIN_THINKING_MAX_TOKENS", "8192")))
    rules_dir: str = field(default_factory=lambda: os.environ.get("AEGIS_RULES_DIR", "").strip())
    ticket_ttl_seconds: float = field(default_factory=lambda: float(os.environ.get("AEGIS_TICKET_TTL", "30.0")))
    initial_concurrency: int = field(default_factory=lambda: int(os.environ.get("AEGIS_INIT_CONCURRENCY", "2")))
    max_concurrency: int = field(default_factory=lambda: int(os.environ.get("AEGIS_MAX_CONCURRENCY", "8")))
    rate_window_seconds: float = field(default_factory=lambda: float(os.environ.get("AEGIS_RATE_WINDOW", "10.0")))
    max_requests_per_window: int = field(default_factory=lambda: int(os.environ.get("AEGIS_MAX_REQS_WINDOW", "24")))
    window_rollover_tokens: int = field(default_factory=lambda: int(os.environ.get("AEGIS_ROLLOVER_TOKENS", "100000")))
    max_slots: int = field(default_factory=lambda: int(os.environ.get("AEGIS_MAX_SLOTS", "8")))
    max_slot_length: int = field(default_factory=lambda: int(os.environ.get("AEGIS_MAX_SLOT_LENGTH", "28")))
    allowed_roots: tuple[str, ...] = field(default_factory=_default_allowed_roots)
    providers: dict[str, dict[str, Any]] = field(default_factory=default_providers)
    version: str = "1.2.0-rc4"

    def to_public_spec(self) -> dict[str, Any]:
        """Sanitized normalized config contract exposed to external Agents (/gw/config)."""
        return {
            "schema": "aegis.config.v1",
            "version": self.version,
            "profile": self.profile,
            "available_profiles": list(PROFILE_PRESETS.keys()),
            "default_provider": self.default_provider,
            "cf_relay_enabled": self.cf_relay_enabled,
            "open_cmd_mode": self.open_cmd_mode,
            "byok_only": self.byok_only,
            "sse_pace_ms": self.sse_pace_ms,
            "lifespan": {
                "ticket_ttl_seconds": self.ticket_ttl_seconds,
                "initial_concurrency": self.initial_concurrency,
                "max_concurrency": self.max_concurrency,
                "rate_window_seconds": self.rate_window_seconds,
                "max_requests_per_window": self.max_requests_per_window,
            },
            "cmd_frame": {
                "max_slots": self.max_slots,
                "max_slot_length": self.max_slot_length,
                "shell": False,
            },
            "memory_gc": {
                "gc_interval_seconds": self.gc_interval_seconds,
                "cache_ttl_seconds": self.cache_ttl_seconds,
                "cache_grace_seconds": self.cache_grace_seconds,
            },
            "ledger": {
                "mode": self.ledger_mode,
                "dir": self.ledger_dir,
                "flush_seconds": self.ledger_flush_seconds,
            },
            "thinking_guard": {
                "min_thinking_max_tokens": self.min_thinking_max_tokens,
            },
            "rules_dir_configured": bool(self.rules_dir),
            "agent_entry_endpoints": {
                "config": "GET /gw/config",
                "bootstrap": "GET /gw/bootstrap",
                "feel": "GET /gw/feel",
                "rules_catalog": "GET /gw/rules/catalog",
                "rules_request": "POST /gw/rules/request",
                "ledger_summary": "GET /gw/ledger/summary",
                "ledger_events": "GET /gw/ledger/events",
                "cmd_prepare": "POST /gw/cmd/prepare",
                "cmd_send": "POST /gw/cmd/send",
                "chat": "POST /v1/chat/completions",
                "ui": "GET /ui",
            },
            "cli_commands": {
                "doctor": "python3 -m aegis_fastapi.config doctor --json",
                "claim_mcp": "python3 -m aegis_fastapi.config claim-mcp --dry-run",
                "show": "python3 -m aegis_fastapi.config show",
                "init": "python3 -m aegis_fastapi.config init --profile local",
                "set": "python3 -m aegis_fastapi.config set profile=sandbox open_cmd_mode=true",
            },
        }

    @classmethod
    def from_config(cls, config_path: str | None = None) -> "GatewaySettings":
        raw = load_json_config(config_path)
        profile = _resolve_profile(raw)
        preset = PROFILE_PRESETS[profile]

        provs = default_providers()
        if isinstance(raw.get("providers"), dict):
            for name, pcfg in raw["providers"].items():
                if isinstance(pcfg, dict):
                    merged = dict(provs.get(name, {}))
                    merged.update(pcfg)
                    provs[name] = merged

        roots = _default_allowed_roots()
        if not os.environ.get("AEGIS_ALLOWED_ROOTS", "").strip() and isinstance(raw.get("allowed_roots"), list) and raw["allowed_roots"]:
            roots = tuple(os.path.realpath(os.path.expanduser(str(p))) for p in raw["allowed_roots"])

        cf_env = os.environ.get("AEGIS_CF_TRANS_ENABLED") or os.environ.get("AEGIS_CF_RELAY_ENABLED")
        cf_default = bool(raw.get("cf_trans_enabled", raw.get("cf_relay_enabled", False)))
        cf_enabled = _parse_bool(cf_env, cf_default) if cf_env is not None else cf_default

        return cls(
            profile=profile,
            host=str(_resolve_val("AEGIS_HOST", raw, "host", "127.0.0.1")),
            port=int(_resolve_val("AEGIS_PORT", raw, "port", 8778)),
            default_provider=str(_resolve_val("AEGIS_DEFAULT_PROVIDER", raw, "default_provider", "ds_official")),
            cf_relay_enabled=cf_enabled,
            cf_relay_base_url=str(
                os.environ.get("AEGIS_CF_TRANS_URL")
                or os.environ.get("AEGIS_CF_RELAY_URL")
                or raw.get("cf_trans_base_url")
                or raw.get("cf_relay_base_url")
                or ""
            ).strip(),
            open_cmd_mode=_parse_bool(_resolve_val("AEGIS_CMD_OPEN_MODE", raw, "open_cmd_mode", preset["open_cmd_mode"]), preset["open_cmd_mode"]),
            byok_only=_parse_bool(_resolve_val("AEGIS_BYOK_ONLY", raw, "byok_only", preset["byok_only"]), preset["byok_only"]),
            sse_pace_ms=float(_resolve_val("AEGIS_SSE_PACE_MS", raw, "sse_pace_ms", preset["sse_pace_ms"])),
            gc_interval_seconds=float(_resolve_val("AEGIS_GC_INTERVAL", raw, "gc_interval_seconds", 300.0)),
            cache_ttl_seconds=float(_resolve_val("AEGIS_CACHE_TTL", raw, "cache_ttl_seconds", 3600.0)),
            cache_grace_seconds=float(_resolve_val("AEGIS_CACHE_GRACE", raw, "cache_grace_seconds", 1800.0)),
            ledger_mode=str(_resolve_val("AEGIS_LEDGER_MODE", raw, "ledger_mode", preset["ledger_mode"])).strip().lower(),
            ledger_dir=str(_resolve_val("AEGIS_LEDGER_DIR", raw, "ledger_dir", "~/.aegis/ledger")).strip(),
            ledger_flush_seconds=float(_resolve_val("AEGIS_LEDGER_FLUSH_SECONDS", raw, "ledger_flush_seconds", preset["ledger_flush_seconds"])),
            min_thinking_max_tokens=int(_resolve_val("AEGIS_MIN_THINKING_MAX_TOKENS", raw, "min_thinking_max_tokens", preset["min_thinking_max_tokens"])),
            rules_dir=str(_resolve_val("AEGIS_RULES_DIR", raw, "rules_dir", "")).strip(),
            ticket_ttl_seconds=float(_resolve_val("AEGIS_TICKET_TTL", raw, "ticket_ttl_seconds", 30.0)),
            initial_concurrency=int(_resolve_val("AEGIS_INIT_CONCURRENCY", raw, "initial_concurrency", preset["initial_concurrency"])),
            max_concurrency=int(_resolve_val("AEGIS_MAX_CONCURRENCY", raw, "max_concurrency", preset["max_concurrency"])),
            rate_window_seconds=float(_resolve_val("AEGIS_RATE_WINDOW", raw, "rate_window_seconds", preset["rate_window_seconds"])),
            max_requests_per_window=int(_resolve_val("AEGIS_MAX_REQS_WINDOW", raw, "max_requests_per_window", preset["max_requests_per_window"])),
            window_rollover_tokens=int(_resolve_val("AEGIS_ROLLOVER_TOKENS", raw, "window_rollover_tokens", 100000)),
            max_slots=int(_resolve_val("AEGIS_MAX_SLOTS", raw, "max_slots", 8)),
            max_slot_length=int(_resolve_val("AEGIS_MAX_SLOT_LENGTH", raw, "max_slot_length", preset["max_slot_length"])),
            allowed_roots=roots,
            providers=provs,
        )


_MUTABLE_TYPES: dict[str, type] = {
    "profile": str,
    "host": str,
    "port": int,
    "default_provider": str,
    "cf_relay_enabled": bool,
    "cf_relay_base_url": str,
    "open_cmd_mode": bool,
    "byok_only": bool,
    "sse_pace_ms": float,
    "gc_interval_seconds": float,
    "cache_ttl_seconds": float,
    "cache_grace_seconds": float,
    "ledger_mode": str,
    "ledger_dir": str,
    "ledger_flush_seconds": float,
    "min_thinking_max_tokens": int,
    "rules_dir": str,
    "ticket_ttl_seconds": float,
    "initial_concurrency": int,
    "max_concurrency": int,
    "rate_window_seconds": float,
    "max_requests_per_window": int,
    "window_rollover_tokens": int,
    "max_slots": int,
    "max_slot_length": int,
}


def _coerce_cli_value(key: str, raw_val: str) -> Any:
    if key not in _MUTABLE_TYPES:
        raise ValueError(f"Unsupported config key '{key}'. Allowed: {sorted(_MUTABLE_TYPES.keys())}")
    t = _MUTABLE_TYPES[key]
    if t is bool:
        return _parse_bool(raw_val, False)
    if t is int:
        return int(raw_val)
    if t is float:
        return float(raw_val)
    if key == "profile" and raw_val.strip().lower() not in PROFILE_PRESETS:
        raise ValueError(f"Invalid profile '{raw_val}'. Choose from: {list(PROFILE_PRESETS.keys())}")
    if key == "ledger_mode" and raw_val.strip().lower() not in ("off", "jsonl", "sqlite"):
        raise ValueError(f"Invalid ledger_mode '{raw_val}'. Choose from: off, jsonl, sqlite")
    return raw_val.strip()


def run_doctor(config_path: str | None = None, probe_upstream: bool = False) -> dict[str, Any]:
    """Cross-platform self-check diagnostic for macOS / Linux / Windows."""
    from aegis_fastapi.runtime_feel import probe_runtime_feel

    cfg_file = config_path or os.environ.get("AEGIS_CONFIG_FILE") or os.path.join(os.getcwd(), "aegis.config.json")
    cfg = GatewaySettings.from_config(config_path)
    feel = probe_runtime_feel(force=True)
    key_val, key_src = inherit_deepseek_api_key()

    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    py_ok = sys.version_info >= (3, 10)

    # Check port availability
    port_listening = False
    try:
        with socket.create_connection((cfg.host, cfg.port), timeout=0.6):
            port_listening = True
    except OSError:
        port_listening = False

    # Check httpx & h2
    has_httpx = False
    has_h2 = False
    try:
        import httpx  # noqa: F401
        has_httpx = True
    except Exception:
        pass
    try:
        import h2  # noqa: F401
        has_h2 = True
    except Exception:
        pass

    # Sensitive file permission checks (POSIX 0600, Windows SKIP_POSIX_CHMOD)
    perm_checks: dict[str, str] = {}
    for cand in (cfg_file, os.path.join(os.getcwd(), ".env"), os.path.expanduser("~/.dsh/.env")):
        if os.path.isfile(cand):
            perm_checks[os.path.basename(cand)] = check_file_mode_600(cand)

    upstream_probe: dict[str, Any] = {"checked": False}
    if probe_upstream:
        import urllib.request
        import urllib.error
        pcfg = cfg.providers.get(cfg.default_provider) or {}
        base_url = str(pcfg.get("base_url") or "https://api.deepseek.com/v1").rstrip("/")
        t0 = time.perf_counter()
        try:
            req = urllib.request.Request(f"{base_url}/models", method="GET", headers={"User-Agent": "AegisDoctor/1.2"})
            with urllib.request.urlopen(req, timeout=8) as r:
                upstream_probe = {"checked": True, "reachable": True, "http": r.status, "latency_ms": round((time.perf_counter() - t0) * 1000, 1)}
        except urllib.error.HTTPError as e:
            # 401/403 from upstream still proves TCP/TLS reachability!
            upstream_probe = {"checked": True, "reachable": True, "http": e.code, "latency_ms": round((time.perf_counter() - t0) * 1000, 1)}
        except Exception as e:
            upstream_probe = {"checked": True, "reachable": False, "error": str(e)[:120], "latency_ms": round((time.perf_counter() - t0) * 1000, 1)}

    warnings: list[str] = []
    if not py_ok:
        warnings.append(f"Python {py_ver} < 3.10")
    if not key_val and not cfg.byok_only:
        warnings.append("No upstream API key inherited (set DEEPSEEK_API_KEY or use BYOK).")
    if not has_h2:
        warnings.append("Optional 'h2' package not installed; upstream falls back to HTTP/1.1.")

    return {
        "ok": py_ok and (feel.get("shell", {}).get("kind") != "Unknown"),
        "schema": "aegis.doctor.v1",
        "version": cfg.version,
        "runtime": {
            "os_name": os.name,
            "python_version": py_ver,
            "python_ok": py_ok,
            "host": feel.get("host"),
            "shell": feel.get("shell"),
        },
        "config": {
            "config_file": cfg_file if os.path.isfile(cfg_file) else "default_in_memory",
            "profile": cfg.profile,
            "open_cmd_mode": cfg.open_cmd_mode,
            "byok_only": cfg.byok_only,
            "ledger_mode": cfg.ledger_mode,
            "ledger_dir": str(resolve_user_path(cfg.ledger_dir)),
            "key_source": key_src,
            "key_preview": mask_secret(key_val),
            "detected_clients": discover_local_clients(),
            "permissions": perm_checks,
        },
        "network": {
            "bind": f"{cfg.host}:{cfg.port}",
            "port_listening": port_listening,
            "httpx_installed": has_httpx,
            "h2_installed": has_h2,
            "http2_h2_installed": has_h2,
            "upstream_probe": upstream_probe,
        },
        "warnings": warnings,
    }


def _cli_main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="python3 -m aegis_fastapi.config", description="Unified Aegis Gateway Config CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_show = sub.add_parser("show", help="Print normalized effective config (JSON, zero secrets)")
    p_show.add_argument("--path", default=None, help="Optional config JSON path")

    p_doc = sub.add_parser("doctor", help="Cross-platform runtime, config, permission & network self-check")
    p_doc.add_argument("--path", default=None, help="Optional config JSON path")
    p_doc.add_argument("--json", action="store_true", dest="as_json", help="Emit machine-readable JSON")
    p_doc.add_argument("--probe-upstream", action="store_true", help="Probe default upstream TCP/TLS latency")

    p_init = sub.add_parser("init", help="Initialize or inherit aegis.config.json cleanly")
    p_init.add_argument("--profile", default="local", choices=list(PROFILE_PRESETS.keys()))
    p_init.add_argument("--path", default="aegis.config.json")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing profile fields")

    p_set = sub.add_parser("set", help="Safely patch key=value pairs in aegis.config.json")
    p_set.add_argument("pairs", nargs="+", help="key=value pairs (e.g. profile=sandbox open_cmd_mode=true)")
    p_set.add_argument("--path", default="aegis.config.json")

    p_mcp = sub.add_parser("claim-mcp", help="Auto-detect and configure MCP Bridge for DSH / WorkBuddy / Cursor / Claude / Windsurf")
    p_mcp.add_argument("--target", default="auto", choices=["auto", "all", "dsh", "workbuddy", "cursor", "claude-code", "claude-desktop", "windsurf"])
    p_mcp.add_argument("--dry-run", action="store_true", help="Preview changes without writing files")
    p_mcp.add_argument("--undo", action="store_true", help="Remove only the aegis-dsh-gateway MCP entry")
    p_mcp.add_argument("--json", action="store_true", dest="as_json", help="Emit machine-readable JSON")
    p_mcp.add_argument("--base-url", default="", help="Override AEGIS_BASE_URL (default http://127.0.0.1:8778)")

    args = parser.parse_args(argv)
    if args.cmd == "claim-mcp":
        from aegis_fastapi.claim_mcp import run_claim_mcp_cli

        cli_args = ["--target", args.target]
        if args.dry_run:
            cli_args.append("--dry-run")
        if args.undo:
            cli_args.append("--undo")
        if args.as_json:
            cli_args.append("--json")
        if args.base_url:
            cli_args.extend(["--base-url", args.base_url])
        return run_claim_mcp_cli(cli_args)

    if args.cmd == "doctor":
        rep = run_doctor(config_path=args.path, probe_upstream=bool(args.probe_upstream))
        if args.as_json:
            print(json.dumps(rep, ensure_ascii=False, indent=2))
        else:
            st = "OK" if rep["ok"] else "WARN"
            rt = rep["runtime"]
            cf = rep["config"]
            nw = rep["network"]
            print(f"[Aegis Doctor {rep['version']}] Status: {st}")
            print(f"  OS / Shell : {rt['host'].get('system')} {rt['host'].get('release')} | shell={rt['shell'].get('kind')} | Python {rt['python_version']}")
            print(f"  Profile    : {cf['profile']} (open_cmd={cf['open_cmd_mode']}, byok={cf['byok_only']}, ledger={cf['ledger_mode']})")
            print(f"  Key Source : {cf['key_source']} ({cf['key_preview']}) | Perms: {cf['permissions']}")
            print(f"  Port / H2  : {nw['bind']} listening={nw['port_listening']} | httpx={nw['httpx_installed']} h2={nw['http2_h2_installed']}")
            if nw["upstream_probe"].get("checked"):
                print(f"  Upstream   : {nw['upstream_probe']}")
            if rep["warnings"]:
                print(f"  Warnings   : {rep['warnings']}")
        return 0 if rep["ok"] else 1

    if args.cmd == "show":
        cfg = GatewaySettings.from_config(args.path)
        _, key_src = inherit_deepseek_api_key()
        out = cfg.to_public_spec()
        out["inherited_key_source"] = key_src
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "init":
        target = os.path.abspath(args.path)
        existing = load_json_config(target) if os.path.isfile(target) else {}
        preset = PROFILE_PRESETS[args.profile]
        merged: dict[str, Any] = {
            "profile": args.profile,
            "host": existing.get("host", "127.0.0.1"),
            "port": existing.get("port", 8778),
            "default_provider": existing.get("default_provider", "ds_official"),
            "cf_relay_enabled": existing.get("cf_relay_enabled", False),
            **preset,
        }
        if existing and not args.force:
            # Preserve existing user overrides (inherit seamlessly)
            for k, v in existing.items():
                if k != "profile":
                    merged[k] = v
            merged["profile"] = args.profile
        with open(target, "w", encoding="utf-8") as f:
            json.dump(merged, f, ensure_ascii=False, indent=2)
            f.write("\n")
        _, key_src = inherit_deepseek_api_key()
        print(json.dumps({
            "ok": True,
            "action": "init",
            "path": target,
            "profile": args.profile,
            "inherited_existing": bool(existing),
            "inherited_key_source": key_src,
        }, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "set":
        target = os.path.abspath(args.path)
        data = load_json_config(target) if os.path.isfile(target) else {"profile": "local"}
        updated = {}
        for pair in args.pairs:
            if "=" not in pair:
                raise SystemExit(f"Invalid pair '{pair}'; expected key=value")
            k, v = pair.split("=", 1)
            k = k.strip()
            coerced = _coerce_cli_value(k, v)
            data[k] = coerced
            updated[k] = coerced
        with open(target, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
        print(json.dumps({"ok": True, "action": "set", "path": target, "updated": updated}, ensure_ascii=False, indent=2))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(_cli_main())
