"""Gateway-exclusive LocalCommandSender service using standardized decorators & PostLifeSpan."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import shutil
import subprocess
import threading
import time
from typing import Any

from aegis_fastapi.config import GatewaySettings
from aegis_fastapi.decorators import (
    GatewayPolicyError,
    enforce_atomic_frame,
    require_readonly_default,
    timed_operation,
)
from aegis_fastapi.middlewares import PostLifeSpanManager
from aegis_fastapi.runtime_feel import probe_runtime_feel

ALLOWED_READONLY_HEADS: frozenset[str] = frozenset(
    {
        "python3", "python", "node", "git", "ls", "stat", "df",
        "grep", "find", "wc", "head", "tail", "uname", "which",
        "sw_vers", "pmset", "sysctl", "hostname", "pwd",
    }
)


class LocalCommandSenderService:
    """Two-stage ticketed command executor with zero raw-command bypass."""

    def __init__(self, settings: GatewaySettings, lifespan: PostLifeSpanManager):
        self.settings = settings
        self.lifespan = lifespan
        self._secret = secrets.token_bytes(32)
        self._lock = threading.Lock()
        self._vault: dict[str, dict[str, Any]] = {}
        self._consumed: set[str] = set()
        self._stats = {"prepares_ok": 0, "sends_ok": 0, "rejections": 0}

    def _sign(self, payload: str) -> str:
        return hmac.new(self._secret, payload.encode("utf-8"), hashlib.sha256).hexdigest()[:32]

    @staticmethod
    def _resolve_executable(cmd_head: str) -> str | None:
        return shutil.which(cmd_head)

    @enforce_atomic_frame
    def _build_verified_argv(
        self,
        fields: dict[str, Any],
        feel: dict[str, Any],
        tokens: list[str],
    ) -> list[str]:
        head, args = tokens[0], tokens[1:]
        if head not in ALLOWED_READONLY_HEADS:
            raise GatewayPolicyError(403, "CMD_NOT_WHITELISTED", f"Command head '{head}' is not whitelisted.")
        if head in ("python3", "python", "node") and any(a in ("-c", "-e", "--eval") for a in args):
            raise GatewayPolicyError(400, "SYNTAX_READONLY_FLAG_BLOCKED", f"Inline eval flags forbidden for {head}.")
        if head == "pmset" and (not args or args[0] != "-g"):
            raise GatewayPolicyError(400, "SYNTAX_READONLY_FLAG_BLOCKED", "Only read-only 'pmset -g' is permitted.")
        if head == "sysctl" and any(a == "-w" or "=" in a for a in args):
            raise GatewayPolicyError(400, "SYNTAX_READONLY_FLAG_BLOCKED", "Write flags forbidden for sysctl.")

        exe = self._resolve_executable(head)
        if not exe:
            raise GatewayPolicyError(400, "CMD_NOT_FOUND", f"Executable '{head}' not found on host.")
        return [exe] + [os.path.expanduser(a) if a.startswith("~/") else a for a in args]

    @require_readonly_default
    @timed_operation
    def prepare(
        self,
        fields: dict[str, Any],
        session_id: str = "default",
        *,
        access_mode: str = "read_only",
        allow_write: bool = False,
    ) -> dict[str, Any]:
        feel = probe_runtime_feel(force=False)
        try:
            argv = self._build_verified_argv(fields, feel)
        except GatewayPolicyError as err:
            with self._lock:
                self._stats["rejections"] += 1
            if err.status_code == 403:
                self.lifespan.penalize(session_id)
            raise

        ticket_id = f"tk_{secrets.token_hex(8)}"
        ok_lease, lease_status, lease_meta = self.lifespan.acquire_lease(
            session_id, ticket_id, self.settings.ticket_ttl_seconds
        )
        if not ok_lease:
            with self._lock:
                self._stats["rejections"] += 1
            raise GatewayPolicyError(lease_status, lease_meta["code"], lease_meta["error"], extra=lease_meta)

        exp = float(lease_meta["expires_at"])
        spec_hash = hashlib.sha256(json.dumps(argv, ensure_ascii=False).encode("utf-8")).hexdigest()[:16]
        ticket_token = f"{ticket_id}.{self._sign(f'{ticket_id}|{spec_hash}|{int(exp)}')}"

        with self._lock:
            self._vault[ticket_id] = {
                "ticket_token": ticket_token,
                "session_id": session_id,
                "argv": argv,
                "exp": exp,
                "slot_count": len(argv),
            }
            self._stats["prepares_ok"] += 1

        return {
            "ok": True,
            "code": "TICKET_ISSUED",
            "ticket": ticket_token,
            "exec_route": "/gw/cmd/send",
            "slots_used": len(argv),
            "lifespan": lease_meta,
        }

    @timed_operation
    def send(self, body: dict[str, Any], ticket_header: str = "") -> dict[str, Any]:
        if any(k in body for k in ("cmd", "command", "argv")):
            with self._lock:
                self._stats["rejections"] += 1
            raise GatewayPolicyError(403, "RAW_COMMAND_FORBIDDEN", "Raw commands are forbidden; use a valid ticket.")

        token = (ticket_header or str(body.get("ticket") or "")).strip()
        if not token:
            raise GatewayPolicyError(401, "TICKET_MISSING", "Missing ticket header or body token.")
        if "." not in token:
            raise GatewayPolicyError(403, "INVALID_TICKET", "Malformed ticket signature.")

        ticket_id, _ = token.split(".", 1)
        now = time.time()

        with self._lock:
            if ticket_id in self._consumed:
                self.lifespan.record_consumed_block()
                raise GatewayPolicyError(422, "TICKET_CONSUMED", "Ticket already consumed; replay forbidden.")
            entry = self._vault.get(ticket_id)
            if not entry or not hmac.compare_digest(entry["ticket_token"], token):
                raise GatewayPolicyError(403, "INVALID_TICKET", "Ticket not found or signature invalid.")
            if now > entry["exp"]:
                self._vault.pop(ticket_id, None)
                self._consumed.add(ticket_id)
                self.lifespan.record_expired_block(ticket_id)
                raise GatewayPolicyError(401, "TICKET_EXPIRED", "Ticket expired outside lifespan TTL.")
            self._vault.pop(ticket_id, None)
            self._consumed.add(ticket_id)

        try:
            proc = subprocess.run(
                entry["argv"],
                capture_output=True,
                text=True,
                timeout=10.0,
                shell=False,
                stdin=subprocess.DEVNULL,
            )
            release_info = self.lifespan.release_lease(
                ticket_id, entry["session_id"], succeeded=(proc.returncode == 0)
            )
            with self._lock:
                self._stats["sends_ok"] += 1
            return {
                "ok": proc.returncode == 0,
                "code": "EXECUTED",
                "sent": True,
                "ticket_consumed": ticket_id,
                "exit_code": proc.returncode,
                "lifespan": release_info,
                "stdout": (proc.stdout or "")[:2048],
                "stderr": (proc.stderr or "")[:512],
            }
        except Exception as exc:
            self.lifespan.release_lease(ticket_id, entry["session_id"], succeeded=False)
            raise GatewayPolicyError(500, "EXEC_ERROR", str(exc))

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "ok": True,
                "module": "aegis_fastapi.command_sender",
                "version": self.settings.version,
                "default_access": "read_only",
                "active_tickets": len(self._vault),
                "consumed_tickets": len(self._consumed),
                "post_lifespan": self.lifespan.snapshot(),
                "stats": dict(self._stats),
            }
