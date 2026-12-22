#!/usr/bin/env python3
"""auto_relief.py - Automated Forward Pressure-Relief Engine for 8799 DSH Gateway.

Upgrades passive text reminders into automated 3-tier forward pressure relief:
  - Tier 1 (>=250K / >=320K): Dynamically tightens ONLY the latest tool_result spill cap
    (6KB at 250K, 3KB at 320K) -> slows context growth while preserving 100% KV Cache prefix.
  - Tier 2 (>=460K or manual POST /pressure/checkpoint): Automatically writes a Four-Pillar
    CHECKPOINT.md into ~/WorkBuddy/Cache/YYYY-MM/DD/HHmm/<conv>/CHECKPOINT.md and updates
    ~/WorkBuddy/Cache/INDEX.md, then injects a crisp structured pointer so the model doesn't
    waste tokens manually drafting checkpoints.
  - Tier 3 (>=500K redline): Auto-saves final HANDOFF checkpoint + macOS notification.
"""
import hashlib
import json
import os
import subprocess
import threading
import time

GW_DIR = os.path.dirname(os.path.abspath(__file__))
CACHE_ROOT = os.path.expanduser(os.environ.get("OC_WORKBUDDY_CACHE", "~/WorkBuddy/Cache"))
SPILL_DIR = os.path.join(GW_DIR, "tool-spill")
RELIEF_LOG = os.path.join(GW_DIR, "auto-relief.jsonl")

AUTO_RELIEF_ENABLED = os.environ.get("OC_AUTO_RELIEF", "1").strip().lower() not in ("0", "false", "no", "off")
SPILL_250K_BYTES = int(os.environ.get("OC_RELIEF_SPILL_250K", "6144"))
SPILL_320K_BYTES = int(os.environ.get("OC_RELIEF_SPILL_320K", "3072"))

_LOCK = threading.Lock()
_CHECKPOINTED = {}  # conv_key -> {"tier": str, "path": str, "ts": float}
_STATS = {
    "auto_spills": 0,
    "auto_checkpoints": 0,
    "manual_checkpoints": 0,
    "last_checkpoint_path": "",
    "last_event_ts": 0.0,
}


