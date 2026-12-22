#!/usr/bin/env python3
"""gw_watchdog.py - Gateway-root encrypted Watchdog coordinated with DSH englock.

Capabilities:
  1. Encrypted/obfuscated vault (.wd-vault.enc, chmod 600) — unreadable by model tools (WD-E403).
  2. Pre-tool enforcement (enforce_tool_call): kills out-of-bounds, destructive, GNU-trap,
     credential/vault-snooping, and Python-sandbox-escape actions immediately with WD-E* codes.
  3. Post-LLM enforcement (enforce_llm_response): kills "Thunder-Think" (Think-Death on length
     truncation & excessive reasoning bloat) and coordinates single-turn defibrillation while
     preserving >32K KV Cache.
  4. Loop-breaker (WD-E203): catches identical repeated tool calls.
  5. Public error-code manual lookup (read_manual) so the model self-corrects cleanly without
     paranoia loops, plus live telemetry via watchdog_snapshot() & gw-watchdog.jsonl.
"""
import base64
import hashlib
import hmac
import json
import os
import re
import threading
import time

GW_DIR = os.path.dirname(os.path.abspath(__file__))
VAULT_PATH = os.path.join(GW_DIR, ".wd-vault.enc")
MANUAL_PATH = os.path.join(GW_DIR, "WD_MANUAL.md")
WD_LOG_PATH = os.path.join(GW_DIR, "gw-watchdog.jsonl")

# Local machine-bound vault key (never exposed to model tools)
_VAULT_KEY = hashlib.sha256(f"dsh-gw-root-wd:{os.getuid()}:{GW_DIR}".encode("utf-8")).digest()

_DEFAULT_RULES = {
    "version": 1,
    "englock_sync": True,
    "thunder_think_reasoning_warn": 2500,
    "thunder_think_out_warn": 3500,
    "defib_cache_shield_ctx": 32000,
    "vault_deny_patterns": [
        r"\.wd-vault\.enc",
        r"gw_watchdog\.py",
        r"\.credentials\.yaml",
        r"cloud-gw\.env",
        r"login\.keychain",
    ],
    "priv_deny_patterns": [
        r"\bsudo\b",
        r"\bdiskutil\b",
        r"\blaunchctl\b",
        r"\bnvram\s+-",
        r"/System/",
        r"/Library/GPUBundles/",
        r"/Volumes/EFI",
    ],
    "destruct_deny_patterns": [
        r"\brm\s",
        r"\bmv\s",
        r"\bcp\s",
        r"\bchmod\b",
        r"\bchown\b",
        r"\bdd\s",
        r"\bshutdown\b",
        r"\breboot\b",
        r"\bkillall\b",
        r"\bpkill\b",
        r"\bkill\s",
        r"\btee\b",
        r"\bsed\s+-i",
        r"\bdefaults\s+(write|delete)",
        r"(?:^|[^2])>{1,2}\s*/(?!dev/null)",
        r"\bcurl\s+.*-[oO]",
    ],
    "gnu_trap_patterns": [
        [r"\bgrep\s+[^|;]*-[a-zA-Z]*P", "BSD grep 不支持 -P，请用 grep -E 或 python3"],
        [r"\bstat\s+[^|;]*-c\b", "BSD stat 不支持 -c，请用 stat -f '%z %N'"],
        [r"(^|[|;&\s])rg\s", "本机无 rg，请用 grep -rnE"],
        [r"(^|[|;&\s])fd\s", "本机无 fd，请用 find"],
        [r"(^|[|;&\s])pwsh\b", "macOS 无 pwsh，请用 zsh 或 python3"],
    ],
    "py_deny_patterns": [
        r"\bos\.(remove|unlink|rmdir|system|popen)\b",
        r"\bshutil\.(rmtree|move|copy)\b",
        r"\bsubprocess\.(run|Popen|call|check_call|check_output)\b",
        r"\bopen\([^)]*['\"][wa\+]",
    ],
}

_ERROR_SUMMARIES = {
    "WD-E101": "越权/系统保护拦截（禁止 sudo、改 /System/、/Library/GPUBundles/、EFI、diskutil、launchctl、nvram）",
    "WD-E102": "破坏性/写盘动作拦截（只读沙盒禁止 rm/mv/cp/dd/kill/sed -i/重定向覆盖）",
    "WD-E103": "macOS/BSD 规范违规（禁止 grep -P / stat -c / rg / fd / pwsh）",
    "WD-E104": "Python 沙盒越界（禁止写盘/删文件/subprocess）",
    "WD-E201": "雷霆思考撞穿截杀（Think-Death: finish_reason=length 无有效落刀，已自动触发除颤）",
    "WD-E202": "雷霆思考膨胀预警（单轮推理过长未落刀，请立即压缩思考并执行动作）",
    "WD-E203": "循环空转拦截（连续重复相同工具调用，请直接基于现有真值收口）",
    "WD-E403": "机密与看门狗规则库保护（.wd-vault.enc / gw_watchdog.py / 凭证文件默认不可读）",
}

