#!/usr/bin/env python3
"""Unified configuration & OpenAPI 3.0 schema for Aegis DSH Gateway."""
from __future__ import annotations

import os
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent
GATEWAY_DIR = REPO_ROOT / "gateway"
PRESETS_DIR = Path(os.environ.get("AEGIS_PRESETS_DIR") or (REPO_ROOT / "presets"))
DOCS_DIR = Path(os.environ.get("AEGIS_DOCS_DIR") or (REPO_ROOT / "docs"))
STATE_DIR = Path(os.environ.get("AEGIS_STATE_DIR") or (Path.home() / ".aegis-gateway"))
WORKSPACE_ROOT = Path(os.environ.get("AEGIS_WORKSPACE_ROOT") or (Path.home() / "workspace"))
CACHE_ROOT = Path(os.environ.get("AEGIS_CACHE_ROOT") or (STATE_DIR / "checkpoints"))

GW_HOST = os.environ.get("AEGIS_GW_HOST", "127.0.0.1")
GW_PORT = int(os.environ.get("AEGIS_GW_PORT", "8799"))


def openapi_spec() -> dict:
    """Return a clean OpenAPI 3.0.3 contract for all standardized gateway endpoints."""
    return {
        "openapi": "3.0.3",
        "info": {
            "title": "Aegis DSH Gateway API",
            "version": "1.0.0",
            "description": (
                "Local LLM governance gateway featuring KV-Cache shield, no-draft positive signaling, "
                "default read-only controlled tool execution, encrypted watchdog, dual-provider outpost "
                "dispatch, and structured session/telemetry serialization."
            ),
        },
        "servers": [{"url": f"http://{GW_HOST}:{GW_PORT}"}],
        "paths": {
            "/health": {"get": {"summary": "Gateway health & route readiness"}},
            "/v1/chat/completions": {"post": {"summary": "OpenAI-compatible governed chat proxy (cloud/comd/ds-official)"}},
            "/api/v1/macro/status": {"get": {"summary": "GW-MACRO v2 live session state (alias: /macro/status)"}},
            "/api/v1/pressure": {"get": {"summary": "Forward pressure relief status (alias: /pressure)"}},
            "/api/v1/pressure/checkpoint": {"post": {"summary": "Write 4-pillar handoff checkpoint (alias: /pressure/checkpoint)"}},
            "/api/v1/agent/tools": {"get": {"summary": "List registered read-only tools (alias: /gw-agent/tools)"}},
            "/api/v1/agent/presets": {"get": {"summary": "List hot-reloaded prompt presets (alias: /gw-agent/presets)"}},
            "/api/v1/agent/policy": {"post": {"summary": "Preview task-scoped rule & tool allocation (alias: /gw-agent/policy)"}},
            "/api/v1/agent/watchdog": {"get": {"summary": "Encrypted watchdog stats & error codes (alias: /gw-agent/watchdog)"}},
            "/api/v1/agent/compass": {"get": {"summary": "Cached host environment compass (alias: /gw-agent/compass)"}},
            "/api/v1/agent/xcode": {
                "get": {"summary": "Probe Xcode/Metal/Swift toolchain (alias: /gw-agent/xcode)"},
                "post": {"summary": "Controlled Xcode/Metal/Swift dispatch; read-only unless allow_write=true"},
            },
            "/api/v1/agent/run": {"post": {"summary": "Run governed single-agent tool loop (alias: /gw-agent/run)"}},
            "/api/v1/agent/outpost": {"post": {"summary": "Dispatch dual-provider parallel outposts (alias: /gw-agent/outpost)"}},
            "/api/v1/telemetry/register": {"post": {"summary": "Register read-only DSH companion watchdog (alias: /telemetry/register)"}},
            "/api/v1/telemetry/heartbeat": {"post": {"summary": "Ingest watchdog heartbeat & refresh RESEARCH_DIGEST.md (alias: /telemetry/heartbeat)"}},
            "/api/v1/telemetry/status": {"get": {"summary": "List registered watchdogs & liveness (alias: /telemetry/status)"}},
            "/api/v1/telemetry/digest": {"get": {"summary": "Fetch serialized Markdown/JSON research digest (alias: /telemetry/digest)"}},
            "/api/v1/telemetry/sessions": {"get": {"summary": "List locally recorded gateway session traces (alias: /telemetry/sessions)"}},
            "/api/v1/telemetry/dissect": {"post": {"summary": "Read-only dissection of .zip/.jsonl/.zstd session traces (alias: /telemetry/dissect)"}},
            "/api/v1/telemetry/session-report": {"post": {"summary": "DSH self-report endpoint with dual-view Markdown archival (alias: /telemetry/session-report)"}},
            "/api/v1/telemetry/reports": {"get": {"summary": "List or fetch latest (?latest=1) DSH self-report (alias: /telemetry/reports)"}},
            "/api/v1/openapi.json": {"get": {"summary": "OpenAPI 3.0.3 specification"}},
        },
    }
