#!/usr/bin/env python3
"""DSH 云端网关：127.0.0.1:8799 -> https://opencode.ai/inference/go/v1

与小千问网关（dsh-gateway.py，8788 -> 127.0.0.1:8099）**物理隔离**：
  - 独立文件、独立进程、独立端口、独立账本
  - 不碰 strata 的 /tokenize、KV 缓存、思考地板、AUTO_COMPACT、预算救援
  - 上游是 HTTPS + Bearer + 可选 x-opencode-session

功能（刻意做薄）：
  1. 透传 OpenAI-compatible /v1/chat/completions（流式与非流式）
  2. 统一记账：Usage\\cloud\\receipts_YYYY-MM-DD.jsonl（字段对齐本地网关）
  3. 模型名剥前缀（cloud/xxx -> xxx），DSH 侧可读性
  4. 可选日预算护栏（OC_DAILY_USD，默认关闭 -> 超限返回 429）
  5. 可选规则注入（OC_INJECT=1，默认关闭，维持隔离语义）

用法：
  python dsh-gateway-cloud.py            # 端口 8799
  OC_DAILY_USD=3 python dsh-gateway-cloud.py

key 来源（按序）：环境变量 OPENCODE_GO_API_KEY -> ~/.dsh/.credentials.yaml 同名键
"""
import hashlib
import http.client
import json
import os
import re
import socket
import sys
import threading
import time
import uuid
from datetime import datetime, timezone, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

# ── 启动配置 ──────────────────────────────────────────────────────────────
# WMI 创建进程时不继承调用者的环境变量，因此配置优先从 cloud-gw.env 读取
# （KEY=VALUE 每行一条），再用进程环境变量覆盖同名项。
# --env <path> 可指定别的配置文件（多实例测试用）。
_HERE_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERE_DIR not in sys.path:
    sys.path.insert(0, _HERE_DIR)
import onlyoffice_routes as _oo_routes
import academic_routes as _awe_routes
import macro_controller as _macro_ctrl
import gw_tools as _gw_tools
import gw_watchdog as _gw_wd
import dsh_telemetry as _dsh_tel
import session_recorder as _sess_rec
import auto_relief as _auto_relief
_ENV_FILE = os.path.join(_HERE_DIR, "cloud-gw.env")
for _i, _a in enumerate(sys.argv):
    if _a == "--env" and _i + 1 < len(sys.argv):
        _ENV_FILE = os.path.abspath(sys.argv[_i + 1])
if os.path.exists(_ENV_FILE):
    try:
        for _line in open(_ENV_FILE, encoding="utf-8"):
            _line = _line.strip()
            if not _line or _line.startswith("#") or "=" not in _line:
                continue
            _k, _v = _line.split("=", 1)
            _k = _k.strip()
            _v = _v.strip().strip('"').strip("'")
            if _k and _k not in os.environ:
                os.environ[_k] = _v
    except Exception as _e:
        print(f"[cloud] env file load failed: {_e}", flush=True)

LISTEN = ("127.0.0.1", int(os.environ.get("OC_PORT", "8799")))
UPSTREAM_HOST = os.environ.get("OC_UPSTREAM_HOST", "opencode.ai")
UPSTREAM_PREFIX = os.environ.get("OC_UPSTREAM_PREFIX", "/inference/go/v1")
UPSTREAM_SECURE = os.environ.get("OC_UPSTREAM_SECURE", "1") != "0"
KEY_ENV = os.environ.get("OC_KEY_ENV", "OPENCODE_GO_API_KEY")
DEFAULT_MODEL = os.environ.get("OC_DEFAULT_MODEL", "deepseek-v4.1-flash")
INJECT = os.environ.get("OC_INJECT", "0").strip().lower() in ("1", "true", "on", "yes")
NEED_USAGE = os.environ.get("OC_STREAM_USAGE", "1").strip().lower() in ("1", "true", "on", "yes")
DAILY_USD = float(os.environ.get("OC_DAILY_USD", "0") or 0)
TIMEOUT = float(os.environ.get("OC_TIMEOUT", "600"))
MARK = "<!--AEGIS-GW-RULES-->"
NUDGE_MARK = "[AegisContext 止挖提醒]"
RELIEF_MARK = "[AegisContext 主动泄压]"
READONLY_WARN_STEPS = int(os.environ.get("OC_READONLY_WARN_STEPS", "6") or 6)
PRESSURE_RELIEF = os.environ.get("OC_PRESSURE_RELIEF", "1").strip().lower() in ("1", "true", "on", "yes")
PRESSURE_IDLE_TOK = int(os.environ.get("OC_PRESSURE_IDLE_TOK", "200000") or 200000)
PRESSURE_IDLE_SEC = int(os.environ.get("OC_PRESSURE_IDLE_SEC", "300") or 300)
PRESSURE_250K = int(os.environ.get("OC_PRESSURE_250K", "250000") or 250000)
PRESSURE_320K = int(os.environ.get("OC_PRESSURE_320K", "320000") or 320000)
PRESSURE_460K = int(os.environ.get("OC_PRESSURE_460K", "460000") or 460000)
PRESSURE_500K = int(os.environ.get("OC_PRESSURE_500K", "500000") or 500000)
PRESSURE_GRACE_500 = int(os.environ.get("OC_PRESSURE_GRACE_500", "2") or 2)
PRESSURE_EWM_ALPHA = 0.3
MAX_BODY_BYTES = int(os.environ.get("OC_MAX_BODY_BYTES", str(50 * 1024 * 1024)) or (50 * 1024 * 1024))
DEBUG_PREFIX = os.environ.get("OC_DEBUG_PREFIX", "1").strip().lower() in ("1", "true", "on", "yes")
DS_OFFICIAL_HOST = os.environ.get("OC_DS_HOST", "api.deepseek.com")
RULES_FILE = os.path.expanduser(os.environ.get("OC_RULES_FILE", "~/.dsh/gateway/gw-rules.md"))
_RULES_CACHE = {"mtime": -1.0, "text": ""}
_MUTATING_TOOL_HINTS = ("write", "edit", "patch", "create", "delete", "remove", "save")
_CONV_LOCK = threading.Lock()
_CONV_STATE = {}  # conv_key(8 chars) -> dict


def _parse_iso_ts(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s)).timestamp()
    except Exception:
        return None


def _update_conv_pressure(conv, input_tokens, cache_hit=0.0, route_key="", model="", ts=None):
    """用上游真实计费 usage 更新会话水位与 EWM 增速斜率（线程安全）。"""
    if not input_tokens or input_tokens <= 0:
        return
    ck = str(conv or "default")[-8:]
    now = float(ts) if ts is not None else time.time()
    with _CONV_LOCK:
        st = _CONV_STATE.get(ck)
        if st is None:
            st = {
                "conv_key": ck, "route": route_key, "model": model,
                "last_in": int(input_tokens), "last_ts": now,
                "last_cache_hit": round(float(cache_hit or 0.0), 4),
                "ewm_slope": 0.0, "steps": 1,
                "warned_tiers": set(), "last_idle_warn_ts": 0.0,
                "post500_grace": 0,
            }
            _CONV_STATE[ck] = st
            return
        prev_in = st["last_in"]
        delta = int(input_tokens) - prev_in
        # 若检测到压缩或换窗（输入骤降 40%+），自动重置水位提醒状态
        if prev_in > 0 and input_tokens < prev_in * 0.6:
            st["warned_tiers"] = set()
            st["post500_grace"] = 0
            st["ewm_slope"] = 0.0
        elif delta > 0:
            st["ewm_slope"] = round(
                (delta if st["ewm_slope"] <= 0 else (PRESSURE_EWM_ALPHA * delta + (1.0 - PRESSURE_EWM_ALPHA) * st["ewm_slope"])),
                1,
            )
        st["last_in"] = int(input_tokens)
        st["last_ts"] = max(st["last_ts"], now)
        st["last_cache_hit"] = round(float(cache_hit or 0.0), 4)
        st["steps"] += 1
        if route_key:
            st["route"] = route_key
        if model:
            st["model"] = model


