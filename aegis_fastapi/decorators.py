"""Standardized, readable decorators for Aegis FastAPI Gateway operations."""
from __future__ import annotations

import functools
import os
import re
import time
from typing import Any, Callable

_FORBIDDEN_SHELL_META = re.compile(r"[|;&><$`\r\n]")


class GatewayPolicyError(Exception):
    """Structured gateway rejection carrying explicit HTTP status & machine code."""

    def __init__(self, status_code: int, code: str, message: str, extra: dict[str, Any] | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.extra = extra or {}

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": False,
            "code": self.code,
            "error": self.message,
            "sent": False,
        }
        payload.update(self.extra)
        return payload


def timed_operation(func: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
    """Attach `elapsed_ms` telemetry to any dict-returning service operation."""

    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> dict[str, Any]:
        started = time.perf_counter()
        result = func(*args, **kwargs)
        if isinstance(result, dict):
            result.setdefault("elapsed_ms", round((time.perf_counter() - started) * 1000, 1))
        return result

    return wrapper


def require_readonly_default(func: Callable[..., Any]) -> Callable[..., Any]:
    """Enforce default read-only posture unless `allow_write=True` is explicitly authorized."""

    @functools.wraps(func)
    def wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
        access_mode = kwargs.get("access_mode", "read_only")
        allow_write = bool(kwargs.get("allow_write", False))
        if access_mode == "write_required" and not allow_write:
            raise GatewayPolicyError(
                status_code=403,
                code="READ_ONLY_BLOCKED",
                message="Gateway defaults to read-only; explicit allow_write=true is required.",
            )
        return func(self, *args, **kwargs)

    return wrapper


def _is_path_token(value: str) -> bool:
    return value.startswith(("~/", "/", "./", "../")) or bool(re.match(r"^[A-Za-z]:[\\/]", value))


def _is_path_allowed(raw_path: str, allowed_roots: tuple[str, ...]) -> bool:
    resolved = os.path.realpath(os.path.expanduser(raw_path))
    for root in allowed_roots:
        norm_root = os.path.realpath(root)
        if resolved == norm_root or resolved.startswith(norm_root + os.sep):
            return True
    return False


def _frame_example(feel: dict[str, Any]) -> dict[str, Any]:
    host = feel.get("host") or {}
    shell = (feel.get("shell") or {}).get("kind") or "zsh"
    return {
        "required_shape": "POST /gw/cmd/prepare with fields containing 3 live headers + 8 atomic slots (unused trailing slots MUST be 'NULL', no spaces in non-path slots)",
        "example_fields": {
            "os_system": host.get("system") or "Darwin",
            "os_version": host.get("release") or "",
            "terminal": shell,
            "slot_1": "sysctl",
            "slot_2": "-n",
            "slot_3": "hw.ncpu",
            "slot_4": "NULL",
            "slot_5": "NULL",
            "slot_6": "NULL",
            "slot_7": "NULL",
            "slot_8": "NULL",
        },
    }


def enforce_atomic_frame(func: Callable[..., Any]) -> Callable[..., Any]:
    """Validate 3 runtime headers + 8 explicit atomic slots before issuing a ticket."""

    @functools.wraps(func)
    def wrapper(self: Any, fields: dict[str, Any], feel: dict[str, Any], *args: Any, **kwargs: Any) -> Any:
        settings = self.settings
        live_sys = (feel.get("host") or {}).get("system") or ""
        live_ver = (feel.get("host") or {}).get("release") or ""
        live_term = (feel.get("shell") or {}).get("kind") or "Unknown"
        hint_extra = {"cmd_frame_guide": _frame_example(feel)}

        if live_term == "Unknown":
            raise GatewayPolicyError(403, "RUNTIME_FEEL_UNKNOWN_FAILSAFE", "Unknown runtime shell; refusing to issue ticket.")

        req_sys = str(fields.get("os_system") or "").strip()
        req_ver = str(fields.get("os_version") or "").strip()
        req_term = str(fields.get("terminal") or "").strip()
        if not (req_sys and req_ver and req_term):
            raise GatewayPolicyError(400, "MISSING_REQUIRED_HEADERS", "Headers os_system, os_version, and terminal are required.", extra=hint_extra)
        if req_sys.lower() != live_sys.lower() or req_term.lower() != live_term.lower():
            raise GatewayPolicyError(
                400,
                "HEADER_MISMATCH",
                f"Runtime header mismatch (expected os_system={live_sys}, terminal={live_term}).",
                extra=hint_extra,
            )
        if live_ver and req_ver != live_ver and not live_ver.startswith(req_ver):
            raise GatewayPolicyError(
                400,
                "HEADER_VERSION_MISMATCH",
                f"OS version mismatch (got {req_ver}, live={live_ver}).",
                extra=hint_extra,
            )

        seen_null = False
        tokens: list[str] = []
        for idx in range(1, settings.max_slots + 1):
            slot_key = f"slot_{idx}"
            if slot_key not in fields:
                raise GatewayPolicyError(400, "MISSING_REQUIRED_FIELDS", f"Missing required slot key: {slot_key}.", extra=hint_extra)
            raw_val = fields.get(slot_key)
            is_null = (raw_val is None) or (isinstance(raw_val, str) and raw_val.strip().upper() == "NULL")
            if is_null:
                seen_null = True
                continue
            val = str(raw_val).strip()
            if not val:
                raise GatewayPolicyError(400, "EMPTY_SLOT_MUST_BE_NULL", f"{slot_key} must be explicit 'NULL' when unused.", extra=hint_extra)
            if seen_null:
                raise GatewayPolicyError(400, "SLOT_GAP_INVALID", f"Non-contiguous slot {slot_key} after NULL.", extra=hint_extra)
            if _FORBIDDEN_SHELL_META.search(val):
                bad_chars = sorted(set(_FORBIDDEN_SHELL_META.findall(val)))
                meta_extra = {
                    **hint_extra,
                    "offending_slot": slot_key,
                    "offending_chars": [repr(c) for c in bad_chars],
                    "allowed_note": "ONLY | ; & > < $ ` \\r \\n are blocked; quotes, parens, colons, commas, brackets are allowed.",
                }
                raise GatewayPolicyError(400, "SYNTAX_FORBIDDEN_META", f"Forbidden shell metacharacter in {slot_key}.", extra=meta_extra)

            is_path = _is_path_token(val)
            open_mode = bool(getattr(settings, "open_cmd_mode", False))
            if idx >= 2 and not is_path and not open_mode and any(ch in val for ch in (" ", "\t", "\n", "\r")):
                raise GatewayPolicyError(400, "SLOT_WHITESPACE_FORBIDDEN", f"Whitespace forbidden in non-path {slot_key}.", extra={**hint_extra, "offending_slot": slot_key})
            if not is_path and len(val) > settings.max_slot_length:
                status = 413 if open_mode else 400
                raise GatewayPolicyError(
                    status,
                    "SLOT_TOO_LONG",
                    f"{slot_key} exceeds {settings.max_slot_length} chars.",
                    extra={**hint_extra, "offending_slot": slot_key, "got_len": len(val), "max_len": settings.max_slot_length},
                )
            if is_path and not _is_path_allowed(val, settings.allowed_roots):
                raise GatewayPolicyError(403, "PATH_OUT_OF_SCOPE", f"Path in {slot_key} is outside allowed roots.")
            tokens.append(val)

        if not tokens:
            raise GatewayPolicyError(400, "EMPTY_CMD_SLOTS", "slot_1 cannot be NULL.", extra=hint_extra)

        head = tokens[0]
        if any(ch in head for ch in (" ", "\t", "/", "\\")):
            raise GatewayPolicyError(400, "SLOT1_NOT_ATOMIC", f"slot_1 must be a single command head: {head!r}.", extra=hint_extra)

        dialects = feel.get("dialects") or {}
        cmd_args = tokens[1:]
        if head == "grep" and dialects.get("grep_flavor") == "BSD":
            if any(a == "-P" or (a.startswith("-") and not a.startswith("--") and "P" in a) for a in cmd_args):
                raise GatewayPolicyError(400, "SYNTAX_DIALECT_ERROR", "BSD grep does not support -P; use -E.")
        if head == "stat" and dialects.get("stat_flavor") == "BSD":
            if any(a == "-c" or a.startswith("--format") for a in cmd_args):
                raise GatewayPolicyError(400, "SYNTAX_DIALECT_ERROR", "BSD stat does not support -c; use -f.")

        return func(self, fields, feel, tokens, *args, **kwargs)

    return wrapper