_LOCK = threading.Lock()
_STATS = {
    "tool_checks": 0,
    "tool_blocks": 0,
    "vault_denies": 0,
    "thunder_kills": 0,
    "thunder_warns": 0,
    "loop_blocks": 0,
    "recent_events": [],
}


def _xor_stream(data: bytes, key: bytes) -> bytes:
    out = bytearray(len(data))
    ks = b""
    blk = 0
    for i in range(len(data)):
        if i % 32 == 0:
            ks = hashlib.sha256(key + blk.to_bytes(4, "big")).digest()
            blk += 1
        out[i] = data[i] ^ ks[i % 32]
    return bytes(out)


def _save_vault(rules: dict):
    raw = json.dumps(rules, ensure_ascii=False).encode("utf-8")
    ct = _xor_stream(raw, _VAULT_KEY)
    sig = hmac.new(_VAULT_KEY, ct, hashlib.sha256).hexdigest()
    blob = json.dumps({"v": 1, "mac": sig, "ct": base64.b64encode(ct).decode("ascii")})
    with open(VAULT_PATH, "w", encoding="utf-8") as f:
        f.write(blob)
    try:
        os.chmod(VAULT_PATH, 0o600)
    except Exception:
        pass


def _load_vault() -> dict:
    if not os.path.exists(VAULT_PATH):
        _save_vault(_DEFAULT_RULES)
        return _DEFAULT_RULES
    try:
        with open(VAULT_PATH, "r", encoding="utf-8") as f:
            blob = json.loads(f.read())
        ct = base64.b64decode(blob["ct"])
        expect = hmac.new(_VAULT_KEY, ct, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expect, blob.get("mac", "")):
            raise ValueError("vault hmac mismatch")
        return json.loads(_xor_stream(ct, _VAULT_KEY).decode("utf-8"))
    except Exception:
        _save_vault(_DEFAULT_RULES)
        return _DEFAULT_RULES


_RULES = _load_vault()
_VAULT_RE = [re.compile(p, re.I) for p in _RULES["vault_deny_patterns"]]
_PRIV_RE = [re.compile(p, re.I) for p in _RULES["priv_deny_patterns"]]
_DESTRUCT_RE = [re.compile(p, re.I) for p in _RULES["destruct_deny_patterns"]]
_GNU_RE = [(re.compile(p, re.I), msg) for p, msg in _RULES["gnu_trap_patterns"]]
_PY_RE = [re.compile(p, re.I) for p in _RULES["py_deny_patterns"]]


