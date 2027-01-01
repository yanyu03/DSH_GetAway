"""On-Demand Progressive Rule Dispatch (L1/L2) for Aegis FastAPI Gateway.

Allows agents and clients to pull ONLY the minimal rule cards needed for the
current task (preserving 96%+ KV-Cache prefix stability) and optionally report
cybernetic discomfort telemetry back to the gateway.
"""
from __future__ import annotations

import json
import os
import threading
import time
from typing import Any


RULE_PACKS: dict[str, dict[str, Any]] = {
    "core.http_signals": {
        "id": "core.http_signals",
        "title": "HTTP Status Code Cybernetic Control Bus",
        "approx_tokens": 95,
        "keywords": ("http", "signal", "error", "status", "code", "retry", "control", "规则", "信号"),
        "card": {
            "200": "OK — proceed; clean streaks expand PostLifeSpan concurrency quota.",
            "400": "Bad Request — check offending_slot / offending_chars / cmd_frame_guide and fix syntax.",
            "401": "Unauthorized — ticket missing or expired; re-prepare a fresh ticket.",
            "403": "Forbidden — hard safety boundary (high-risk cmd like rm/sudo/kill or path escape); quota halved, switch approach.",
            "404": "Not Found — binary or resource missing on this host; switch to an installed OS tool.",
            "409": "Conflict — phase/state mismatch; resync to current task.",
            "413": "Payload Too Large — slot exceeds max_len; shorten argument or split into steps.",
            "422": "Unprocessable Entity — ticket replay or non-zero command exit (inspect stdout/stderr).",
            "429": "Too Many Requests — PostLifeSpan rate/concurrency throttle; slow down and retry.",
        },
    },
    "cmd.frame_8slot": {
        "id": "cmd.frame_8slot",
        "title": "Two-Stage 3-Header + 8-Slot Atomic Command Frame",
        "approx_tokens": 110,
        "keywords": ("cmd", "frame", "slot", "prepare", "send", "ticket", "command", "命令", "帧"),
        "card": {
            "stage_1": "POST /gw/cmd/prepare with fields: os_system, os_version, terminal (from /gw/feel), plus slot_1..slot_8.",
            "padding": "Unused trailing slots MUST be explicit string 'NULL'; no non-NULL slot after 'NULL'.",
            "stage_2": "POST /gw/cmd/send with header X-GW-Ticket: <ticket> and empty JSON body {}. Never pass raw cmd/argv.",
            "shell_false": "Executed with shell=False; shell metacharacters (| ; & > < $ ` \\n) are blocked — split multi-step pipelines into separate frames.",
        },
    },
    "cmd.open_nondestructive": {
        "id": "cmd.open_nondestructive",
        "title": "Open Non-Destructive Command Sandbox Policy",
        "approx_tokens": 90,
        "keywords": ("open", "sandbox", "nondestructive", "unix", "linux", "tool", "任意", "开放", "高危"),
        "card": {
            "posture": "No static command whitelist — any installed non-destructive terminal tool is permitted (awk, sed, grep, jq, sqlite3, tar, sha256sum, git, base64, diff, stat, find, wc, sort, uniq, cut, tr, ls, cat, head, tail, free, df, uptime, ss, ps, etc.).",
            "blocked_403": "High-risk destructive/privilege/shell-wrapper binaries are hard-blocked (rm, rmdir, shred, dd, mkfs, shutdown, reboot, kill, sudo, su, chmod, chown, mv, ln, sh, bash, zsh, iptables, apt, dpkg).",
            "path_scope": "File paths must stay inside allowed sandbox roots; parent traversal (..) is blocked with 403.",
        },
    },
    "lifecycle.post_lifespan": {
        "id": "lifecycle.post_lifespan",
        "title": "PostLifeSpan Slow-Start & Lease Lifecycle",
        "approx_tokens": 75,
        "keywords": ("lifespan", "quota", "concurrency", "slow", "rate", "limit", "并发", "限流"),
        "card": {
            "slow_start": "Sessions start at initial concurrency quota (default 2) and expand (+2 per 2 clean completions) up to host cap.",
            "penalty": "403 safety violations immediately halve granted concurrency quota.",
            "ttl": "Each prepared ticket is single-use HMAC-signed with 30s TTL; expired=401, replay=422.",
        },
    },
    "ops.linux_vps": {
        "id": "ops.linux_vps",
        "title": "Linux VPS SRE & Diagnostic Idioms",
        "approx_tokens": 80,
        "keywords": ("vps", "linux", "ubuntu", "sre", "ops", "systemd", "db", "sqlite", "运维", "诊断"),
        "card": {
            "dialect": "GNU coreutils on Linux: stat -c %s, base64 -d, sha256sum, free -m, df -h, ss -tlnp, uptime.",
            "readonly_sys": "systemctl allows status/is-active/list-units; ip forbids add/del/set/flush.",
            "tip": "When an expression hits 400 DISALLOWED_CHARS, use simpler native flags or split into two frames.",
        },
    },
    "flow.anty_v2": {
        "id": "flow.anty_v2",
        "title": "Anty v2.2 Opt-In Anti-Thunder-Think Engineering Flow",
        "approx_tokens": 160,
        "keywords": ("anty", "flow", "coding", "thunder", "think", "engineering", "工程", "心流", "防雷霆"),
        "card": {
            "one_file_per_turn": "Deliver multi-module work strictly one file per turn (data -> API -> UI/CLI -> tests). Never rehearse full multi-file source in thinking; emit code once thinking approaches ~800 chars.",
            "compact_code": "Keep code and tests concise and tightly scoped to requirements; zero boilerplate or narration.",
            "direct_fix": "Patch target files directly on syntax/test errors; never create throwaway check_*/fix_* helper scripts.",
            "one_shot_verify": "Run atomic verification with full target paths (e.g. `python3 -m pytest -q <path>`, `node --check <path>`, no `-c` or pipes); self-heal in 1 step from HTTP 4xx fault pointers.",
        },
    },
}