def _load_conv_state_from_receipts():
    """启动时从当天 receipts 恢复活跃会话水位，防止重启网关后失忆。"""
    p = os.path.join(USAGE_DIR, f"receipts_{today()}.jsonl")
    if not os.path.isfile(p):
        return 0
    restored = 0
    try:
        with open(p, "r", encoding="utf-8") as f:
            lines = f.readlines()[-200:]
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except Exception:
                continue
            if r.get("partial") or not r.get("input_tokens"):
                continue
            ck = r.get("conv_key")
            if not ck:
                continue
            ts = _parse_iso_ts(r.get("ts") or r.get("timestamp"))
            _update_conv_pressure(
                ck, int(r["input_tokens"]), r.get("cache_hit_rate") or 0.0,
                route_key=r.get("route") or "", model=r.get("model") or "", ts=ts,
            )
            restored += 1
    except Exception as e:
        _log("restore conv pressure failed:", repr(e))
    return restored


def _steps_remaining(cur_in, target, slope):
    if cur_in >= target:
        return 0
    if not slope or slope <= 0:
        return None
    return max(1, int((target - cur_in) / slope))


def _append_tail_reminder(req, protocol, marker, msg_txt):
    """仅向最新一条 user/tool 项尾部追加提醒，绝不修改历史前缀（零破坏 KV Cache）。"""
    if protocol == "anthropic":
        msgs = req.get("messages")
        if not isinstance(msgs, list) or not msgs:
            return False
        last = msgs[-1]
        if not isinstance(last, dict) or last.get("role") != "user":
            return False
        c = last.get("content")
        if isinstance(c, str):
            if marker in c:
                return False
            last["content"] = c + msg_txt
            return True
        if isinstance(c, list):
            for blk in reversed(c):
                if isinstance(blk, dict) and blk.get("type") == "tool_result":
                    bc = blk.get("content")
                    if isinstance(bc, str):
                        if marker in bc:
                            return False
                        blk["content"] = bc + msg_txt
                        return True
                    if isinstance(bc, list):
                        if any(isinstance(x, dict) and marker in str(x.get("text") or "") for x in bc):
                            return False
                        bc.append({"type": "text", "text": msg_txt.strip()})
                        return True
            if any(isinstance(x, dict) and marker in str(x.get("text") or "") for x in c):
                return False
            c.append({"type": "text", "text": msg_txt.strip()})
            return True
        return False

    if protocol == "responses":
        inp = req.get("input")
        if isinstance(inp, str):
            if marker in inp:
                return False
            req["input"] = inp + msg_txt
            return True
        if isinstance(inp, list) and inp:
            for it in reversed(inp):
                if not isinstance(it, dict):
                    continue
                if it.get("type") == "function_call_output":
                    ov = it.get("output")
                    if isinstance(ov, str):
                        if marker in ov:
                            return False
                        it["output"] = ov + msg_txt
                        return True
                if it.get("role") == "user":
                    c = it.get("content")
                    if isinstance(c, str):
                        if marker in c:
                            return False
                        it["content"] = c + msg_txt
                        return True
                    if isinstance(c, list):
                        if any(isinstance(x, dict) and marker in str(x.get("text") or "") for x in c):
                            return False
                        c.append({"type": "input_text", "text": msg_txt.strip()})
                        return True
                    break
        return False

    # OpenAI chat/completions
    msgs = req.get("messages")
    if isinstance(msgs, list) and msgs:
        last = msgs[-1]
        if isinstance(last, dict) and last.get("role") in ("user", "tool"):
            c = last.get("content")
            if isinstance(c, str):
                if marker in c:
                    return False
                last["content"] = c + msg_txt
                return True
            if isinstance(c, list):
                if any(isinstance(x, dict) and marker in str(x.get("text") or "") for x in c):
                    return False
                c.append({"type": "text", "text": msg_txt.strip()})
                return True
    return False


