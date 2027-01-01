"""Minimal zero-dependency MCP stdio Bridge for Aegis DSH Gateway (v1.2.0-rc3).

Exposes 3 core tools to Cursor / Claude Code / Codex / Antigravity / OpenCode:
  1. aegis_feel          -> GET  /gw/feel
  2. aegis_rule_request  -> POST /gw/rules/request
  3. aegis_cmd_run       -> POST /gw/cmd/prepare -> POST /gw/cmd/send (auto two-stage)

Usage:
  AEGIS_BASE_URL=http://127.0.0.1:8778 python3 -m aegis_fastapi.mcp_bridge
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from typing import Any, Callable

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "aegis-dsh-gateway-mcp", "version": "1.2.0-rc3"}

TOOL_SPECS: list[dict[str, Any]] = [
    {
        "name": "aegis_feel",
        "description": "Probe live host OS, kernel release, active shell, and dialect from Aegis Gateway (GET /gw/feel).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "force": {"type": "boolean", "description": "Force fresh host probe", "default": False},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "aegis_rule_request",
        "description": "Pull minimal on-demand rule cards (75-110 tokens each) and live RuntimeFeel headers from Aegis Gateway (POST /gw/rules/request).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "intent": {"type": "string", "description": "Short description of the rules you need (e.g. 'open sandbox linux vps http signals')"},
                "packs": {"type": "array", "items": {"type": "string"}, "description": "Optional explicit rule pack IDs"},
                "session_id": {"type": "string", "default": "mcp-default"},
                "discomfort": {"type": "string", "description": "Optional short friction/discomfort signal to report to gateway", "default": ""},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "aegis_cmd_run",
        "description": (
            "Execute a governed command via Aegis Gateway's two-stage HMAC ticketed pipeline (/gw/cmd/prepare -> /gw/cmd/send). "
            "Pass either `argv` (array of up to 8 atomic tokens; headers & NULL padding auto-filled) or raw `fields`. "
            "On 400/403/404/413/422/429 rejections, exact fault pointers (offending_slot, offending_chars, cmd_frame_guide, quota) are returned for 1-step self-healing."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "argv": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Command tokens (e.g. ['git', 'status']); auto-packed into 3-header + 8-slot atomic frame.",
                },
                "fields": {
                    "type": "object",
                    "description": "Optional explicit 3-header + 8-slot fields dict (overrides argv if provided).",
                },
                "session_id": {"type": "string", "default": "mcp-default"},
            },
            "additionalProperties": False,
        },
    },
]


def _default_http_call(
    base_url: str,
    api_token: str,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    extra_headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any]]:
    url = base_url.rstrip("/") + path
    headers: dict[str, str] = {"User-Agent": "AegisMcpBridge/1.2.0-rc3"}
    if api_token:
        headers["X-Aegis-Token"] = api_token
    if body is not None:
        headers["Content-Type"] = "application/json"
    if extra_headers:
        headers.update(extra_headers)
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30.0) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, {"ok": False, "error": raw[:300]}
    except Exception as e:
        return 503, {"ok": False, "code": "GATEWAY_UNREACHABLE", "error": str(e)[:200]}


class AegisMcpBridge:
    """Stateless JSON-RPC 2.0 MCP server bridging stdio tools to Aegis FastAPI Gateway."""

    def __init__(
        self,
        base_url: str | None = None,
        api_token: str | None = None,
        http_caller: Callable[..., tuple[int, dict[str, Any]]] | None = None,
    ) -> None:
        self.base_url = (base_url or os.environ.get("AEGIS_BASE_URL") or "http://127.0.0.1:8778").strip()
        self.api_token = (api_token if api_token is not None else os.environ.get("AEGIS_API_TOKEN", "")).strip()
        self._http = http_caller or _default_http_call
        self._cached_feel: dict[str, Any] | None = None

    def _call_gw(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        return self._http(self.base_url, self.api_token, method, path, body, extra_headers)

    def _get_feel(self, force: bool = False) -> tuple[int, dict[str, Any]]:
        if self._cached_feel is not None and not force:
            return 200, self._cached_feel
        st, data = self._call_gw("GET", "/gw/feel?force=true" if force else "/gw/feel")
        if st == 200 and isinstance(data, dict):
            self._cached_feel = data
        return st, data

    def _exec_tool(self, name: str, arguments: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        args = arguments if isinstance(arguments, dict) else {}
        if name == "aegis_feel":
            st, data = self._get_feel(force=bool(args.get("force", False)))
            return st != 200, {"http_status": st, **data}

        if name == "aegis_rule_request":
            payload = {
                "session_id": str(args.get("session_id") or "mcp-default"),
                "intent": str(args.get("intent") or ""),
                "packs": args.get("packs") if isinstance(args.get("packs"), list) else None,
                "discomfort": str(args.get("discomfort") or ""),
            }
            st, data = self._call_gw("POST", "/gw/rules/request", payload)
            return st != 200, {"http_status": st, **data}

        if name == "aegis_cmd_run":
            sid = str(args.get("session_id") or "mcp-default")
            fields = args.get("fields")
            if not isinstance(fields, dict):
                argv = args.get("argv")
                if not isinstance(argv, list) or not argv:
                    return True, {
                        "http_status": 400,
                        "ok": False,
                        "code": "MISSING_ARGV_OR_FIELDS",
                        "error": "Provide non-empty `argv` list (e.g. ['git', 'status']) or explicit `fields`.",
                    }
                if len(argv) > 8:
                    return True, {
                        "http_status": 400,
                        "ok": False,
                        "code": "ARGV_EXCEEDS_MAX_SLOTS",
                        "got_len": len(argv),
                        "max_slots": 8,
                        "error": f"argv has {len(argv)} tokens which exceeds the 8-slot atomic frame limit; split into smaller steps (never silently truncated).",
                    }
                st_f, feel = self._get_feel(force=False)
                if st_f != 200:
                    return True, {"http_status": st_f, "stage": "feel", **feel}
                host = feel.get("host") or {}
                shell = (feel.get("shell") or {}).get("kind") or ""
                fields = {
                    "os_system": host.get("system") or "",
                    "os_version": host.get("release") or "",
                    "terminal": shell,
                }
                for idx in range(1, 9):
                    fields[f"slot_{idx}"] = str(argv[idx - 1]) if idx - 1 < len(argv) else "NULL"

            st_p, pdata = self._call_gw("POST", "/gw/cmd/prepare", {"session_id": sid, "fields": fields})
            if st_p != 200 or not pdata.get("ticket"):
                return True, {"http_status": st_p, "stage": "prepare", **pdata}

            st_s, sdata = self._call_gw(
                "POST",
                "/gw/cmd/send",
                {},
                extra_headers={"X-GW-Ticket": str(pdata["ticket"])},
            )
            is_err = (st_s != 200) or (sdata.get("ok") is False)
            return is_err, {"http_status": st_s, "stage": "send", **sdata}

        return True, {"ok": False, "code": "UNKNOWN_TOOL", "error": f"Unknown tool '{name}'."}

    def handle_message(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        method = str(msg.get("method") or "")
        req_id = msg.get("id")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

        # Notifications have no id -> no reply
        if req_id is None and method.startswith("notifications/"):
            return None

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": SERVER_INFO,
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOL_SPECS}}

        if method == "tools/call":
            tname = str(params.get("name") or "")
            targs = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            is_err, payload = self._exec_tool(tname, targs)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
                    "isError": is_err,
                },
            }

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    def serve_stdio(self) -> int:
        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except Exception:
                continue
            if not isinstance(msg, dict):
                continue
            resp = self.handle_message(msg)
            if resp is not None:
                sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
                sys.stdout.flush()
        return 0


if __name__ == "__main__":
    raise SystemExit(AegisMcpBridge().serve_stdio())
