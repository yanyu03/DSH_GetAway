#!/usr/bin/env python3
"""GW-MACRO: Empirical Macro-Controller for DSH 8799 Gateway.

Derived from 10 controlled DeepSWE / NVMTL stress tests on DeepSeek-V4.1-Flash:
  1. Default-low effort lock (prevents greenfield/execution overthinking & typos);
     temporarily unlocks `high` only when stuck (consecutive_errors >= 2).
  2. Latest-only tool_result spill & truncation (preserves 100% of historical
     KV Cache prefix while preventing 50K-210K context snowballs).
  3. Think-Death Defibrillator: if upstream ends with finish_reason="length"
     without emitting tool_calls, arms 1-turn thinking=disabled recovery.
  4. Verify-Gate & asymmetric plaintext feedback (no opaque/encrypted codes
     that trigger paranoia loops).
  5. Telemetry & live snapshot via GET /macro/status + macro-ctrl.jsonl.
"""
import os
import re
import json
import time
import hashlib
import threading

GW_DIR = os.path.dirname(os.path.abspath(__file__))
MACRO_ENABLED = os.environ.get("GW_MACRO_CTRL", "1").strip().lower() not in ("0", "false", "no", "off")
FORCE_LOW = os.environ.get("GW_MACRO_FORCE_LOW", "1").strip().lower() not in ("0", "false", "no", "off")
DEFIB_ENABLED = os.environ.get("GW_MACRO_DEFIB", "1").strip().lower() not in ("0", "false", "no", "off")
VERIFY_GATE = os.environ.get("GW_MACRO_VERIFY_GATE", "1").strip().lower() not in ("0", "false", "no", "off")

TOOL_SPILL_NORMAL = int(os.environ.get("GW_MACRO_TOOL_SPILL_BYTES", "12288"))
TOOL_SPILL_TIGHT = int(os.environ.get("GW_MACRO_TOOL_SPILL_TIGHT", "4096"))
TOOL_SPILL_WIDE = int(os.environ.get("GW_MACRO_TOOL_SPILL_WIDE", "20480"))
SPILL_DIR = os.environ.get("GW_MACRO_SPILL_DIR", os.path.join(GW_DIR, "tool-spill"))
MACRO_LOG = os.environ.get("GW_MACRO_LOG", os.path.join(GW_DIR, "macro-ctrl.jsonl"))

MACRO_MARK = "[GW-MACRO]"
_LOCK = threading.Lock()
_STATE = {}

_MUTATING_HINTS = ("write", "edit", "patch", "replace", "delete", "remove", "create", "mv", "cp")
_VERIFY_HINTS = ("test", "pytest", "clang", "make", "build", "lint", "check", "verify", "diff", "gate")
_ERR_PAT = re.compile(
    r'(exit[_\s]?code\s*[:=]\s*[1-9]|Command exited with code [1-9]|Traceback \(most recent call last\)|^fatal:|FAILED\s*\(|AssertionError|SIGABRT|SIGSEGV)',
    re.I | re.M,
)
_PASS_PAT = re.compile(r'(exit[_\s]?code\s*[:=]\s*0|Command exited with code 0|ALL[_ ]TESTS[_ ]PASSED|\bPASS\b|0 leaks for 0 total)', re.I)
DEFIB_MAX_CONTEXT_TOKENS = int(os.environ.get("GW_MACRO_DEFIB_MAX_CTX", "32000"))
MAX_STUCK_HIGH_STREAK = int(os.environ.get("GW_MACRO_MAX_STUCK_HIGH", "2"))


def _get_state(conv: str) -> dict:
    ck = str(conv or "default")[-8:]
    st = _STATE.get(ck)
    if st is None:
        st = {
            "conv_key": ck,
            "W": 1.00,
            "steps": 0,
            "spills": 0,
            "defibs": 0,
            "draft_signals": 0,
            "verify_nudges": 0,
            "effort_locks": 0,
            "cache_miss_shocks": 0,
            "consecutive_errors": 0,
            "stuck_high_streak": 0,
            "last_in_tokens": 0,
            "defib_armed": False,
            "draft_signal_armed": False,
            "last_mode": "normal",
            "last_effort": None,
            "last_ts": time.time(),
            "last_model": "",
        }
        _STATE[ck] = st
    return st