def _append_log(ev: dict):
    try:
        ev["ts"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        with open(RELIEF_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(ev, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _extract_recent_context(req: dict, protocol: str) -> dict:
    """Extract concise goal, recent user messages, and recent tool names from current request."""
    msgs = req.get("messages") if protocol != "responses" else req.get("input")
    if not isinstance(msgs, list):
        return {"first_user": "", "recent_users": [], "recent_tools": [], "msg_count": 0}

    users = []
    tools = []
    for m in msgs:
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        if role == "user":
            c = m.get("content")
            if isinstance(c, str) and c.strip():
                users.append(c.strip()[:220])
            elif isinstance(c, list):
                txts = [str(b.get("text") or "").strip() for b in c if isinstance(b, dict) and b.get("type") == "text"]
                joined = " ".join(t for t in txts if t)
                if joined:
                    users.append(joined[:220])
        elif role == "assistant":
            if isinstance(m.get("tool_calls"), list):
                for tc in m["tool_calls"]:
                    fn = (tc.get("function") or {}) if isinstance(tc, dict) else {}
                    if fn.get("name"):
                        tools.append(str(fn["name"]))
            elif isinstance(m.get("content"), list):
                for b in m["content"]:
                    if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("name"):
                        tools.append(str(b["name"]))

    return {
        "first_user": users[0] if users else "",
        "recent_users": users[-3:],
        "recent_tools": tools[-12:],
        "msg_count": len(msgs),
    }


def _latest_tool_ref(req: dict, protocol: str):
    if protocol == "anthropic":
        msgs = req.get("messages")
        if isinstance(msgs, list) and msgs:
            last = msgs[-1]
            if isinstance(last, dict) and last.get("role") == "user" and isinstance(last.get("content"), list):
                for blk in reversed(last["content"]):
                    if isinstance(blk, dict) and blk.get("type") == "tool_result":
                        return ("anthropic", blk)
        return None
    if protocol == "responses":
        inp = req.get("input")
        if isinstance(inp, list) and inp:
            last = inp[-1]
            if isinstance(last, dict) and last.get("type") == "function_call_output":
                return ("responses", last)
        return None
    msgs = req.get("messages")
    if isinstance(msgs, list) and msgs:
        last = msgs[-1]
        if isinstance(last, dict) and last.get("role") == "tool":
            return ("openai", last)
    return None


def _spill_latest_tool_if_needed(req: dict, protocol: str, ck: str, limit_bytes: int) -> tuple[bool, str]:
    ref = _latest_tool_ref(req, protocol)
    if ref is None:
        return False, ""
    kind, obj = ref
    if kind == "openai":
        txt = obj.get("content") if isinstance(obj.get("content"), str) else ""
    elif kind == "responses":
        txt = obj.get("output") if isinstance(obj.get("output"), str) else ""
    else:
        c = obj.get("content")
        if isinstance(c, str):
            txt = c
        elif isinstance(c, list):
            txt = "\n".join(str(x.get("text") or "") for x in c if isinstance(x, dict))
        else:
            txt = ""

    if not txt or len(txt.encode("utf-8", "ignore")) <= limit_bytes or "[AUTO-RELIEF-SPILL]" in txt:
        return False, ""

    try:
        os.makedirs(SPILL_DIR, exist_ok=True)
        h = hashlib.sha1(f"{ck}:{time.time()}:{len(txt)}".encode()).hexdigest()[:10]
        sp = os.path.join(SPILL_DIR, f"relief_{ck}_{h}.log")
        with open(sp, "w", encoding="utf-8") as f:
            f.write(txt)
    except Exception:
        sp = "(spill write failed)"

    head_n = max(400, int(limit_bytes * 0.35))
    tail_n = max(800, int(limit_bytes * 0.55))
    folded = (
        f"{txt[:head_n]}\n\n"
        f"[AUTO-RELIEF-SPILL] 前向泄压已折叠最新工具输出 (原长={len(txt)}字符, 上限={limit_bytes}B, 完整落盘={sp})\n\n"
        f"{txt[-tail_n:]}"
    )
    if kind == "openai":
        obj["content"] = folded
    elif kind == "responses":
        obj["output"] = folded
    else:
        if isinstance(obj.get("content"), str) or obj.get("content") is None:
            obj["content"] = folded
        else:
            obj["content"] = [{"type": "text", "text": folded}]
    return True, sp


def write_checkpoint(conv_key: str, tier: str, tokens: int, slope: float,
                     ctx_summary: dict, manual: bool = False) -> str:
    """Write a Four-Pillar CHECKPOINT.md and append an entry to ~/WorkBuddy/Cache/INDEX.md."""
    now = time.localtime()
    rel_dir = os.path.join(
        time.strftime("%Y-%m", now),
        time.strftime("%d", now),
        time.strftime("%H%M", now),
        f"gw-{conv_key}",
    )
    full_dir = os.path.join(CACHE_ROOT, rel_dir)
    os.makedirs(full_dir, exist_ok=True)
    cp_path = os.path.join(full_dir, "CHECKPOINT.md")
    index_path = os.path.join(CACHE_ROOT, "INDEX.md")

    ts_str = time.strftime("%Y-%m-%d %H:%M:%S", now)
    first_u = ctx_summary.get("first_user") or "(从网关遥测自动生成，无首条用户正文)"
    recent_u = ctx_summary.get("recent_users") or []
    recent_t = ctx_summary.get("recent_tools") or []

    md = (
        f"# 四柱检查点（网关前向泄压自动落盘）\n\n"
        f"- **生成时间**：{ts_str}\n"
        f"- **会话标识**：`{conv_key}` | **触发档位**：`{tier}` ({'manual' if manual else 'auto'})\n"
        f"- **当前水位**：`{tokens:,}` tokens ({tokens / 10000.0:.2f}% of 1M) | **EWM 增速**：`{slope:.0f}` tok/step\n\n"
        f"## 1. 目标与硬约束\n"
        f"- 初始目标摘要：{first_u}\n"
        f"- 硬约束：保留未提交改动、遵守 macOS/zsh BSD 规范、严禁私改 `/System/` 与 EFI。\n\n"
        f"## 2. 当前断点\n"
        f"- 最近用户指令：\n"
        + ("\n".join(f"  - {u}" for u in recent_u) if recent_u else "  - (无)") + "\n\n"
        f"## 3. 执行坐标\n"
        f"- 消息条数：`{ctx_summary.get('msg_count', 0)}`\n"
        f"- 最近调用工具：`{', '.join(recent_t) if recent_t else '(无)'}`\n\n"
        f"## 4. 下一条可执行判定（新窗接力口令）\n"
        f"- 新开窗口首句直接引用本文件：`请先读取 {cp_path} 恢复上下文，从第 2 节断点继续执行并验证真值。`\n"
    )
    with open(cp_path, "w", encoding="utf-8") as f:
        f.write(md)

    # Update INDEX.md (append-only, safe)
    if not os.path.exists(index_path):
        with open(index_path, "w", encoding="utf-8") as f:
            f.write("# WorkBuddy Cache Index\n\n| 时间 | 会话 | 档位 | 水位 | 检查点路径 |\n|---|---|---|---|---|\n")
    with open(index_path, "a", encoding="utf-8") as f:
        f.write(f"| {ts_str} | `{conv_key}` | `{tier}` | `{tokens/1000.0:.1f}K` | `{cp_path}` |\n")

    with _LOCK:
        _CHECKPOINTED[conv_key] = {"tier": tier, "path": cp_path, "ts": time.time()}
        if manual:
            _STATS["manual_checkpoints"] += 1
        else:
            _STATS["auto_checkpoints"] += 1
        _STATS["last_checkpoint_path"] = cp_path
        _STATS["last_event_ts"] = time.time()

    _append_log({"event": "checkpoint", "conv_key": conv_key, "tier": tier, "tokens": tokens, "path": cp_path, "manual": manual})

    if not manual and tier in ("460k", "500k"):
        try:
            subprocess.Popen(
                ["osascript", "-e", f'display notification "会话 {conv_key} 已达 {tokens//1000}K，四柱检查点已自动落盘" with title "8799 网关自动泄压"'],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except Exception:
            pass
    return cp_path


def apply_auto_relief(req: dict, protocol: str, conv: str, pressure_tokens: int,
                      slope: float = 0.0, relief_tier: str = None) -> dict:
    """Run automated forward pressure relief on a live request. Fail-open, zero KV-Cache prefix mutation."""
    if not AUTO_RELIEF_ENABLED:
        return {"auto_relief_enabled": False}

    ck = str(conv or "default")[-8:]
    spilled = False
    spill_path = ""
    cp_path = ""

    # Tier 1: Progressive latest-only tool_result spill tightening (>=250K -> 6KB, >=320K -> 3KB)
    if pressure_tokens >= 320000:
        spilled, spill_path = _spill_latest_tool_if_needed(req, protocol, ck, SPILL_320K_BYTES)
    elif pressure_tokens >= 250000:
        spilled, spill_path = _spill_latest_tool_if_needed(req, protocol, ck, SPILL_250K_BYTES)

    if spilled:
        with _LOCK:
            _STATS["auto_spills"] += 1
            _STATS["last_event_ts"] = time.time()
        _append_log({"event": "auto_spill", "conv_key": ck, "tokens": pressure_tokens, "spill_path": spill_path})

    # Tier 2 & 3: Automated Four-Pillar CHECKPOINT.md at 460K and 500K (once per tier per session)
    if relief_tier in ("460k", "500k"):
        with _LOCK:
            prev = _CHECKPOINTED.get(ck)
        if not prev or prev.get("tier") != relief_tier:
            summary = _extract_recent_context(req, protocol)
            cp_path = write_checkpoint(ck, relief_tier, pressure_tokens, slope, summary, manual=False)

    return {
        "auto_relief_enabled": True,
        "auto_spilled": spilled,
        "auto_spill_path": spill_path,
        "auto_checkpoint_path": cp_path,
    }


def auto_relief_snapshot() -> dict:
    with _LOCK:
        st = dict(_STATS)
        cps = dict(_CHECKPOINTED)
    return {
        "enabled": AUTO_RELIEF_ENABLED,
        "cache_root": CACHE_ROOT,
        "spill_caps": {"250k_bytes": SPILL_250K_BYTES, "320k_bytes": SPILL_320K_BYTES},
        "stats": st,
        "recent_checkpoints": cps,
    }