class RuleDispatchService:
    """Thread-safe on-demand rule card dispatcher + discomfort telemetry collector.

    Supports external JSON rule cards dropped into `rules_dir` (AEGIS_RULES_DIR)
    so rules are never locked to hardcoded constants.
    """

    def __init__(self, rules_dir: str = "", ledger: Any = None) -> None:
        self._rules_dir = rules_dir.strip()
        self.ledger = ledger
        self._lock = threading.Lock()
        self._stats = {
            "requests_total": 0,
            "packs_dispatched": 0,
            "discomfort_reports": 0,
        }
        self._recent_discomforts: list[dict[str, Any]] = []

    def _effective_packs(self) -> dict[str, dict[str, Any]]:
        merged = dict(RULE_PACKS)
        if self._rules_dir and os.path.isdir(self._rules_dir):
            try:
                for fname in sorted(os.listdir(self._rules_dir)):
                    if not fname.endswith(".json"):
                        continue
                    fpath = os.path.join(self._rules_dir, fname)
                    with open(fpath, "r", encoding="utf-8") as f:
                        data = json.load(f)
                    if isinstance(data, dict) and data.get("id") and isinstance(data.get("card"), dict):
                        pid = str(data["id"])
                        merged[pid] = {
                            "id": pid,
                            "title": str(data.get("title") or pid),
                            "approx_tokens": int(data.get("approx_tokens") or 80),
                            "keywords": tuple(str(k).lower() for k in (data.get("keywords") or ())),
                            "card": data["card"],
                        }
            except Exception:
                pass
        return merged

    def catalog(self, open_cmd_mode: bool = False) -> dict[str, Any]:
        packs = self._effective_packs()
        items = []
        for pack in packs.values():
            items.append(
                {
                    "id": pack["id"],
                    "title": pack["title"],
                    "approx_tokens": pack["approx_tokens"],
                }
            )
        return {
            "ok": True,
            "schema": "aegis.rules.catalog.v1",
            "open_cmd_mode": open_cmd_mode,
            "external_rules_dir": bool(self._rules_dir),
            "packs": items,
            "request_endpoint": "POST /gw/rules/request",
        }

    def request_rules(
        self,
        *,
        packs: list[str] | None = None,
        intent: str = "",
        session_id: str = "default",
        discomfort: str = "",
        feel: dict[str, Any] | None = None,
        open_cmd_mode: bool = False,
    ) -> dict[str, Any]:
        registry = self._effective_packs()
        selected_ids: list[str] = []
        unknown_ids: list[str] = []

        if packs:
            for pid in packs:
                key = str(pid).strip()
                if key in registry:
                    if key not in selected_ids:
                        selected_ids.append(key)
                elif key:
                    unknown_ids.append(key)

        if intent and not selected_ids:
            low = intent.lower()
            for pid, pack in registry.items():
                if any(kw in low for kw in pack["keywords"]):
                    selected_ids.append(pid)

        if not selected_ids:
            # Minimal default starter bundle
            selected_ids = ["core.http_signals", "cmd.frame_8slot"]
            if open_cmd_mode:
                selected_ids.append("cmd.open_nondestructive")

        cards = [
            {
                "id": registry[pid]["id"],
                "title": registry[pid]["title"],
                "approx_tokens": registry[pid]["approx_tokens"],
                "rules": registry[pid]["card"],
            }
            for pid in selected_ids
        ]

        disc_clean = discomfort.strip()
        with self._lock:
            self._stats["requests_total"] += 1
            self._stats["packs_dispatched"] += len(cards)
            if disc_clean and disc_clean.lower() not in ("无", "none", "ok"):
                self._stats["discomfort_reports"] += 1
                self._recent_discomforts.append(
                    {
                        "ts": round(time.time(), 1),
                        "session_id": session_id,
                        "discomfort": disc_clean[:240],
                    }
                )
                if len(self._recent_discomforts) > 30:
                    self._recent_discomforts = self._recent_discomforts[-30:]

        live_headers = {}
        if feel:
            host = feel.get("host") or {}
            shell = feel.get("shell") or {}
            live_headers = {
                "os_system": host.get("system") or "",
                "os_version": host.get("release") or "",
                "terminal": shell.get("kind") or "",
            }

        if self.ledger is not None:
            tenant = session_id.split(":", 1)[0] if ":" in session_id else "local"
            for card in cards:
                self.ledger.record_rule(tenant=tenant, rule_id=card["id"], approx_tokens=card["approx_tokens"])

        return {
            "ok": True,
            "schema": "aegis.rules.dispatch.v1",
            "session_id": session_id,
            "open_cmd_mode": open_cmd_mode,
            "live_headers": live_headers,
            "dispatched_count": len(cards),
            "approx_tokens_total": sum(c["approx_tokens"] for c in cards),
            "unknown_packs": unknown_ids,
            "cards": cards,
        }

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                **self._stats,
                "recent_discomforts": list(self._recent_discomforts[-5:]),
            }
