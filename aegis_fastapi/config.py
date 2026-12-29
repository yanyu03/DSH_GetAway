"""Portable, host-agnostic configuration for the Aegis FastAPI Gateway."""
from __future__ import annotations

import os
from dataclasses import dataclass, field


def _default_allowed_roots() -> tuple[str, ...]:
    raw = os.environ.get("AEGIS_ALLOWED_ROOTS", "").strip()
    if raw:
        parts = [os.path.realpath(os.path.expanduser(p.strip())) for p in raw.split(os.pathsep) if p.strip()]
        if parts:
            return tuple(parts)
    return (os.path.realpath(os.getcwd()),)


@dataclass(frozen=True)
class GatewaySettings:
    host: str = field(default_factory=lambda: os.environ.get("AEGIS_HOST", "127.0.0.1"))
    port: int = field(default_factory=lambda: int(os.environ.get("AEGIS_PORT", "8799")))
    ticket_ttl_seconds: float = field(default_factory=lambda: float(os.environ.get("AEGIS_TICKET_TTL", "30.0")))
    initial_concurrency: int = field(default_factory=lambda: int(os.environ.get("AEGIS_INIT_CONCURRENCY", "2")))
    max_concurrency: int = field(default_factory=lambda: int(os.environ.get("AEGIS_MAX_CONCURRENCY", "8")))
    rate_window_seconds: float = field(default_factory=lambda: float(os.environ.get("AEGIS_RATE_WINDOW", "10.0")))
    max_requests_per_window: int = field(default_factory=lambda: int(os.environ.get("AEGIS_MAX_REQS_WINDOW", "24")))
    max_slots: int = 8
    max_slot_length: int = 28
    allowed_roots: tuple[str, ...] = field(default_factory=_default_allowed_roots)
    version: str = "1.0.0-portable"
