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
        "uptime", "free", "ip", "ss", "wg", "warp-cli", "systemctl", "curl",
    }
)

_IP_WRITE_TOKENS = frozenset({"add", "del", "delete", "set", "change", "replace", "flush", "append", "prepend"})
_SYSTEMCTL_RO_VERBS = frozenset({"status", "is-active", "is-enabled", "list-units", "list-unit-files"})
_WARP_RO_VERBS = frozenset({"status", "settings", "account", "--version", "-V"})

# Hard high-risk blocklist enforced in AEGIS_CMD_OPEN_MODE (non-destructive open sandbox)
HIGH_RISK_BLOCKED_HEADS: frozenset[str] = frozenset(
    {
        "rm", "rmdir", "shred", "unlink", "dd", "mkfs", "fdisk", "parted",
        "mount", "umount", "shutdown", "reboot", "halt", "poweroff", "init",
        "kill", "killall", "pkill", "sudo", "su", "doas", "chmod", "chown",
        "chgrp", "chattr", "mv", "ln", "tee", "passwd", "useradd", "userdel",
        "usermod", "iptables", "ip6tables", "ufw", "nft", "crontab",
        "sh", "bash", "zsh", "dash", "csh", "tcsh", "fish", "ksh",
        "apt", "apt-get", "dpkg", "yum", "dnf", "pacman", "snap",
        "nc", "ncat", "socat", "ssh", "scp", "sftp", "rsync", "wget",
    }
)


class LocalCommandSenderService:
    """Two-stage ticketed command executor with zero raw-command bypass."""

    def __init__(self, settings: GatewaySettings, lifespan: PostLifeSpanManager, ledger: Any = None):
        self.settings = settings
        self.lifespan = lifespan
        self.ledger = ledger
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
        base_head = os.path.basename(head)
        open_mode = bool(getattr(self.settings, "open_cmd_mode", False))

        if open_mode:
            if base_head in HIGH_RISK_BLOCKED_HEADS:
                raise GatewayPolicyError(
                    403,
                    "HIGH_RISK_CMD_BLOCKED",
                    f"High-risk command '{base_head}' is hard-blocked by safety boundary.",
                    extra={"blocked_binary": base_head},
                )
        else:
            if head not in ALLOWED_READONLY_HEADS:
                raise GatewayPolicyError(403, "CMD_NOT_WHITELISTED", f"Command head '{head}' is not whitelisted.")
            if head in ("python3", "python", "node") and any(a in ("-c", "-e", "--eval") for a in args):
                raise GatewayPolicyError(400, "SYNTAX_READONLY_FLAG_BLOCKED", f"Inline eval flags forbidden for {head}.")

        if base_head == "pmset" and (not args or args[0] != "-g"):
            raise GatewayPolicyError(400, "SYNTAX_READONLY_FLAG_BLOCKED", "Only read-only 'pmset -g' is permitted.")
        if base_head == "sysctl" and any(a == "-w" or "=" in a for a in args):
            raise GatewayPolicyError(400, "SYNTAX_READONLY_FLAG_BLOCKED", "Write flags forbidden for sysctl.")
        if base_head == "ip" and any(a.lower() in _IP_WRITE_TOKENS for a in args):
            raise GatewayPolicyError(400, "SYNTAX_READONLY_FLAG_BLOCKED", "Mutating ip subcommands forbidden.")
        if base_head == "wg" and (not args or args[0] != "show"):
            raise GatewayPolicyError(400, "SYNTAX_READONLY_FLAG_BLOCKED", "Only read-only 'wg show' is permitted (no private keys).")
        if base_head == "warp-cli":
            non_flag = [a for a in args if not a.startswith("-")]
            if not args or (non_flag and non_flag[0] not in _WARP_RO_VERBS) or (not non_flag and args[0] not in _WARP_RO_VERBS):
                raise GatewayPolicyError(400, "SYNTAX_READONLY_FLAG_BLOCKED", "Only read-only warp-cli status/settings/account permitted.")
        if base_head == "systemctl":
            non_flag = [a for a in args if not a.startswith("-")]
            if not non_flag or non_flag[0] not in _SYSTEMCTL_RO_VERBS:
                raise GatewayPolicyError(400, "SYNTAX_READONLY_FLAG_BLOCKED", "Only read-only systemctl status/is-active/list-units permitted.")
        if base_head == "curl":
            urls = [a for a in args if not a.startswith("-") and "." in a]
            if not urls or not all(u.endswith("/cdn-cgi/trace") for u in urls):
                raise GatewayPolicyError(400, "SYNTAX_READONLY_FLAG_BLOCKED", "Read-only curl is restricted to */cdn-cgi/trace endpoints.")
            if any(a in ("-o", "-O", "-X", "-d", "--data", "-T", "--upload-file") for a in args):
                raise GatewayPolicyError(400, "SYNTAX_READONLY_FLAG_BLOCKED", "Write/mutating curl flags forbidden.")

        exe = self._resolve_executable(head)
        if not exe:
            status = 404 if open_mode else 400
            raise GatewayPolicyError(status, "CMD_NOT_FOUND", f"Executable '{head}' not found on host.", extra={"missing_binary": head})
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
                new_granted = self.lifespan.penalize(session_id)
                err.extra["penalty_applied"] = True
                err.extra["granted_concurrency"] = new_granted
            else:
                err.extra.setdefault("penalty_applied", False)
            if self.ledger is not None:
                self.ledger.record_cmd(
                    tenant=session_id.split(":", 1)[0] if ":" in session_id else "local",
                    phase="prepare",
                    head=str(fields.get("slot_1") or ""),
                    status_code=err.status_code,
                    error_code=err.code,
                    offending_slot=str(err.extra.get("offending_slot") or ""),
                    quota_after=err.extra.get("granted_concurrency"),
                )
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
            if self.ledger is not None:
                self.ledger.record_cmd(
                    tenant=entry["session_id"].split(":", 1)[0] if ":" in entry["session_id"] else "local",
                    phase="send",
                    head=os.path.basename(entry["argv"][0]) if entry.get("argv") else "",
                    status_code=200 if proc.returncode == 0 else 422,
                    error_code="" if proc.returncode == 0 else "CMD_NONZERO_EXIT",
                    quota_after=release_info.get("granted_concurrency"),
                )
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
