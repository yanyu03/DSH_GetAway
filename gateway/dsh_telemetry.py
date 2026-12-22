#!/usr/bin/env python3
"""dsh_telemetry.py - DSH self-authored watchdog charter, heartbeat receiver, and structured serializer.

Grants DSH (user-space agent) explicit qualification to author read-only companion watchdogs
(monitoring its own drivers, Xcode artifacts, cron tasks, or WindowServer) that push periodic
heartbeats to the 8799 gateway.

The gateway validates, sanitizes, persists daily JSONL sequences, computes numeric metric
trends/deltas, and serializes everything into a structured Markdown research digest
(~/.dsh/gateway/telemetry/RESEARCH_DIGEST.md) for deep offline/online analysis.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

GW_DIR = Path(__file__).resolve().parent
TELEMETRY_DIR = GW_DIR / "telemetry"
REGISTRY_PATH = TELEMETRY_DIR / "registry.json"
DIGEST_PATH = TELEMETRY_DIR / "RESEARCH_DIGEST.md"
CHARTER_PATH = GW_DIR / "DSH_WATCHDOG_CHARTER.md"

ALLOWED_KINDS = ("driver_companion", "xcode_artifact", "cron_task", "ws_observer", "custom")
ALLOWED_STATUSES = ("ok", "warn", "degraded", "error")
RESERVED_ID_PREFIXES = ("gw-", "root", "system", "kernel", "admin")
ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,47}$")
SECRET_KEY_RE = re.compile(r"(token|secret|password|passwd|api[_-]?key|cookie|auth|credential)", re.I)

ALLOWED_SCRIPT_ROOTS = (
    os.path.realpath(os.environ.get("AEGIS_WORKSPACE_ROOT", os.path.expanduser("~/workspace"))),
    os.path.realpath(os.path.expanduser("~/.local")),
    os.path.realpath(os.environ.get("TMPDIR") or "/tmp"),
)

_LOCK = threading.Lock()
_SEQ = 0


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _today_jsonl() -> Path:
    return TELEMETRY_DIR / f"heartbeats_{datetime.now().strftime('%Y-%m-%d')}.jsonl"


def _ensure_dirs() -> None:
    TELEMETRY_DIR.mkdir(parents=True, exist_ok=True)


def _valid_watchdog_id(wid: str) -> tuple[bool, str]:
    if not wid or not ID_RE.match(wid):
        return False, "watchdog_id must match ^[a-z0-9][a-z0-9._-]{1,47}$"
    for pfx in RESERVED_ID_PREFIXES:
        if wid.startswith(pfx):
            return False, f"watchdog_id cannot use reserved gateway prefix '{pfx}'"
    return True, ""


def _valid_script_path(path: str) -> bool:
    if not path:
        return True
    rp = os.path.realpath(os.path.expanduser(path))
    return any(rp == root or rp.startswith(root + os.sep) for root in ALLOWED_SCRIPT_ROOTS)


def _sanitize_value(v: Any, depth: int = 0) -> Any:
    if depth > 3:
        return str(v)[:120]
    if v is None or isinstance(v, (bool, int, float)):
        return v
    if isinstance(v, str):
        return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", v)[:300]
    if isinstance(v, list):
        return [_sanitize_value(x, depth + 1) for x in v[:24]]
    if isinstance(v, dict):
        out = {}
        for idx, (k, val) in enumerate(v.items()):
            if idx >= 40:
                break
            ks = str(k)[:64]
            if SECRET_KEY_RE.search(ks):
                out[ks] = "[REDACTED]"
            else:
                out[ks] = _sanitize_value(val, depth + 1)
        return out
    return str(v)[:120]


def _flatten_numeric(d: dict[str, Any], prefix: str = "") -> dict[str, float]:
    nums: dict[str, float] = {}
    if not isinstance(d, dict):
        return nums
    for k, v in d.items():
        key = f"{prefix}.{k}" if prefix else str(k)
        if isinstance(v, bool):
            continue
        if isinstance(v, (int, float)):
            nums[key] = float(v)
        elif isinstance(v, dict):
            nums.update(_flatten_numeric(v, key))
    return nums


def _load_registry() -> dict[str, Any]:
    _ensure_dirs()
    if not REGISTRY_PATH.exists():
        return {"watchdogs": {}}
    try:
        data = json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("watchdogs"), dict):
            return data
    except Exception:
        pass
    return {"watchdogs": {}}


def _save_registry(reg: dict[str, Any]) -> None:
    _ensure_dirs()
    tmp = REGISTRY_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(reg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, REGISTRY_PATH)


def register_watchdog(req: dict[str, Any]) -> dict[str, Any]:
    req = req or {}
    wid = str(req.get("watchdog_id") or "").strip().lower()
    ok_id, err = _valid_watchdog_id(wid)
    if not ok_id:
        return {"ok": False, "exit_code": 400, "error": err}

    kind = str(req.get("kind") or "custom").strip().lower()
    if kind not in ALLOWED_KINDS:
        return {"ok": False, "exit_code": 400, "error": f"kind must be one of {list(ALLOWED_KINDS)}"}

    script_path = str(req.get("script_path") or "").strip()
    if script_path and not _valid_script_path(script_path):
        return {"ok": False, "exit_code": 403, "error": "script_path outside allowed DSH workspace (Anty / ~/.local / $TMPDIR)"}

    if req.get("read_only") is False:
        return {"ok": False, "exit_code": 403, "error": "DSH watchdogs must be read_only=true (observer only; cannot mutate system or kill processes)"}

    interval_s = max(5, min(86400, int(req.get("interval_s") or 60)))
    target = str(req.get("target") or "unspecified")[:160]
    owner = str(req.get("owner") or "dsh")[:48]
    desc = str(req.get("description") or "")[:300]

    with _LOCK:
        reg = _load_registry()
        prev = reg["watchdogs"].get(wid) or {}
        now_iso = _now_iso()
        entry = {
            "watchdog_id": wid,
            "kind": kind,
            "target": target,
            "owner": owner,
            "description": desc,
            "script_path": script_path or prev.get("script_path") or "",
            "interval_s": interval_s,
            "read_only": True,
            "registered_at": prev.get("registered_at") or now_iso,
            "updated_at": now_iso,
            "heartbeats_total": int(prev.get("heartbeats_total") or 0),
            "last_seen_epoch": float(prev.get("last_seen_epoch") or 0.0),
            "last_seen_iso": prev.get("last_seen_iso") or "",
            "last_status": prev.get("last_status") or "registered",
            "last_metrics": prev.get("last_metrics") or {},
        }
        reg["watchdogs"][wid] = entry
        _save_registry(reg)
        _rebuild_digest_locked(reg)

    return {
        "ok": True,
        "exit_code": 200,
        "qualified": True,
        "watchdog": entry,
        "heartbeat_endpoint": "POST http://127.0.0.1:8799/telemetry/heartbeat",
        "digest_endpoint": "GET http://127.0.0.1:8799/telemetry/digest",
    }


def record_heartbeat(req: dict[str, Any]) -> dict[str, Any]:
    global _SEQ
    req = req or {}
    wid = str(req.get("watchdog_id") or "").strip().lower()
    ok_id, err = _valid_watchdog_id(wid)
    if not ok_id:
        return {"ok": False, "exit_code": 400, "error": err}

    kind = str(req.get("kind") or "").strip().lower()
    status = str(req.get("status") or "ok").strip().lower()
    if status not in ALLOWED_STATUSES:
        return {"ok": False, "exit_code": 400, "error": f"status must be one of {list(ALLOWED_STATUSES)}"}

    metrics = _sanitize_value(req.get("metrics") or {})
    if not isinstance(metrics, dict):
        metrics = {"value": metrics}
    artifacts = _sanitize_value(req.get("artifacts") or [])
    if not isinstance(artifacts, list):
        artifacts = [artifacts]
    note = _sanitize_value(str(req.get("note") or ""))[:500]
    target = _sanitize_value(str(req.get("target") or ""))[:160]

    now_epoch = round(time.time(), 2)
    now_iso = _now_iso()

    with _LOCK:
        reg = _load_registry()
        entry = reg["watchdogs"].get(wid)
        if not entry:
            # Auto-qualify under read-only observer tier if not pre-registered
            auto_kind = kind if kind in ALLOWED_KINDS else "custom"
            entry = {
                "watchdog_id": wid,
                "kind": auto_kind,
                "target": target or "auto-registered",
                "owner": str(req.get("owner") or "dsh")[:48],
                "description": "",
                "script_path": "",
                "interval_s": max(5, min(86400, int(req.get("interval_s") or 60))),
                "read_only": True,
                "registered_at": now_iso,
                "updated_at": now_iso,
                "heartbeats_total": 0,
                "last_seen_epoch": 0.0,
                "last_seen_iso": "",
                "last_status": "registered",
                "last_metrics": {},
            }
            reg["watchdogs"][wid] = entry

        if kind in ALLOWED_KINDS:
            entry["kind"] = kind
        if target:
            entry["target"] = target

        # Compute numeric delta against previous heartbeat
        prev_nums = _flatten_numeric(entry.get("last_metrics") or {})
        curr_nums = _flatten_numeric(metrics)
        deltas = {}
        for k, v in curr_nums.items():
            if k in prev_nums:
                diff = round(v - prev_nums[k], 4)
                if diff != 0.0:
                    deltas[k] = diff

        _SEQ += 1
        record = {
            "seq": _SEQ,
            "gw_ts": now_iso,
            "epoch": now_epoch,
            "watchdog_id": wid,
            "kind": entry["kind"],
            "target": entry["target"],
            "status": status,
            "metrics": metrics,
            "deltas": deltas,
            "artifacts": artifacts,
            "note": note,
        }

        _ensure_dirs()
        hb_file = _today_jsonl()
        with open(hb_file, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")

        entry["heartbeats_total"] = int(entry.get("heartbeats_total") or 0) + 1
        entry["last_seen_epoch"] = now_epoch
        entry["last_seen_iso"] = now_iso
        entry["last_status"] = status
        entry["last_metrics"] = metrics
        entry["updated_at"] = now_iso
        _save_registry(reg)
        digest_info = _rebuild_digest_locked(reg)

    return {
        "ok": True,
        "exit_code": 200,
        "seq": record["seq"],
        "watchdog_id": wid,
        "status": status,
        "deltas": deltas,
        "jsonl_path": str(hb_file),
        "digest_path": str(DIGEST_PATH),
        "digest_bytes": digest_info["bytes"],
    }


def _load_recent_heartbeats(max_days: int = 3, max_rows: int = 2000) -> list[dict[str, Any]]:
    _ensure_dirs()
    files = sorted(TELEMETRY_DIR.glob("heartbeats_*.jsonl"))[-max_days:]
    rows: list[dict[str, Any]] = []
    for p in files:
        try:
            for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.strip():
                    rows.append(json.loads(line))
        except Exception:
            continue
    return rows[-max_rows:]


def _rebuild_digest_locked(reg: dict[str, Any]) -> dict[str, Any]:
    """Serialize all DSH watchdog registrations + heartbeats into a structured Markdown research report."""
    now_epoch = time.time()
    now_iso = _now_iso()
    rows = _load_recent_heartbeats()
    by_wid: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        by_wid[str(r.get("watchdog_id") or "unknown")].append(r)

    watchdogs = reg.get("watchdogs") or {}
    lines = [
        "# DSH 自研看门狗遥测研究摘要（Structured Research Digest）",
        "",
        f"- **更新时间**：`{now_iso}`",
        f"- **已登记看门狗数**：`{len(watchdogs)}` | **近3日样本总计**：`{len(rows)}` 条",
        f"- **数据目录**：`{TELEMETRY_DIR}`",
        "",
        "## 1. 看门狗总览（存活与健康度）",
        "",
        "| Watchdog ID | 类型 | 监控目标 | 状态 | 活跃度 | 累计心跳 | 周期 | 最后上报 |",
        "|---|---|---|---|---|---:|---:|---|",
    ]

    for wid in sorted(watchdogs.keys()):
        w = watchdogs[wid]
        last_ep = float(w.get("last_seen_epoch") or 0.0)
        interval_s = int(w.get("interval_s") or 60)
        if last_ep <= 0:
            liveness = "WAITING"
        else:
            age = now_epoch - last_ep
            liveness = f"ALIVE ({int(age)}s ago)" if age <= max(interval_s * 3, 180) else f"STALE ({int(age)}s ago)"
        lines.append(
            f"| `{wid}` | `{w.get('kind')}` | {w.get('target') or '-'} | "
            f"`{w.get('last_status')}` | {liveness} | {w.get('heartbeats_total', 0)} | "
            f"{interval_s}s | {w.get('last_seen_iso') or '-'} |"
        )

    lines.append("")
    lines.append("## 2. 序列化指标统计与研究依据")
    lines.append("")

    for wid in sorted(watchdogs.keys()):
        w = watchdogs[wid]
        wrows = by_wid.get(wid) or []
        lines.append(f"### `{wid}`（`{w.get('kind')}` → {w.get('target') or '-'}）")
        if w.get("script_path"):
            lines.append(f"- 脚本路径：`{w['script_path']}`（只读观测）")
        if not wrows:
            lines.append("- 尚无心跳样本。")
            lines.append("")
            continue

        status_counts: dict[str, int] = defaultdict(int)
        num_series: dict[str, list[float]] = defaultdict(list)
        latest_artifacts = []
        alerts = []
        for r in wrows:
            st = str(r.get("status") or "ok")
            status_counts[st] += 1
            for k, v in _flatten_numeric(r.get("metrics") or {}).items():
                num_series[k].append(v)
            if r.get("artifacts"):
                latest_artifacts = r["artifacts"]
            if st in ("warn", "degraded", "error"):
                alerts.append(r)

        sc_str = ", ".join(f"{k}={v}" for k, v in sorted(status_counts.items()))
        lines.append(f"- 样本数：`{len(wrows)}`（{sc_str}）")
        if num_series:
            lines.append("")
            lines.append("| 指标字段 | 最新值 | 均值 | 最小 | 最大 | 样本数 |")
            lines.append("|---|---:|---:|---:|---:|---:|")
            for k in sorted(num_series.keys()):
                vals = num_series[k]
                lines.append(
                    f"| `{k}` | {vals[-1]:.3g} | {sum(vals)/len(vals):.3g} | "
                    f"{min(vals):.3g} | {max(vals):.3g} | {len(vals)} |"
                )
        if latest_artifacts:
            lines.append("")
            lines.append(f"- 最新观测产物：`{json.dumps(latest_artifacts, ensure_ascii=False)[:400]}`")
        if alerts:
            lines.append("")
            lines.append("- 最近告警/异常事件（最多保留 5 条）：")
            for a in alerts[-5:]:
                lines.append(
                    f"  - `{a.get('gw_ts')}` [`{a.get('status')}`] note={a.get('note') or '-'} "
                    f"metrics=`{json.dumps(a.get('metrics') or {}, ensure_ascii=False)[:220]}`"
                )
        lines.append("")

    md_text = "\n".join(lines).rstrip() + "\n"
    _ensure_dirs()
    tmp = DIGEST_PATH.with_suffix(".tmp")
    tmp.write_text(md_text, encoding="utf-8")
    os.replace(tmp, DIGEST_PATH)
    return {"bytes": len(md_text.encode("utf-8")), "text": md_text}


def telemetry_status() -> dict[str, Any]:
    with _LOCK:
        reg = _load_registry()
        now_epoch = time.time()
        items = []
        for wid, w in sorted((reg.get("watchdogs") or {}).items()):
            last_ep = float(w.get("last_seen_epoch") or 0.0)
            interval_s = int(w.get("interval_s") or 60)
            age_s = round(now_epoch - last_ep, 1) if last_ep > 0 else None
            alive = (age_s is not None) and (age_s <= max(interval_s * 3, 180))
            items.append({
                "watchdog_id": wid,
                "kind": w.get("kind"),
                "target": w.get("target"),
                "owner": w.get("owner"),
                "interval_s": interval_s,
                "read_only": True,
                "alive": alive,
                "age_s": age_s,
                "last_status": w.get("last_status"),
                "heartbeats_total": w.get("heartbeats_total", 0),
                "last_seen_iso": w.get("last_seen_iso"),
            })
        return {
            "ok": True,
            "charter_path": str(CHARTER_PATH),
            "digest_path": str(DIGEST_PATH),
            "count": len(items),
            "watchdogs": items,
        }


def get_digest(as_json: bool = False) -> dict[str, Any]:
    with _LOCK:
        reg = _load_registry()
        info = _rebuild_digest_locked(reg)
        if as_json:
            return {
                "ok": True,
                "digest_path": str(DIGEST_PATH),
                "bytes": info["bytes"],
                "markdown": info["text"],
            }
        return {"ok": True, "markdown": info["text"]}