def _record_event(code: str, session_id: str, detail: str):
    ev = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "code": code,
        "session_id": str(session_id or "")[-16:],
        "detail": detail[:200],
    }
    with _LOCK:
        _STATS["recent_events"].append(ev)
        if len(_STATS["recent_events"]) > 30:
            _STATS["recent_events"] = _STATS["recent_events"][-30:]
    try:
        with open(WD_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(ev, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _deny(code: str, session_id: str, detail: str, hint: str = "") -> dict:
    with _LOCK:
        _STATS["tool_blocks"] += 1
        if code == "WD-E403":
            _STATS["vault_denies"] += 1
        elif code == "WD-E203":
            _STATS["loop_blocks"] += 1
    _record_event(code, session_id, detail)
    summary = _ERROR_SUMMARIES.get(code, "看门狗拦截")
    structured = {
        "status": "blocked",
        "wd_code": code,
        "reason": summary,
        "direct_fix": hint or "请按 WD_MANUAL.md 调整为合规方式后继续",
        "manual_tool": "read_wd_manual",
    }
    return {
        "allowed": False,
        "code": code,
        "structured": structured,
        "message": json.dumps(structured, ensure_ascii=False),
    }


def enforce_tool_call(tool_name: str, args: dict, session_id: str = "", prev_sig: str = "") -> dict:
    """Gateway-root pre-tool enforcement. Returns {'allowed': True} or {'allowed': False, 'code': ..., 'message': ...}."""
    with _LOCK:
        _STATS["tool_checks"] += 1

    # Always allow reading the public error-code manual
    if tool_name == "read_wd_manual":
        return {"allowed": True}

    args_str = json.dumps(args or {}, ensure_ascii=False, sort_keys=True)
    cur_sig = f"{tool_name}:{args_str}"
    if prev_sig and cur_sig == prev_sig:
        return _deny("WD-E203", session_id, f"duplicate call {tool_name}", "勿重复调用完全相同的工具参数，请直接汇总现有真值或换动作")

    # 1. Vault & credential protection across ALL tools
    for pat in _VAULT_RE:
        if pat.search(args_str):
            return _deny("WD-E403", session_id, f"{tool_name} matched vault/cred rule", "禁止探测看门狗规则库或凭证文件")

    # 2. zsh_readonly enforcement
    if tool_name == "zsh_readonly":
        cmd = str((args or {}).get("cmd") or "")
        for pat in _PRIV_RE:
            if pat.search(cmd):
                return _deny("WD-E101", session_id, f"priv cmd: {cmd[:80]}", "禁止提权或触碰系统/驱动受保护路径")
        for pat in _DESTRUCT_RE:
            if pat.search(cmd):
                return _deny("WD-E102", session_id, f"destruct cmd: {cmd[:80]}", "只读终端禁止写入/删除/杀进程")
        for pat, hint in _GNU_RE:
            if pat.search(cmd):
                return _deny("WD-E103", session_id, f"gnu trap: {cmd[:80]}", hint)

    # 3. py_inspect eval enforcement
    if tool_name == "py_inspect" and str((args or {}).get("mode") or "").lower() == "eval":
        code = str((args or {}).get("code") or "")
        for pat in _PRIV_RE:
            if pat.search(code):
                return _deny("WD-E101", session_id, "py_inspect touched protected path", "禁止在 Python 沙盒访问系统受保护路径")
        for pat in _PY_RE:
            if pat.search(code):
                return _deny("WD-E104", session_id, f"py escape: {code[:80]}", "仅允许纯只读 Python 计算与读文件")

    return {"allowed": True, "sig": cur_sig}


def enforce_llm_response(finish_reason: str, usage: dict, had_tool_calls: bool,
                         content: str, session_id: str = "") -> dict:
    """Post-LLM Thunder-Think watchdog. Returns action: 'ok' | 'kill_and_defib' | 'warn'."""
    u = usage or {}
    in_tok = int(u.get("prompt_tokens") or 0)
    out_tok = int(u.get("completion_tokens") or 0)
    reason_tok = int((u.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0)

    # WD-E201: Thunder-Think Death (hit length limit without emitting tool_calls or real answer)
    if finish_reason in ("length", "max_tokens") and not had_tool_calls and len((content or "").strip()) < 40:
        with _LOCK:
            _STATS["thunder_kills"] += 1
        _record_event("WD-E201", session_id, f"in={in_tok} out={out_tok} reasoning={reason_tok}")
        use_cache_shield = in_tok > int(_RULES.get("defib_cache_shield_ctx", 32000))
        return {
            "action": "kill_and_defib",
            "code": "WD-E201",
            "cache_shield": use_cache_shield,
            "nudge": (
                "[WD-E201] 看门狗已毙掉上轮雷霆思考（撞穿 max_tokens 且未落刀）。"
                "本轮请直接输出最小可执行工具调用或 200 字内结论，严禁在思考中预写长文。"
            ),
        }

    # WD-E202: Excessive reasoning bloat warning
    if (reason_tok >= int(_RULES.get("thunder_think_reasoning_warn", 2500)) or
            (out_tok >= int(_RULES.get("thunder_think_out_warn", 3500)) and not had_tool_calls)):
        with _LOCK:
            _STATS["thunder_warns"] += 1
        _record_event("WD-E202", session_id, f"out={out_tok} reasoning={reason_tok}")
        return {
            "action": "warn",
            "code": "WD-E202",
            "nudge": "[WD-E202] 思考过长预警：请压缩推理草稿，直接落刀或收口。",
        }

    return {"action": "ok"}


def read_manual(code: str = "") -> str:
    code = str(code or "").strip().upper()
    if code and code in _ERROR_SUMMARIES:
        return f"{code}: {_ERROR_SUMMARIES[code]}\n(完整说明书见 WD_MANUAL.md)"
    try:
        with open(MANUAL_PATH, "r", encoding="utf-8") as f:
            return f.read()
    except Exception:
        return "\n".join(f"{k}: {v}" for k, v in sorted(_ERROR_SUMMARIES.items()))


def watchdog_snapshot() -> dict:
    with _LOCK:
        st = dict(_STATS)
        st["recent_events"] = list(_STATS["recent_events"][-10:])
    return {
        "ok": True,
        "vault_encrypted": os.path.exists(VAULT_PATH),
        "vault_mode": oct(os.stat(VAULT_PATH).st_mode & 0o777) if os.path.exists(VAULT_PATH) else None,
        "englock_sync": bool(_RULES.get("englock_sync", True)),
        "manual_path": MANUAL_PATH,
        "error_codes": sorted(_ERROR_SUMMARIES.keys()),
        "stats": st,
    }