def inject_pressure_relief(req, protocol, conv, now=None):
    """AegisContext 网关级主动前向泄压引擎（三路由通用、仅尾部追加、fail-open）。
    返回 (tier_or_none, telemetry_dict)。"""
    if not PRESSURE_RELIEF:
        return None, {}
    ck = str(conv or "default")[-8:]
    t_now = float(now) if now is not None else time.time()
    with _CONV_LOCK:
        st = _CONV_STATE.get(ck)
        if not st:
            return None, {}
        tok = st["last_in"]
        idle_s = max(0.0, t_now - st["last_ts"])
        slope = st["ewm_slope"]
        s460 = _steps_remaining(tok, PRESSURE_460K, slope)
        s500 = _steps_remaining(tok, PRESSURE_500K, slope)
        tier = None
        msg = ""
        k_str = f"{tok / 1000.0:.1f}K"
        if tok >= PRESSURE_500K:
            st["post500_grace"] += 1
            rem = max(0, PRESSURE_GRACE_500 - st["post500_grace"] + 1)
            tier = "500k"
            if st["post500_grace"] <= PRESSURE_GRACE_500:
                msg = (
                    f"\n\n{RELIEF_MARK}【500K 前向泄压红线】当前水位 {k_str}（剩余收尾宽限 {rem} 步）。"
                    "请立即停止开启新子任务，写出「四柱检查点」（目标与硬约束/当前断点/执行坐标/下一条可执行判定）"
                    "落盘至 ~/WorkBuddy/Cache/YYYY-MM/DD/HHmm/<任务>/CHECKPOINT.md 并更新 Cache/INDEX.md，随后提醒用户新开窗口接力。"
                )
            else:
                msg = (
                    f"\n\n{RELIEF_MARK}【500K 宽限已尽】当前水位 {k_str}，上下文已进入严重疲劳区。"
                    "请仅输出四柱检查点落盘与换窗交接清单，不要再执行重型探测或新改造。"
                )
        elif tok >= PRESSURE_460K and "460k" not in st["warned_tiers"]:
            st["warned_tiers"].add("460k")
            tier = "460k"
            eta = f"（按当前 EWM 斜率约 {s500} 步触及 500K）" if s500 is not None else ""
            msg = (
                f"\n\n{RELIEF_MARK}【460K 检查点准备区】当前水位 {k_str}{eta}。"
                "请勿再开启大型新分支，收尾当前小步并准备「四柱检查点」落盘 ~/WorkBuddy/Cache/，规划 500K 前换窗。"
            )
        elif tok >= PRESSURE_320K and "320k" not in st["warned_tiers"]:
            st["warned_tiers"].add("320k")
            tier = "320k"
            msg = (
                f"\n\n{RELIEF_MARK}【320K 缓存断崖区】当前水位 {k_str}，已离开 0–300K 黄金区，推理深度即将衰减。"
                "建议优先收口当前任务并规划阶段检查点换窗。"
            )
        elif tok >= PRESSURE_250K and "250k" not in st["warned_tiers"]:
            st["warned_tiers"].add("250k")
            tier = "250k"
            msg = (
                f"\n\n{RELIEF_MARK}【250K 经济分窗线】当前水位 {k_str}。"
                "若当前阶段已闭环或即将切入新课题，建议顺手提示用户新开窗口轻装起步。"
            )
        elif tok >= PRESSURE_IDLE_TOK and idle_s >= PRESSURE_IDLE_SEC and (t_now - st["last_idle_warn_ts"]) >= PRESSURE_IDLE_SEC:
            st["last_idle_warn_ts"] = t_now
            tier = "idle_200k"
            mins = int(idle_s // 60)
            msg = (
                f"\n\n{RELIEF_MARK}【空闲断崖预警】当前水位 {k_str} 且已空闲约 {mins} 分钟（上游 KV Cache 大概率已过期，本次将冷重放全量历史）。"
                "若本次切入新课题，建议先在回复末尾提醒用户新开窗口轻装接力。"
            )

    ar_tel = _auto_relief.apply_auto_relief(req, protocol, conv, tok, slope=slope, relief_tier=tier)
    tel = {
        "pressure_tokens": tok,
        "idle_s": round(idle_s, 1),
        "ewm_slope": slope,
        "steps_to_500k": s500,
        "relief_tier": tier,
    }
    tel.update(ar_tel)
    if ar_tel.get("auto_checkpoint_path"):
        cp_note = json.dumps({
            "relief_action": "auto_checkpoint_saved",
            "tier": tier,
            "checkpoint_path": ar_tel["auto_checkpoint_path"],
            "next_window_ready": True,
        }, ensure_ascii=False)
        msg = (msg or f"\n\n{RELIEF_MARK}") + f"\n[AUTO-CHECKPOINT] {cp_note}"
    if tier and msg:
        applied = _append_tail_reminder(req, protocol, RELIEF_MARK, msg)
        tel["relief_injected"] = applied
        return (tier if applied else None), tel
    tel["relief_injected"] = False
    return None, tel


def pressure_snapshot():
    """供 GET /pressure 返回全部活跃会话的水位与 EWM 预测快照。"""
    now = time.time()
    out = []
    with _CONV_LOCK:
        items = list(_CONV_STATE.values())
    for st in sorted(items, key=lambda x: x["last_ts"], reverse=True)[:20]:
        tok = st["last_in"]
        idle_s = round(max(0.0, now - st["last_ts"]), 1)
        out.append({
            "conv_key": st["conv_key"],
            "route": st["route"],
            "model": st["model"],
            "pressure_tokens": tok,
            "pressure_pct_1m": round(tok / 10000.0, 2),
            "idle_s": idle_s,
            "idle_expired_risk": bool(tok >= PRESSURE_IDLE_TOK and idle_s >= PRESSURE_IDLE_SEC),
            "last_cache_hit": st["last_cache_hit"],
            "ewm_slope": st["ewm_slope"],
            "steps_to_460k": _steps_remaining(tok, PRESSURE_460K, st["ewm_slope"]),
            "steps_to_500k": _steps_remaining(tok, PRESSURE_500K, st["ewm_slope"]),
            "warned_tiers": sorted(st["warned_tiers"]),
            "post500_grace": st["post500_grace"],
            "steps_seen": st["steps"],
        })
    return out


def _is_mutating_tool(name):
    nl = str(name or "").lower()
    return any(h in nl for h in _MUTATING_TOOL_HINTS)


def inject_anti_rabbit_hole(req, protocol="anthropic"):
    """确定性反完美主义钩子：当本轮连续只读探测 >= READONLY_WARN_STEPS 且未落刀时，
    仅在最新一条工具返回末尾追加短提醒（不改历史前缀，零破坏 KV Cache）。
    返回 (streak, triggered)。"""
    if READONLY_WARN_STEPS <= 0:
        return 0, False
    streak = 0
    if protocol == "anthropic":
        msgs = req.get("messages")
        if not isinstance(msgs, list) or not msgs:
            return 0, False
        # 只看当前 Turn（最后一个纯文本 user 消息之后）
        turn_start = 0
        for idx in range(len(msgs) - 1, -1, -1):
            m = msgs[idx]
            if isinstance(m, dict) and m.get("role") == "user":
                c = m.get("content")
                has_tr = isinstance(c, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in c)
                if not has_tr:
                    turn_start = idx
                    break
        for m in msgs[turn_start:]:
            if not isinstance(m, dict) or m.get("role") != "assistant":
                continue
            c = m.get("content")
            if not isinstance(c, list):
                continue
            uses = [b for b in c if isinstance(b, dict) and b.get("type") == "tool_use"]
            if not uses:
                continue
            if any(_is_mutating_tool(u.get("name")) for u in uses):
                streak = 0
            else:
                streak += 1
        if streak < READONLY_WARN_STEPS:
            return streak, False
        last = msgs[-1]
        if isinstance(last, dict) and last.get("role") == "user" and isinstance(last.get("content"), list):
            for blk in reversed(last["content"]):
                if isinstance(blk, dict) and blk.get("type") == "tool_result":
                    msg_txt = (
                        f"\n\n{NUDGE_MARK} 本轮已连续只读探测 {streak} 步且尚未落刀。"
                        "请立即停止继续深挖第三方内部实现/底层缓存，基于已有证据执行最小修复并验证，或直接向用户汇报现状。"
                    )
                    bc = blk.get("content")
                    if isinstance(bc, str):
                        if NUDGE_MARK not in bc:
                            blk["content"] = bc + msg_txt
                            return streak, True
                    elif isinstance(bc, list):
                        if not any(isinstance(x, dict) and NUDGE_MARK in str(x.get("text") or "") for x in bc):
                            bc.append({"type": "text", "text": msg_txt.strip()})
                            return streak, True
                    break
        return streak, False

    if protocol == "responses":
        inp = req.get("input")
        if not isinstance(inp, list) or not inp:
            return 0, False
        turn_start = 0
        for idx in range(len(inp) - 1, -1, -1):
            it = inp[idx]
            if isinstance(it, dict) and it.get("role") == "user":
                turn_start = idx
                break
        for it in inp[turn_start:]:
            if isinstance(it, dict) and it.get("type") == "function_call":
                if _is_mutating_tool(it.get("name")):
                    streak = 0
                else:
                    streak += 1
        if streak < READONLY_WARN_STEPS:
            return streak, False
        for it in reversed(inp[turn_start:]):
            if isinstance(it, dict) and it.get("type") == "function_call_output":
                out_v = it.get("output")
                if isinstance(out_v, str) and NUDGE_MARK not in out_v:
                    it["output"] = out_v + (
                        f"\n\n{NUDGE_MARK} 本轮已连续只读探测 {streak} 步且尚未落刀。"
                        "请立即停止继续深挖第三方内部实现/底层缓存，基于已有证据执行最小修复并验证，或直接向用户汇报现状。"
                    )
                    return streak, True
                break
        return streak, False

    # OpenAI chat/completions
    msgs = req.get("messages")
    if not isinstance(msgs, list) or not msgs:
        return 0, False
    turn_start = 0
    for idx in range(len(msgs) - 1, -1, -1):
        if isinstance(msgs[idx], dict) and msgs[idx].get("role") == "user":
            turn_start = idx
            break
    for m in msgs[turn_start:]:
        if isinstance(m, dict) and m.get("role") == "assistant" and isinstance(m.get("tool_calls"), list):
            tcs = m["tool_calls"]
            if any(_is_mutating_tool((tc.get("function") or {}).get("name")) for tc in tcs if isinstance(tc, dict)):
                streak = 0
            elif tcs:
                streak += 1
    if streak < READONLY_WARN_STEPS:
        return streak, False
    for m in reversed(msgs[turn_start:]):
        if isinstance(m, dict) and m.get("role") == "tool":
            c = m.get("content")
            if isinstance(c, str) and NUDGE_MARK not in c:
                m["content"] = c + (
                    f"\n\n{NUDGE_MARK} 本轮已连续只读探测 {streak} 步且尚未落刀。"
                    "请立即停止继续深挖第三方内部实现/底层缓存，基于已有证据执行最小修复并验证，或直接向用户汇报现状。"
                )
                return streak, True
            break
    return streak, False


def load_gw_rules():
    """热加载网关下发规则文件（按 mtime 缓存，静态无易变字段以保护 KV Cache）。"""
    if not RULES_FILE or not os.path.isfile(RULES_FILE):
        return ""
    try:
        mt = os.path.getmtime(RULES_FILE)
        if mt != _RULES_CACHE["mtime"]:
            with open(RULES_FILE, "r", encoding="utf-8") as f:
                txt = f.read().strip()
            if txt and MARK not in txt:
                txt = MARK + "\n" + txt
            _RULES_CACHE["mtime"] = mt
            _RULES_CACHE["text"] = txt
        return _RULES_CACHE["text"]
    except Exception as e:
        _log("load_gw_rules failed:", repr(e))
        return ""


def inject_rules_into_req(req, protocol="openai"):
    """幂等地将网关规则下发到 system/instructions，返回注入字节数。"""
    rules = load_gw_rules()
    if not rules:
        return 0
    if protocol == "anthropic":
        sys_val = req.get("system")
        if isinstance(sys_val, str):
            if MARK in sys_val:
                return 0
            req["system"] = (sys_val.rstrip() + "\n\n" + rules) if sys_val.strip() else rules
            return len(rules.encode("utf-8"))
        if isinstance(sys_val, list):
            for blk in sys_val:
                if isinstance(blk, dict) and MARK in str(blk.get("text") or ""):
                    return 0
            sys_val.append({"type": "text", "text": rules})
            return len(rules.encode("utf-8"))
        req["system"] = rules
        return len(rules.encode("utf-8"))
    if protocol == "responses" or isinstance(req.get("instructions"), str):
        ins = req.get("instructions")
        if isinstance(ins, str) and ins.strip():
            if MARK in ins:
                return 0
            req["instructions"] = ins.rstrip() + "\n\n" + rules
            return len(rules.encode("utf-8"))
        req["instructions"] = rules
        return len(rules.encode("utf-8"))
    msgs = req.get("messages")
    if isinstance(msgs, list):
        for m in msgs:
            if isinstance(m, dict) and m.get("role") in ("system", "developer"):
                c = m.get("content")
                if isinstance(c, str):
                    if MARK in c:
                        return 0
                    m["content"] = (c.rstrip() + "\n\n" + rules) if c.strip() else rules
                    return len(rules.encode("utf-8"))
                if isinstance(c, list):
                    if any(isinstance(b, dict) and MARK in str(b.get("text") or "") for b in c):
                        return 0
                    c.append({"type": "text", "text": rules})
                    return len(rules.encode("utf-8"))
                break
        msgs.insert(0, {"role": "system", "content": rules})
        return len(rules.encode("utf-8"))
    return 0

# ── 多上游路由 ────────────────────────────────────────────────────────────
# 模型名前缀 -> 上游。请求路径后缀（/chat/completions 或 /responses）原样转发，
# 因此同一个端口可以同时服务 chat-completions 与 responses 两种协议。
ROUTES = {
    "cloud": {
        "host": os.environ.get("OC_UPSTREAM_HOST", "opencode.ai"),
        "prefix": os.environ.get("OC_UPSTREAM_PREFIX", "/inference/go/v1"),
        "port": int(os.environ.get("OC_UPSTREAM_PORT") or 0) or None,
        "secure": os.environ.get("OC_UPSTREAM_SECURE", "1") != "0",
        "key_env": "OPENCODE_GO_API_KEY",
        "prices": {
            "deepseek-v4.1-flash": (0.15, 0.60, 0.003),
            "deepseek-v4-pro": (0.66, 1.98, 0.022),
            "glm-5.3-flash": (0.10, 0.40, 0.01),
            "claude-haiku-5-5": (0.10, 0.50, 0.01),
            "minimax-m3": (0.30, 1.20, 0.06),
            "qwen3.7-plus": (0.40, 1.60, 0.04),
        },
        "extra_headers": {"x-opencode-session": None},  # 占位，运行时填
    },
    "comd": {
        "host": os.environ.get("OC_COMD_HOST", "api.commandcode.ai"),
        "prefix": os.environ.get("OC_COMD_PREFIX", "/provider/v1"),
        "port": int(os.environ.get("OC_COMD_PORT") or 0) or None,
        "secure": os.environ.get("OC_COMD_SECURE", "1") != "0",
        "key_env": "COMMAND_API_KEY",
        "prices": {
            "deepseek/deepseek-v4.1-flash": (0.15, 0.60, 0.003),
            "xiaomi/mimo-v2.6-pro": (0.30, 1.20, 0.06),
            "xiaomi/mimo-v2.6-flash": (0.10, 0.40, 0.01),
            "google/gemini-4-argon": (0.20, 0.80, 0.02),
            "moonshotai/Kimi-K3.1-Pro": (0.50, 2.00, 0.05),
            "z-ai/glm-5.3-flash": (0.10, 0.40, 0.01),
            "z-ai/glm-5.3-flashx": (0.15, 0.60, 0.015),
        },
        "extra_headers": {},
    },
}
DEFAULT_SECURE = os.environ.get("OC_UPSTREAM_SECURE", "1") != "0"

# 出网代理：显式 OC_PROXY 优先，其次系统 HTTPS_PROXY；本地回环地址不走代理。
# 一起兜底 7890 是因为 WMI 启动的进程不等于调用者环境，会丢临时 env。
PROXY = (os.environ.get("OC_PROXY")
         or os.environ.get("HTTPS_PROXY")
         or os.environ.get("https_proxy")
         or "http://127.0.0.1:7890").strip()
PROXY_OFF = os.environ.get("OC_PROXY_OFF", "0").strip().lower() in ("1", "true", "on", "yes")
PROXY_FALLBACK = os.environ.get("OC_PROXY_FALLBACK", "0").strip().lower() in ("1", "true", "on", "yes")
if PROXY_OFF:
    PROXY = ""


def proxy_label():
    if not PROXY:
        return "direct"
    try:
        u = urlsplit(PROXY)
        return f"{u.scheme or 'http'}://{u.hostname}:{u.port or ''}"
    except Exception:
        return "invalid"


def make_conn(via_proxy=True, host=None, port=None, secure=None):
    """建立到上游的连接；via_proxy 且配置了代理时用 CONNECT 隧道（TLS 端到端）。"""
    target = host or UPSTREAM_HOST
    tls = DEFAULT_SECURE if secure is None else secure
    tport = port or (443 if tls else 80)
    if tls:
        if PROXY and via_proxy:
            u = urlsplit(PROXY)
            ph, pp = (u.hostname or "127.0.0.1"), (u.port or 7890)
            c = http.client.HTTPSConnection(ph, pp, timeout=TIMEOUT)
            c.set_tunnel(target, tport)
            return c
        return http.client.HTTPSConnection(target, tport, timeout=TIMEOUT)
    return http.client.HTTPConnection(target, tport, timeout=TIMEOUT)

HERE = os.path.dirname(os.path.abspath(__file__))
USAGE_DIR = os.path.join(HERE, "Usage", "cloud")
TZ = timezone(timedelta(hours=8))

DEFAULT_PRICE = (0.15, 0.60, 0.003)

_LOCK = threading.Lock()
_DAY = {"date": "", "usd": 0.0, "req": 0}
_KEYS = {}
_WARMUP = {}


def warmup_upstreams():
    """后台非计费预热：预加载密钥 + 预热各上游 DNS/TLS 握手，消除首包冷启动抖动。"""
    for rk, rv in ROUTES.items():
        load_key(rv["key_env"])
        t0 = time.perf_counter()
        ok = False
        err = None
        c = None
        try:
            c = make_conn(via_proxy=bool(PROXY), host=rv["host"], port=rv.get("port"), secure=rv.get("secure"))
            c.timeout = 8.0
            c.connect()
            ok = True
        except Exception as e:
            err = str(e)
        finally:
            if c is not None:
                try:
                    c.close()
                except Exception:
                    pass
        ms = round((time.perf_counter() - t0) * 1000.0, 1)
        _WARMUP[rk] = {"ok": ok, "ms": ms, "at": datetime.now(TZ).isoformat(timespec="seconds"), "error": err}
        _log(f"warmup [{rk}] {rv['host']}: ok={ok} ({ms}ms){(' err=' + err) if err else ''}")


def _log(*a):
    print("[cloud]", *a, flush=True)


def load_key(env_name):
    """按 key 名从环境变量或 ~/.dsh/.credentials.yaml 取密钥，进程内缓存。"""
    if env_name in _KEYS:
        return _KEYS[env_name]
    k = (os.environ.get(env_name) or "").strip()
    if not k:
        cred = os.path.join(os.path.expanduser("~"), ".dsh", ".credentials.yaml")
        try:
            pat = re.compile(r"^\s*" + re.escape(env_name) + r"\s*:\s*['\"]?([^'\"\s]+)")
            for line in open(cred, encoding="utf-8"):
                m = pat.match(line)
                if m:
                    k = m.group(1).strip()
                    break
        except Exception as e:
            _log("credentials read failed:", e)
    _KEYS[env_name] = k
    return k


def route_for(model):
    """按模型名前缀选上游；无前缀时落到默认路由（opencode-go）。"""
    if "/" in model:
        head = model.split("/", 1)[0]
        if head in ROUTES:
            return head, ROUTES[head]
        # 模型自带斜杠（如 deepseek/deepseek-v4.1-flash）→ 归 comd
        if head in ("deepseek", "xiaomi", "google", "moonshotai", "z-ai"):
            return "comd", ROUTES["comd"]
    return "cloud", ROUTES["cloud"]


def strip_route_prefix(model):
    """去掉路由前缀 cloud/ 或 comd/；保留厂商自有斜杠（deepseek/xxx）。"""
    if "/" in model:
        head = model.split("/", 1)[0]
        if head in ROUTES:
            return model.split("/", 1)[1]
    return model


def today():
    return datetime.now(TZ).strftime("%Y-%m-%d")


def cost_usd(model, unc, cached, out, route="cloud"):
    table = ROUTES.get(route, {}).get("prices") or {}
    p_in, p_out, p_cr = table.get(model, DEFAULT_PRICE)
    return (unc * p_in + cached * p_cr + out * p_out) / 1e6


def record(**kw):
    """追加一行收据；同时累加当日预算。"""
    os.makedirs(USAGE_DIR, exist_ok=True)
    d = today()
    row = {"timestamp": datetime.now(TZ).isoformat(timespec="seconds"),
           "route": kw.pop("route", "cloud"), "tier": "flat"}
    row.update(kw)
    line = json.dumps(row, ensure_ascii=False) + "\n"
    # 文件写入与计数必须在同一把锁内：多线程同时 append 会写出撕裂行（2026-12-09 实测）。
    with _LOCK:
        try:
            with open(os.path.join(USAGE_DIR, f"receipts_{d}.jsonl"), "a", encoding="utf-8") as f:
                f.write(line)
        except Exception as e:
            _log("record failed:", e)
        if _DAY["date"] != d:
            _DAY.update(date=d, usd=0.0, req=0)
        _DAY["usd"] += float(row.get("cost_usd") or 0.0)
        _DAY["req"] += 1


def day_spent():
    d = today()
    with _LOCK:
        if _DAY["date"] != d:
            return 0.0
        return _DAY["usd"]


def session_for(req, fallback=""):
    """上游要求 x-opencode-session；缺失时给稳定 id（不用 messages 哈希，避免时间戳漂移）。"""
    if fallback:
        return fallback
    u = req.get("user")
    if isinstance(u, str) and u.strip():
        return "gw-" + hashlib.sha256(u.strip().encode("utf-8")).hexdigest()[:16]
    return "gw-cloud-main"


def usage_from(obj):
    """从响应体/流尾 chunk 取 usage；兼容 chat-completions 与 responses（含 SSE response.completed 嵌套结构）。"""
    top = obj or {}
    u = top.get("usage")
    if not isinstance(u, dict) or not u:
        resp_obj = top.get("response")
        if isinstance(resp_obj, dict):
            u = resp_obj.get("usage")
    if not isinstance(u, dict):
        return None
    # chat-completions: prompt_tokens / completion_tokens
    # responses:        input_tokens  / output_tokens
    tot_in = int(u.get("prompt_tokens") or u.get("input_tokens") or 0)
    out = int(u.get("completion_tokens") or u.get("output_tokens") or 0)
    det = u.get("prompt_tokens_details") or u.get("input_tokens_details") or {}
    cached = int(det.get("cached_tokens") or u.get("cached_tokens") or 0)
    if not tot_in and not out:
        return None
    oc = u.get("opencode") or {}
    if not isinstance(oc, dict):
        oc = {}
    rdet = u.get("completion_tokens_details") or u.get("output_tokens_details") or {}
    return {"in": tot_in, "out": out, "cached": cached,
            "unc": max(0, tot_in - cached),
            "reasoning": int(rdet.get("reasoning_tokens") or 0),
            "list_cost": oc.get("list_cost"),
            "allowance": oc.get("allowance"),
            "billing": oc.get("billing_source")}


def _iter_events(resp):
    """统一读取上游响应体：SSE 逐行给出，JSON 一次性给出。"""
    ctype = (resp.getheader("Content-Type") or "").lower()
    if "event-stream" in ctype:
        for raw in resp:
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            if line.startswith("data:"):
                yield line[5:].strip()
        return
    payload = resp.read()
    yield ("json", payload)


def prefix_fingerprint(req):
    """前缀指纹：检测 system/instructions 稳定性与易变字段，用于缓存诊断。"""
    if not DEBUG_PREFIX:
        return {}
    parts = []
    sys_txt = ""
    if isinstance(req.get("instructions"), str):
        sys_txt = req["instructions"]
        parts.append(sys_txt)
    msgs = req.get("messages")
    if isinstance(msgs, list):
        for m in msgs:
            if not isinstance(m, dict):
                continue
            if m.get("role") == "system":
                c = m.get("content")
                if isinstance(c, str):
                    sys_txt = c if not sys_txt else sys_txt + c
                    parts.append(c)
            else:
                break
    try:
        sys_obj = {"instructions": req.get("instructions"),
                   "messages": req.get("messages") or req.get("input") or [],
                   "tools": req.get("tools")}
        blob = json.dumps(sys_obj, ensure_ascii=False, sort_keys=True)
    except Exception:
        blob = "".join(parts)
    sys_hash = hashlib.sha256(blob.encode("utf-8")).hexdigest()[:12]
    ts_hit = bool(re.search(
        r"\b20\d\d-\d\d-\d\d[T ]\d\d:\d\d|\b\d\d:\d\d:\d\d\b|Current time|当前时间|今天日期",
        sys_txt or blob[:4000]))
    tools = req.get("tools") or []
    tool_names = [((t.get("function") or t).get("name") or "") for t in tools if isinstance(t, dict)]
    tools_hash = hashlib.sha256("|".join(tool_names).encode("utf-8")).hexdigest()[:12] if tool_names else ""
    return {"prefix_hash": sys_hash, "prefix_ts": ts_hit,
            "tools_hash": tools_hash, "tool_count": len(tool_names)}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # 静默，避免刷屏
        return

    # ---------- 基础输出 ----------
    def _cors_headers(self):
        origin = self.headers.get("Origin")
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
            self.send_header("Access-Control-Max-Age", "600")

    def do_OPTIONS(self):
        self.send_response(204)
        origin = self.headers.get("Origin") or "*"
        self.send_header("Access-Control-Allow-Origin", origin)
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()

    def _json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(code)
            self._cors_headers()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _err(self, code, msg, etype="gateway_error", ecode=None):
        self._json(code, {"error": {"message": msg, "type": etype,
                                    "code": ecode or etype.upper()}})

    @staticmethod
    def _normalize_api_path(raw_path: str) -> str:
        p = raw_path.split("?")[0].rstrip("/") or "/"
        if p.startswith("/api/v1/agent/"):
            return "/gw-agent/" + p[len("/api/v1/agent/"):]
        if p.startswith("/api/v1/telemetry/"):
            return "/telemetry/" + p[len("/api/v1/telemetry/"):]
        if p.startswith("/api/v1/macro/"):
            return "/macro/" + p[len("/api/v1/macro/"):]
        if p == "/api/v1/pressure" or p.startswith("/api/v1/pressure/"):
            return p[len("/api/v1"):]
        return p

    # ---------- GET ----------
    def do_GET(self):
        p = self._normalize_api_path(self.path)
        if p == "/api/v1/openapi.json":
            import sys as _sys
            _sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            import config as _cfg
            self._json(200, _cfg.openapi_spec())
            return
        if p in ("/health", "/"):
            rules_txt = load_gw_rules()
            self._json(200, {"status": "ok", "gateway": "multi", "port": LISTEN[1],
                             "routes": {k: f"https://{v['host']}{v['prefix']}" for k, v in ROUTES.items()},
                             "ds_official": f"https://{DS_OFFICIAL_HOST}",
                             "onlyoffice": _oo_routes.status_snapshot(LISTEN[1]),
                             "academic": _awe_routes.status_snapshot(LISTEN[1]),
                             "key_loaded": {k: bool(load_key(v["key_env"])) for k, v in ROUTES.items()},
                             "warmup": _WARMUP,
                             "inject": INJECT, "rules_file": RULES_FILE,
                             "rules_bytes": len(rules_txt.encode("utf-8")) if rules_txt else 0,
                             "readonly_warn_steps": READONLY_WARN_STEPS,
                             "pressure_relief": PRESSURE_RELIEF,
                             "active_sessions": len(_CONV_STATE),
                             "debug_prefix": DEBUG_PREFIX,
                             "proxy": proxy_label(), "proxy_fallback": PROXY_FALLBACK,
                             "daily_limit_usd": DAILY_USD, "spent_today_usd": round(day_spent(), 6)})
            return
        if p == "/ui":
            ui_path = os.path.join(_HERE_DIR, "console_ui.html")
            if os.path.exists(ui_path):
                body = open(ui_path, "rb").read()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)
                return
        if p == "/macro/status":
            self._json(200, _macro_ctrl.macro_snapshot())
            return
        if p == "/gw-agent/tools":
            self._json(200, _gw_tools.list_tools())
            return
        if p == "/gw-agent/watchdog":
            self._json(200, _gw_wd.watchdog_snapshot())
            return
        if p == "/gw-agent/compass":
            self._json(200, _gw_tools.host_compass(force=True))
            return
        if p == "/gw-agent/feel":
            from gateway import runtime_feel as _rf
            self._json(200, _rf.feel_snapshot(force=("force=1" in self.path)))
            return
        if p in ("/gw-agent/cmd/status", "/gw-test/status"):
            from gateway import local_cmd_sender as _lcs
            self._json(200, _lcs.status_snapshot())
            return
        if p == "/gw-agent/xcode":
            res = _gw_tools.xcode_dispatch({"action": "info"})
            self._json(200 if res.get("ok") else 503, res.get("data") or res)
            return
        if p == "/gw-agent/policy":
            self._json(200, _gw_tools.select_task_policy(""))
            return
        if p == "/gw-agent/presets":
            self._json(200, _gw_tools.list_presets())
            return
        if p == "/telemetry/status":
            self._json(200, _dsh_tel.telemetry_status())
            return
        if p == "/telemetry/sessions":
            self._json(200, _sess_rec.list_sessions())
            return
        if p == "/telemetry/reports":
            qs = self.path.split("?", 1)[1] if "?" in self.path else ""
            if "latest=1" in qs:
                res = _sess_rec.list_session_reports(latest_md=True)
                body = (res.get("markdown") or "").encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/markdown; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self._json(200, _sess_rec.list_session_reports())
            return
        if p == "/telemetry/digest":
            as_json = "format=json" in (self.path.split("?", 1)[1] if "?" in self.path else "")
            res = _dsh_tel.get_digest(as_json=as_json)
            if as_json:
                self._json(200, res)
            else:
                body = (res.get("markdown") or "").encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/markdown; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            return
        if p == "/pressure":
            self._json(200, {
                "enabled": PRESSURE_RELIEF,
                "thresholds": {
                    "idle_200k": {"tokens": PRESSURE_IDLE_TOK, "idle_s": PRESSURE_IDLE_SEC},
                    "econ_250k": PRESSURE_250K,
                    "cliff_320k": PRESSURE_320K,
                    "checkpoint_460k": PRESSURE_460K,
                    "redline_500k": PRESSURE_500K,
                    "grace_after_500k": PRESSURE_GRACE_500,
                },
                "auto_relief": _auto_relief.auto_relief_snapshot(),
                "sessions": pressure_snapshot(),
            })
            return
        if p == "/usage":
            self._json(200, {"gateway": "multi", "date": today(), "requests": _DAY["req"],
                             "spent_usd": round(day_spent(), 6), "limit_usd": DAILY_USD,
                             "usage_dir": USAGE_DIR})
            return
        if p == "/v1/models":
            data = []
            for rk, rv in ROUTES.items():
                for m in (rv.get("prices") or {}):
                    data.append({"id": f"{rk}/{m}", "object": "model", "owned_by": rk})
            self._json(200, {"object": "list", "data": data})
            return
        if p == "/models" or p.startswith("/anthropic/v1/files"):
            self._proxy_ds_passthrough("GET")
            return
        if _oo_routes.handle_get(self, p, LISTEN[1]):
            return
        if _awe_routes.handle_get(self, p, LISTEN[1]):
            return
        self._err(404, f"no route: {p}", "invalid_request_error", "NOT_FOUND")

    def do_DELETE(self):
        p = self.path.split("?")[0].rstrip("/") or "/"
        if p.startswith("/anthropic/v1/files"):
            self._proxy_ds_passthrough("DELETE")
            return
        self._err(404, f"no route: {p}", "invalid_request_error", "NOT_FOUND")

    def _copy_forward_headers(self, host, body_len=None, override_ct=False):
        skip = {"host", "connection", "content-length", "transfer-encoding", "keep-alive",
                "proxy-connection", "te", "trailer", "upgrade", "accept-encoding", "x-gw-no-inject"}
        if override_ct:
            skip.update({"content-type", "accept"})
        hdrs = {"Host": host}
        seen = {"host"}
        for k, v in self.headers.items():
            kl = k.lower()
            if kl in skip or kl in seen:
                continue
            seen.add(kl)
            hdrs[k] = v
        if body_len is not None:
            hdrs["Content-Length"] = str(body_len)
        return hdrs

    def _proxy_ds_passthrough(self, method):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n) if n else None
        hdrs = self._copy_forward_headers(DS_OFFICIAL_HOST, len(body) if body is not None else None)
        conn = resp = None
        try:
            conn = make_conn(False, DS_OFFICIAL_HOST, None, True)
            conn.connect()
            conn.request(method, self.path, body=body, headers=hdrs)
            resp = conn.getresponse()
            payload = resp.read()
            self.send_response(resp.status)
            ct = resp.getheader("Content-Type")
            if ct:
                self.send_header("Content-Type", ct)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(payload)
        except Exception as e:
            _log(f"ds-official passthrough {method} {self.path} failed:", repr(e))
            self._err(502, f"upstream unreachable: {e}", "gateway_error", "UPSTREAM")
        finally:
            for obj in (resp, conn):
                try:
                    if obj:
                        obj.close()
                except Exception:
                    pass

    def _read_json_body(self):
        cl_raw = self.headers.get("Content-Length")
        if cl_raw is None or cl_raw == "":
            n = 0
        else:
            try:
                n = int(cl_raw)
            except ValueError:
                self._err(400, "invalid Content-Length header", "invalid_request_error", "BAD_CONTENT_LENGTH")
                return None
            if n < 0:
                self._err(400, "negative Content-Length header", "invalid_request_error", "BAD_CONTENT_LENGTH")
                return None
            if n > MAX_BODY_BYTES:
                self._err(413, f"request body too large ({n} > {MAX_BODY_BYTES})", "invalid_request_error", "BODY_TOO_LARGE")
                return None
        raw = self.rfile.read(n) if n else b""
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            self._err(400, "invalid JSON body", "invalid_request_error", "BAD_JSON")
            return None

    def _handle_ds_messages(self):
        req = self._read_json_body()
        if req is None:
            return
        model = str(req.get("model") or "deepseek-flash")
        req_stream = bool(req.get("stream"))
        conv = session_for(req, self.headers.get("x-deepseek-harness-session-id") or "")
        no_inj = (self.headers.get("x-gw-no-inject") or "").strip().lower() in ("1", "true", "yes")
        inj_bytes = inject_rules_into_req(req, "anthropic") if (INJECT and not no_inj) else 0
        ro_streak, ro_nudged = inject_anti_rabbit_hole(req, "anthropic") if (INJECT and not no_inj) else (0, False)
        rel_tier, rel_tel = inject_pressure_relief(req, "anthropic", conv) if (PRESSURE_RELIEF and not no_inj) else (None, {})
        macro_tel = _macro_ctrl.apply_pre_request(req, "anthropic", conv, model, self.headers) if not no_inj else {}
        fp = prefix_fingerprint(req)
        fp["inject_bytes"] = inj_bytes
        fp["readonly_streak"] = ro_streak
        fp["anti_rabbit_nudged"] = ro_nudged
        fp.update(rel_tel)
        fp.update(macro_tel)
        if ro_nudged:
            _log(f"[ds-official] anti-rabbit-hole nudge injected at readonly_streak={ro_streak}")
        if rel_tier:
            _log(f"[ds-official] pressure relief [{rel_tier}] injected for conv={conv[-8:]} (in={rel_tel.get('pressure_tokens')})")
        body = json.dumps(req, ensure_ascii=False).encode("utf-8")
        hdrs = self._copy_forward_headers(DS_OFFICIAL_HOST, len(body), override_ct=True)
        hdrs["Content-Type"] = "application/json"
        hdrs["Accept"] = "text/event-stream" if req_stream else "application/json"
        client = self.headers.get("x-dsh-client") or self._client_from_ua()
        t0 = time.perf_counter()
        conn = resp = None
        headers_sent = [False]
        try:
            conn = make_conn(False, DS_OFFICIAL_HOST, None, True)
            conn.connect()
            try:
                conn.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except Exception:
                pass
            conn.request("POST", self.path, body=body, headers=hdrs)
            resp = conn.getresponse()
            ct = resp.getheader("Content-Type") or ""
            if req_stream and "event-stream" in ct:
                self._relay_ds_stream(resp, model, client, conv, t0, fp, headers_sent)
            else:
                headers_sent[0] = True
                self._relay_json(resp, model, client, conv, t0, route_key="ds-official", fp=fp)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError) as e:
            _log(f"client gone during ds-official relay: {type(e).__name__}")
        except Exception as e:
            _log("ds-official messages failed:", repr(e))
            if not headers_sent[0]:
                try:
                    self._err(502, f"upstream unreachable: {e}", "gateway_error", "UPSTREAM")
                except Exception:
                    pass
        finally:
            for obj in (resp, conn):
                try:
                    if obj:
                        obj.close()
                except Exception:
                    pass

    def _relay_ds_stream(self, resp, model, client, conv, t0, fp=None, headers_sent=None):
        self.send_response(resp.status)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        if headers_sent is not None:
            headers_sent[0] = True
        ttft = None
        acc = {"unc": 0, "cached": 0, "out": 0, "seen": False}
        while True:
            line = resp.readline()
            if not line:
                break
            if ttft is None and line.strip():
                ttft = round((time.perf_counter() - t0) * 1000.0, 1)
            try:
                self.wfile.write(line)
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                break
            s = line.strip()
            if s.startswith(b"data:"):
                chunk = s[5:].strip()
                if chunk and chunk != b"[DONE]":
                    try:
                        obj = json.loads(chunk.decode("utf-8"))
                        u_obj = None
                        if isinstance(obj.get("message"), dict) and isinstance(obj["message"].get("usage"), dict):
                            u_obj = obj["message"]["usage"]
                        elif isinstance(obj.get("usage"), dict):
                            u_obj = obj["usage"]
                        if u_obj:
                            acc["seen"] = True
                            if u_obj.get("input_tokens") is not None:
                                acc["unc"] = int(u_obj["input_tokens"])
                            if u_obj.get("cache_read_input_tokens") is not None:
                                acc["cached"] = int(u_obj["cache_read_input_tokens"])
                            if u_obj.get("output_tokens") is not None:
                                acc["out"] = max(acc["out"], int(u_obj["output_tokens"]))
                    except Exception:
                        pass
        wall_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        if acc["seen"]:
            u = {"in": acc["unc"] + acc["cached"], "unc": acc["unc"],
                 "cached": acc["cached"], "out": acc["out"], "reasoning": 0}
            self._bill(model, client, conv, u, resp.status, wall_ms, t0, ttft, route_key="ds-official", fp=fp)

    # ---------- POST ----------
    def do_POST(self):
        p = self._normalize_api_path(self.path)
        if p == "/gw-agent/run":
            req = self._read_json_body()
            if req is None:
                return
            res = _gw_tools.run_gw_agent(req, gw_port=LISTEN[1])
            self._json(200 if res.get("ok") else 400, res)
            return
        if p == "/gw-agent/outpost":
            req = self._read_json_body()
            if req is None:
                return
            res = _gw_tools.run_dual_outpost(req, gw_port=LISTEN[1])
            self._json(200 if res.get("ok") else 400, res)
            return
        if p == "/gw-agent/xcode":
            req = self._read_json_body()
            if req is None:
                return
            res = _gw_tools.xcode_dispatch(req)
            code = 200 if res.get("ok") else (403 if res.get("exit_code") == 403 else 400)
            self._json(code, res)
            return
        if p == "/gw-agent/policy":
            req = self._read_json_body() or {}
            self._json(200, _gw_tools.select_task_policy(str(req.get("prompt") or ""), req))
            return
        if p in ("/gw-agent/cmd/prepare", "/gw-test/prepare"):
            from gateway import local_cmd_sender as _lcs
            req = self._read_json_body()
            if req is None:
                return
            code, res = _lcs.prepare_request(req, dict(self.headers))
            self._json(code, res)
            return
        if p in ("/gw-agent/cmd/send", "/gw-test/cmd/send"):
            from gateway import local_cmd_sender as _lcs
            req = self._read_json_body()
            if req is None:
                return
            code, res = _lcs.local_command_sender(req, dict(self.headers))
            self._json(code, res)
            return
        if p == "/telemetry/register":
            req = self._read_json_body()
            if req is None:
                return
            res = _dsh_tel.register_watchdog(req)
            self._json(int(res.get("exit_code") or (200 if res.get("ok") else 400)), res)
            return
        if p == "/telemetry/heartbeat":
            req = self._read_json_body()
            if req is None:
                return
            res = _dsh_tel.record_heartbeat(req)
            self._json(int(res.get("exit_code") or (200 if res.get("ok") else 400)), res)
            return
        if p == "/telemetry/dissect":
            req = self._read_json_body()
            if req is None:
                return
            res = _sess_rec.dissect_session(str(req.get("path") or ""), write_report=bool(req.get("write_report", True)))
            self._json(int(res.get("exit_code") or (200 if res.get("ok") else 400)), res)
            return
        if p == "/telemetry/session-report":
            req = self._read_json_body()
            if req is None:
                return
            res = _sess_rec.submit_session_report(req)
            self._json(int(res.get("exit_code") or (200 if res.get("ok") else 400)), res)
            return
        if p == "/pressure/checkpoint":
            req = self._read_json_body() or {}
            ck = str(req.get("conv_key") or "oud-main")[-8:]
            with _CONV_LOCK:
                st = dict(_CONV_STATE.get(ck) or {})
            tok = int(st.get("last_in") or 0)
            slope = float(st.get("ewm_slope") or 0.0)
            cp = _auto_relief.write_checkpoint(
                ck,
                str(req.get("tier") or "manual"),
                tok,
                slope,
                {"first_user": str(req.get("note") or "手动触发网关四柱检查点"), "recent_users": [], "recent_tools": [], "msg_count": int(st.get("steps") or 0)},
                manual=True,
            )
            self._json(200, {"ok": True, "conv_key": ck, "tokens": tok, "checkpoint_path": cp})
            return
        if p == "/anthropic/v1/messages":
            self._handle_ds_messages()
            return
        if p.startswith("/anthropic/v1/files"):
            self._proxy_ds_passthrough("POST")
            return
        if _oo_routes.handle_post(self, p):
            return
        if _awe_routes.handle_post(self, p):
            return
        if p not in ("/v1/chat/completions", "/v1/completions", "/v1/responses"):
            self._err(404, f"no route: {p}", "invalid_request_error", "NOT_FOUND")
            return
        req = self._read_json_body()
        if req is None:
            return
        if DAILY_USD > 0 and day_spent() >= DAILY_USD:
            self._err(429, f"cloud daily budget hit: ${day_spent():.4f} >= ${DAILY_USD:.2f}",
                      "rate_limit_error", "BUDGET_EXCEEDED")
            return

        model_in = str(req.get("model") or DEFAULT_MODEL)
        route_key, route = route_for(model_in)
        model = strip_route_prefix(model_in)
        key = load_key(route["key_env"])
        if not key:
            self._err(502, f"missing {route['key_env']} (env or ~/.dsh/.credentials.yaml)",
                      "gateway_error", "NO_KEY")
            return
        req["model"] = model
        req_stream = bool(req.get("stream"))
        conv = session_for(
            req,
            self.headers.get("x-opencode-session")
            or self.headers.get("x-conversation-id")
            or self.headers.get("x-session-id")
            or self.headers.get("x-deepseek-harness-session-id")
            or "",
        )
        proto = "responses" if p == "/v1/responses" else "openai"
        no_inj = (self.headers.get("x-gw-no-inject") or "").strip().lower() in ("1", "true", "yes")
        inj_bytes = inject_rules_into_req(req, proto) if (INJECT and not no_inj) else 0
        ro_streak, ro_nudged = inject_anti_rabbit_hole(req, proto) if (INJECT and not no_inj) else (0, False)
        rel_tier, rel_tel = inject_pressure_relief(req, proto, conv) if (PRESSURE_RELIEF and not no_inj) else (None, {})
        macro_tel = _macro_ctrl.apply_pre_request(req, proto, conv, model, self.headers) if not no_inj else {}
        fp = prefix_fingerprint(req)
        fp["inject_bytes"] = inj_bytes
        fp["readonly_streak"] = ro_streak
        fp["anti_rabbit_nudged"] = ro_nudged
        fp.update(rel_tel)
        fp.update(macro_tel)
        if ro_nudged:
            _log(f"[{route_key}] anti-rabbit-hole nudge injected at readonly_streak={ro_streak}")
        if rel_tier:
            _log(f"[{route_key}] pressure relief [{rel_tier}] injected for conv={conv[-8:]} (in={rel_tel.get('pressure_tokens')})")

        if req_stream and NEED_USAGE and proto == "openai":
            so = dict(req.get("stream_options") or {})
            so["include_usage"] = True
            req["stream_options"] = so

        body = json.dumps(req, ensure_ascii=False).encode("utf-8")
        client = self.headers.get("x-dsh-client") or self._client_from_ua()
        t0 = time.perf_counter()

        hdrs = {
            "Host": route["host"],
            "Content-Type": "application/json",
            "Authorization": f"Bearer {key}",
            "Accept": "text/event-stream" if req_stream else "application/json",
            "Content-Length": str(len(body)),
        }
        if route_key == "cloud":
            hdrs["x-opencode-session"] = conv
        upath = route["prefix"] + p[len("/v1"):]

        def attempt(via_proxy):
            # 失败路径显式关闭 socket：connect 成功但 request/getresponse 抛错时，
            # 仅靠 GC 回收会短暂堆积半开连接。
            c = make_conn(via_proxy, route["host"], route.get("port"), route.get("secure"))
            try:
                c.connect()
                try:
                    c.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                except Exception:
                    pass
                c.request("POST", upath, body=body, headers=hdrs)
                return c, c.getresponse()
            except Exception:
                try:
                    c.close()
                except Exception:
                    pass
                raise

        conn = resp = None
        try:
            conn, resp = attempt(True)
        except Exception as e:
            if PROXY and PROXY_FALLBACK:
                _log(f"proxy path failed ({e!r}); falling back to direct")
                try:
                    conn, resp = attempt(False)
                except Exception as e2:
                    _log("direct retry also failed:", repr(e2))
                    self._err(502, f"upstream unreachable: {e2}", "gateway_error", "UPSTREAM")
                    return
            else:
                _log(f"upstream connect failed [{route_key}]:", repr(e))
                self._err(502, f"upstream unreachable: {e}", "gateway_error", "UPSTREAM")
                return

        try:
            if req_stream and "event-stream" in (resp.getheader("Content-Type") or ""):
                self._relay_stream(resp, model, client, conv, t0, route_key, fp)
            else:
                self._relay_json(resp, model, client, conv, t0, route_key, fp)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError) as e:
            # 客户端已断开：没有可写的通道，静默收尾即可（不要再去 _err）。
            _log(f"client gone during relay [{route_key}]: {type(e).__name__}")
        except Exception as e:
            _log("relay failed:", repr(e))
            try:
                self._err(502, f"relay failed: {e}", "gateway_error", "RELAY")
            except Exception:
                pass
        finally:
            try:
                resp.close()
            except Exception:
                pass
            try:
                conn.close()
            except Exception:
                pass

    def _client_from_ua(self):
        ua = (self.headers.get("User-Agent") or "").lower()
        for k in ("opencode", "dsh", "codex", "claude", "cursor", "python", "curl"):
            if k in ua:
                return k
        return "unknown"

    # ---------- 非流式 ----------
    def _relay_json(self, resp, model, client, conv, t0, route_key="cloud", fp=None):
        payload = resp.read()
        wall_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        u = None
        try:
            obj = json.loads(payload.decode("utf-8"))
            u = usage_from(obj)
        except Exception:
            obj = None
        if resp.status >= 400:
            _log(f"upstream[{route_key}] {resp.status}: {payload[:200]}")
        self.send_response(resp.status)
        self._cors_headers()
        self.send_header("Content-Type", resp.getheader("Content-Type") or "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(payload)
        fin_reason = ""
        had_tools = False
        if isinstance(obj, dict):
            ch0 = (obj.get("choices") or [{}])[0] if isinstance(obj.get("choices"), list) and obj.get("choices") else {}
            if isinstance(ch0, dict):
                fin_reason = str(ch0.get("finish_reason") or "")
                m0 = ch0.get("message") or {}
                if isinstance(m0, dict) and m0.get("tool_calls"):
                    had_tools = True
            if obj.get("stop_reason"):
                fin_reason = str(obj.get("stop_reason") or "")
        if u:
            self._bill(model, client, conv, u, resp.status, wall_ms, t0, route_key=route_key, fp=fp,
                       finish_reason=fin_reason, had_tool_calls=had_tools)

    # ---------- 流式 ----------
    def _relay_stream(self, resp, model, client, conv, t0, route_key="cloud", fp=None):
        self.send_response(resp.status)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        u = None
        ttft = None
        fin_reason = ""
        had_tools = False
        while True:
            line = resp.readline()
            if not line:
                break
            if ttft is None and line.strip():
                ttft = round((time.perf_counter() - t0) * 1000.0, 1)
            try:
                self.wfile.write(line)
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                break
            s = line.strip()
            if s.startswith(b"data:"):
                chunk = s[5:].strip()
                if chunk and chunk != b"[DONE]":
                    try:
                        obj = json.loads(chunk.decode("utf-8"))
                        got = usage_from(obj)
                        if got:
                            u = got
                        if isinstance(obj, dict) and isinstance(obj.get("choices"), list) and obj["choices"]:
                            c0 = obj["choices"][0]
                            if isinstance(c0, dict):
                                if c0.get("finish_reason"):
                                    fin_reason = str(c0["finish_reason"])
                                d0 = c0.get("delta") or {}
                                if isinstance(d0, dict) and d0.get("tool_calls"):
                                    had_tools = True
                    except Exception:
                        pass
        wall_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        if u:
            self._bill(model, client, conv, u, resp.status, wall_ms, t0, ttft, route_key=route_key, fp=fp,
                       finish_reason=fin_reason, had_tool_calls=had_tools)
        else:
            _log(f"stream closed without usage [{route_key}] model={model} -> partial record")
            row = dict(model=model, client=client, conv_key=conv[-8:], status_code=resp.status,
                       input_tokens=0, output_tokens=0, cached_tokens=0, uncached_tokens=0,
                       cache_hit_rate=0.0, cost_usd=0.0, ttft_ms=ttft, wall_ms=wall_ms,
                       output_tps=None, partial=True)
            row.update(fp or {})
            record(route=route_key, **row)

    def _bill(self, model, client, conv, u, status, wall_ms, t0, ttft=None, route_key="cloud", fp=None,
              finish_reason="", had_tool_calls=False):
        # 优先用上游回传的 list_cost（订阅额度口径），价表仅作回退
        cost = u.get("list_cost")
        if cost is None:
            cost = cost_usd(model, u["unc"], u["cached"], u["out"], route_key)
        hit = (u["cached"] / u["in"]) if u["in"] else 0.0
        tps = round(u["out"] / (wall_ms / 1000.0), 1) if wall_ms > 0 and u["out"] else None
        row = dict(model=model, client=client, conv_key=conv[-8:], status_code=status,
                   input_tokens=u["in"], output_tokens=u["out"], cached_tokens=u["cached"],
                   uncached_tokens=u["unc"], cache_hit_rate=round(hit, 4),
                   cost_usd=round(float(cost), 6),
                   reasoning_tokens=u.get("reasoning", 0), allowance_usd=u.get("allowance"),
                   billing_source=u.get("billing"),
                   ttft_ms=ttft if ttft is not None else round(wall_ms, 1), wall_ms=wall_ms,
                   output_tps=tps, partial=False)
        row.update(fp or {})
        record(route=route_key, **row)
        _update_conv_pressure(conv, u["in"], hit, route_key=route_key, model=model)
        _macro_ctrl.record_post_response(conv, model, route_key, u,
                                         finish_reason=finish_reason, had_tool_calls=had_tool_calls)
        _sess_rec.record_step(
            conv, route_key, model, u,
            status=status, wall_ms=wall_ms,
            ttft_ms=ttft if ttft is not None else round(wall_ms, 1),
            cost_usd=float(cost), finish_reason=finish_reason, had_tool_calls=had_tool_calls,
        )
        _log(f"[{route_key}] {model} in={u['in']} cached={u['cached']} out={u['out']} "
             f"${float(cost):.6f} ({wall_ms:.0f}ms){(' ts' if (fp or {}).get('prefix_ts') else '')}")


def main():
    # 自己写日志：不依赖启动方 stdout 重定向，便于用 WMI 脱离父进程树启动。
    log_path = os.environ.get("OC_LOG_FILE") or os.path.join(HERE, "cloud-gw.out")
    try:
        sys.stdout = open(log_path, "a", encoding="utf-8", buffering=1)
        sys.stderr = sys.stdout
    except Exception:
        pass
    restored = _load_conv_state_from_receipts()
    info = ", ".join(f"{k}->{v['host']}{v['prefix']}" for k, v in ROUTES.items())
    keys = ", ".join(f"{k}:{'yes' if load_key(v['key_env']) else 'MISSING'}" for k, v in ROUTES.items())
    _log(f"multi gateway on {LISTEN} | {info} | {keys} | "
         f"proxy={proxy_label()} inject={INJECT} pressure_relief={PRESSURE_RELIEF} restored_calls={restored} debug_prefix={DEBUG_PREFIX} budget={DAILY_USD}")
    srv = ThreadingHTTPServer(LISTEN, Handler)
    srv.daemon_threads = True
    threading.Thread(target=warmup_upstreams, name="cloud-gw-warmup", daemon=True).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()


