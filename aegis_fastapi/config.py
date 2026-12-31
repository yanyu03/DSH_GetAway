"""Portable, host-agnostic configuration for Aegis FastAPI Gateway (v1.1 Easy Edition)."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any


def _default_allowed_roots() -> tuple[str, ...]:
    raw = os.environ.get("AEGIS_ALLOWED_ROOTS", "").strip()
    if raw:
        parts = [os.path.realpath(os.path.expanduser(p.strip())) for p in raw.split(os.pathsep) if p.strip()]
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


def inherit_deepseek_api_key() -> tuple[str, str]:
    """Auto-inherit DeepSeek official API key from env or existing local DSH env files."""
    key_names = ("DEEPSEEK_API_KEY", "DS_OFFICIAL_KEY", "DS_API_KEY")
    for k in key_names:
        val = os.environ.get(k, "").strip()
        if val:
            return val, f"env:{k}"

    candidate_files = [
        os.path.join(os.getcwd(), ".env"),
        os.path.expanduser("~/.dsh/.env"),
        os.path.expanduser("~/.dsh/gateway/cloud-gw.env"),
    ]
    for fpath in candidate_files:
        val, src = _read_key_from_env_file(fpath, key_names)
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
            "governance_mode": "easy_v1_1",
            "window_rollover_tokens": 100000,
            "description": "Official DeepSeek-V4.1-Flash upstream with 8778 Easy governance & default thinking.",
        },
    }


@dataclass(frozen=True)
class GatewaySettings:
    host: str = field(default_factory=lambda: os.environ.get("AEGIS_HOST", "127.0.0.1"))
    port: int = field(default_factory=lambda: int(os.environ.get("AEGIS_PORT", "8778")))
    default_provider: str = field(default_factory=lambda: os.environ.get("AEGIS_DEFAULT_PROVIDER", "ds_official"))
    cf_relay_enabled: bool = field(
        default_factory=lambda: (
            os.environ.get("AEGIS_CF_TRANS_ENABLED")
            or os.environ.get("AEGIS_CF_RELAY_ENABLED")
            or "false"
        ).lower() in ("1", "true", "yes")
    )
    cf_relay_base_url: str = field(
        default_factory=lambda: (
            os.environ.get("AEGIS_CF_TRANS_URL")
            or os.environ.get("AEGIS_CF_RELAY_URL")
            or ""
        ).strip()
    )
    ticket_ttl_seconds: float = field(default_factory=lambda: float(os.environ.get("AEGIS_TICKET_TTL", "30.0")))
    initial_concurrency: int = field(default_factory=lambda: int(os.environ.get("AEGIS_INIT_CONCURRENCY", "2")))
    max_concurrency: int = field(default_factory=lambda: int(os.environ.get("AEGIS_MAX_CONCURRENCY", "8")))
    rate_window_seconds: float = field(default_factory=lambda: float(os.environ.get("AEGIS_RATE_WINDOW", "10.0")))
    max_requests_per_window: int = field(default_factory=lambda: int(os.environ.get("AEGIS_MAX_REQS_WINDOW", "24")))
    window_rollover_tokens: int = field(default_factory=lambda: int(os.environ.get("AEGIS_ROLLOVER_TOKENS", "100000")))
    max_slots: int = 8
    max_slot_length: int = 28
    allowed_roots: tuple[str, ...] = field(default_factory=_default_allowed_roots)
    providers: dict[str, dict[str, Any]] = field(default_factory=default_providers)
    version: str = "1.1.0-easy"

    @classmethod
    def from_config(cls, config_path: str | None = None) -> "GatewaySettings":
        raw = load_json_config(config_path)
        provs = default_providers()
        if isinstance(raw.get("providers"), dict):
            for name, pcfg in raw["providers"].items():
                if isinstance(pcfg, dict):
                    merged = dict(provs.get(name, {}))
                    merged.update(pcfg)
                    provs[name] = merged
        roots = _default_allowed_roots()
        if isinstance(raw.get("allowed_roots"), list) and raw["allowed_roots"]:
            roots = tuple(os.path.realpath(os.path.expanduser(str(p))) for p in raw["allowed_roots"])
        return cls(
            host=str(raw.get("host") or os.environ.get("AEGIS_HOST", "127.0.0.1")),
            port=int(raw.get("port") or os.environ.get("AEGIS_PORT", "8778")),
            default_provider=str(raw.get("default_provider") or os.environ.get("AEGIS_DEFAULT_PROVIDER", "ds_official")),
            cf_relay_enabled=bool(raw.get("cf_trans_enabled", raw.get("cf_relay_enabled", False))),
            cf_relay_base_url=str(
                raw.get("cf_trans_base_url")
                or raw.get("cf_relay_base_url")
                or os.environ.get("AEGIS_CF_TRANS_URL")
                or os.environ.get("AEGIS_CF_RELAY_URL")
                or ""
            ).strip(),
            initial_concurrency=int(raw.get("initial_concurrency") or os.environ.get("AEGIS_INIT_CONCURRENCY", "2")),
            max_concurrency=int(raw.get("max_concurrency") or os.environ.get("AEGIS_MAX_CONCURRENCY", "8")),
            window_rollover_tokens=int(raw.get("window_rollover_tokens") or os.environ.get("AEGIS_ROLLOVER_TOKENS", "100000")),
            allowed_roots=roots,
            providers=provs,
        )