def _append_log(ev: dict):
    try:
        ev["ts"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        with open(MACRO_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(ev, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _spill_text(text: str, limit: int, ck: str) -> tuple[str, bool, str]:
    if not isinstance(text, str) or len(text.encode("utf-8", "ignore")) <= limit:
        return text, False, ""
    try:
        os.makedirs(SPILL_DIR, exist_ok=True)
        h = hashlib.sha1(f"{ck}:{time.time()}:{len(text)}".encode()).hexdigest()[:10]
        sp = os.path.join(SPILL_DIR, f"spill_{ck}_{h}.log")
        with open(sp, "w", encoding="utf-8") as f:
            f.write(text)
    except Exception:
        sp = "(spill write failed)"
    head_n = max(512, int(limit * 0.35))
    tail_n = max(1024, int(limit * 0.55))
    folded = (
        f"{text[:head_n]}\n\n"
        f"{MACRO_MARK}[工具输出已折叠: 原长={len(text)}字符, 视野上限={limit}B, 完整落盘={sp} — 请按行切片读取，切勿盲读全文]\n\n"
        f"{text[-tail_n:]}"
    )
    return folded, True, sp


def _latest_tool_result_ref(req: dict, protocol: str):
    """Locate ONLY the latest tool_result container (never touches earlier history -> preserves KV Cache)."""
    if protocol == "anthropic":
        msgs = req.get("messages")
        if not isinstance(msgs, list) or not msgs:
            return None
        last = msgs[-1]
        if isinstance(last, dict) and last.get("role") == "user" and isinstance(last.get("content"), list):
            for blk in reversed(last["content"]):
                if isinstance(blk, dict) and blk.get("type") == "tool_result":
                    return ("anthropic_block", blk)
        return None
    if protocol == "responses":
        inp = req.get("input")
        if not isinstance(inp, list) or not inp:
            return None
        last = inp[-1]
        if isinstance(last, dict) and last.get("type") == "function_call_output":
            return ("responses_item", last)
        return None
    # OpenAI chat/completions
    msgs = req.get("messages")
    if not isinstance(msgs, list) or not msgs:
        return None
    last = msgs[-1]
    if isinstance(last, dict) and last.get("role") == "tool":
        return ("openai_msg", last)
    return None


def _get_ref_text(ref) -> str:
    kind, obj = ref
    if kind == "openai_msg":
        c = obj.get("content")
        return c if isinstance(c, str) else ""
    if kind == "responses_item":
        c = obj.get("output")
        return c if isinstance(c, str) else ""
    if kind == "anthropic_block":
        c = obj.get("content")
        if isinstance(c, str):
            return c
        if isinstance(c, list):
            return "\n".join(str(x.get("text") or "") for x in c if isinstance(x, dict))
    return ""


def _set_ref_text(ref, new_text: str):
    kind, obj = ref
    if kind == "openai_msg":
        obj["content"] = new_text
    elif kind == "responses_item":
        obj["output"] = new_text
    elif kind == "anthropic_block":
        if isinstance(obj.get("content"), str) or obj.get("content") is None:
            obj["content"] = new_text
        elif isinstance(obj.get("content"), list):
            obj["content"] = [{"type": "text", "text": new_text}]


def _append_ref_tail(ref, note: str) -> bool:
    cur = _get_ref_text(ref)
    if MACRO_MARK in cur:
        return False
    kind, obj = ref
    if kind == "anthropic_block" and isinstance(obj.get("content"), list):
        obj["content"].append({"type": "text", "text": note.strip()})
        return True
    _set_ref_text(ref, cur + note)
    return True


def _turn_mutation_unverified(req: dict, protocol: str) -> int:
    """Count mutating tool calls in the current turn since the last verification call."""
    msgs = req.get("messages") if protocol != "responses" else req.get("input")
    if not isinstance(msgs, list) or not msgs:
        return 0
    # Scan backwards to current user turn
    unverified_muts = 0
    for m in reversed(msgs):
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        if protocol == "anthropic":
            if role == "user":
                c = m.get("content")
                if not (isinstance(c, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in c)):
                    break
            elif role == "assistant" and isinstance(m.get("content"), list):
                for b in reversed(m["content"]):
                    if isinstance(b, dict) and b.get("type") == "tool_use":
                        nm = str(b.get("name") or "").lower()
                        inp_s = str(b.get("input") or "").lower()
                        if any(v in nm or v in inp_s for v in _VERIFY_HINTS):
                            return unverified_muts
                        if any(mh in nm for mh in _MUTATING_HINTS):
                            unverified_muts += 1
        elif protocol == "openai":
            if role == "user":
                break
            if role == "assistant" and isinstance(m.get("tool_calls"), list):
                for tc in reversed(m["tool_calls"]):
                    fn = (tc.get("function") or {}) if isinstance(tc, dict) else {}
                    nm = str(fn.get("name") or "").lower()
                    args_s = str(fn.get("arguments") or "").lower()
                    if any(v in nm or v in args_s for v in _VERIFY_HINTS):
                        return unverified_muts
                    if any(mh in nm for mh in _MUTATING_HINTS):
                        unverified_muts += 1
    return unverified_muts


def apply_pre_request(req: dict, protocol: str, conv: str, model: str, headers=None) -> dict:
    """Apply GW-MACRO pre-request controls. Fail-open, zero KV-cache prefix mutation."""
    if not MACRO_ENABLED:
        return {"macro_enabled": False}
    headers = headers or {}
    if str(headers.get("x-gw-no-macro") or "").strip().lower() in ("1", "true", "yes"):
        return {"macro_enabled": False, "macro_bypassed": True}

    is_ds = "deepseek" in str(model or "").lower()
    with _LOCK:
        st = _get_state(conv)
        st["steps"] += 1
        st["last_ts"] = time.time()
        st["last_model"] = str(model or "")
        w = st["W"]
        view_limit = TOOL_SPILL_TIGHT if w < 0.80 else (TOOL_SPILL_WIDE if w > 1.20 else TOOL_SPILL_NORMAL)

        spilled = False
        spill_path = ""
        verify_nudged = False
        defib_fired = False
        effort_set = None
        notes = []

        # 1. Inspect latest tool_result (if any): update error/pass streaks + fold oversized output
        ref = _latest_tool_result_ref(req, protocol)
        if ref is not None:
            txt = _get_ref_text(ref)
            if txt:
                if _ERR_PAT.search(txt) and not _PASS_PAT.search(txt):
                    st["consecutive_errors"] += 1
                    st["W"] = round(max(0.40, st["W"] - 0.08), 2)
                elif _PASS_PAT.search(txt):
                    st["consecutive_errors"] = 0
                    st["stuck_high_streak"] = 0
                    st["W"] = round(min(2.00, st["W"] + 0.12), 2)
                else:
                    # Clean non-error tool turn: decay error streak & mean-revert W gently toward 1.00
                    if st["consecutive_errors"] > 0:
                        st["consecutive_errors"] = max(0, st["consecutive_errors"] - 1)
                    if st["W"] < 1.00:
                        st["W"] = round(min(1.00, st["W"] + 0.03), 2)
                folded, spilled, spill_path = _spill_text(txt, view_limit, st["conv_key"])
                if spilled:
                    _set_ref_text(ref, folded)
                    st["spills"] += 1

            # 2. Verify-Gate: remind after >=2 mutating edits without running verification
            if VERIFY_GATE:
                unv = _turn_mutation_unverified(req, protocol)
                if unv >= 2:
                    st["verify_nudges"] += 1
                    verify_nudged = True
                    notes.append(f"已连续修改 {unv} 次尚未运行验证，请尽快执行编译/单测核验真值后再继续。")

        # 3. Think-Death Defibrillator (fires once if previous turn died in <think> at length limit)
        #    KV-Cache Shield: NEVER toggle thinking=disabled on long contexts (>32K), which busts KV Cache!
        if DEFIB_ENABLED and st["defib_armed"] and is_ds:
            st["defib_armed"] = False
            st["defibs"] += 1
            defib_fired = True
            if st.get("last_in_tokens", 0) > DEFIB_MAX_CONTEXT_TOKENS:
                st["last_mode"] = "defib_nudge_only"
                if protocol == "openai":
                    req["reasoning_effort"] = "low"
                effort_set = "low(defib_cache_shield)"
                notes.append("上轮思考撞穿 max_tokens 未落刀；为保护长上下文 KV Cache 未切换思考模式，请本轮精简思考并直接落刀最小可执行动作。")
            else:
                st["last_mode"] = "defib_chat"
                if protocol == "openai":
                    req["thinking"] = {"type": "disabled"}
                    req["reasoning_effort"] = "low"
                    effort_set = "chat(defib)"
                elif protocol == "anthropic":
                    req["thinking"] = {"type": "disabled"}
                    effort_set = "chat(defib)"
                notes.append("上轮思考撞穿 max_tokens 未落刀，本轮已临时关闭思考除颤，请直接输出最小可执行动作。")

        # 3b. No-Draft Positive Signal: if previous step wrote a massive draft in thought,
        #     give a gentle tail signal without touching thinking mode or KV-Cache prefix.
        if st.get("draft_signal_armed") and is_ds and not defib_fired:
            st["draft_signal_armed"] = False
            st["draft_signals"] = int(st.get("draft_signals") or 0) + 1
            notes.append("上轮思考已充分；本轮无需在思考里提前默写完整代码或方案草稿，直接落盘或调工具，网关会立刻返回真实编译/运行信号。")

        # 4. Default-low effort lock on DeepSeek (only unlock `high` when genuinely stuck, capped at 2 turns)
        elif FORCE_LOW and is_ds and protocol == "openai":
            explicit_hdr = (headers.get("x-gw-effort") or "").strip().lower()
            if explicit_hdr in ("low", "high", "max"):
                req["reasoning_effort"] = explicit_hdr
                effort_set = explicit_hdr
                st["last_mode"] = f"explicit_{explicit_hdr}"
            elif "reasoning_effort" not in req:
                if st["consecutive_errors"] >= 2 and st["stuck_high_streak"] < MAX_STUCK_HIGH_STREAK:
                    req["reasoning_effort"] = "high"
                    effort_set = "high(stuck_boost)"
                    st["stuck_high_streak"] += 1
                    st["last_mode"] = "stuck_high"
                else:
                    req["reasoning_effort"] = "low"
                    effort_set = "low(macro_lock)"
                    st["effort_locks"] += 1
                    st["stuck_high_streak"] = 0
                    st["last_mode"] = "lean_low"

        st["last_effort"] = effort_set
        if notes and ref is not None:
            _append_ref_tail(ref, f"\n\n{MACRO_MARK} W={st['W']:.2f} | " + " ".join(notes))

        tel = {
            "macro_enabled": True,
            "macro_W": st["W"],
            "macro_mode": st["last_mode"],
            "macro_effort": effort_set,
            "macro_spilled": spilled,
            "macro_defib": defib_fired,
            "macro_verify_nudge": verify_nudged,
            "macro_view_limit": view_limit,
        }
    if spilled or defib_fired or verify_nudged:
        _append_log({"event": "pre", "conv": str(conv or "")[-8:], **tel, "spill_path": spill_path})
    return tel


def record_post_response(conv: str, model: str, route_key: str, u: dict,
                         finish_reason: str = "", had_tool_calls: bool = False):
    """Update W and arm Defibrillator if upstream hit length-truncation without tool calls."""
    if not MACRO_ENABLED:
        return
    in_tok = int(u.get("in") or 0)
    out_tok = int(u.get("out") or 0)
    unc_tok = int(u.get("unc") or 0)
    hit = (int(u.get("cached") or 0) / in_tok) if in_tok else 0.0

    with _LOCK:
        st = _get_state(conv)
        st["last_ts"] = time.time()
        st["last_in_tokens"] = in_tok
        ev_flags = []

        # Detect 50x cache-miss shock
        if unc_tok >= 10000 and hit < 0.25:
            st["cache_miss_shocks"] += 1
            ev_flags.append(f"cache_miss_shock({unc_tok})")

        # Detect Think-Death (finish_reason == length/max_tokens, huge output, no tool calls)
        if finish_reason in ("length", "max_tokens") and not had_tool_calls and out_tok >= 3500:
            st["defib_armed"] = True
            st["W"] = round(max(0.40, st["W"] - 0.20), 2)
            ev_flags.append(f"think_death_armed(out={out_tok})")
        elif out_tok >= 5000 and not had_tool_calls:
            st["W"] = round(max(0.40, st["W"] - 0.10), 2)
            st["draft_signal_armed"] = True
            ev_flags.append(f"high_out_bloat(out={out_tok})")
        elif out_tok >= 6000 or int(u.get("reasoning") or 0) >= 4500:
            st["draft_signal_armed"] = True
            ev_flags.append(f"draft_in_thought_signal(out={out_tok},r={int(u.get('reasoning') or 0)})")

        w_now = st["W"]
    if ev_flags:
        _append_log({
            "event": "post", "conv": str(conv or "")[-8:], "route": route_key,
            "model": model, "W": w_now, "in": in_tok, "unc": unc_tok, "out": out_tok,
            "cache_hit": round(hit, 4), "finish_reason": finish_reason, "flags": ev_flags,
        })


def macro_snapshot() -> dict:
    now = time.time()
    with _LOCK:
        items = sorted(_STATE.values(), key=lambda x: x["last_ts"], reverse=True)[:20]
        sessions = [dict(x, idle_s=round(max(0.0, now - x["last_ts"]), 1)) for x in items]
    return {
        "enabled": MACRO_ENABLED,
        "config": {
            "force_low": FORCE_LOW,
            "defib_enabled": DEFIB_ENABLED,
            "verify_gate": VERIFY_GATE,
            "tool_spill_bytes": {
                "tight": TOOL_SPILL_TIGHT,
                "normal": TOOL_SPILL_NORMAL,
                "wide": TOOL_SPILL_WIDE,
            },
            "log_path": MACRO_LOG,
        },
        "sessions": sessions,
    }
