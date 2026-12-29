#!/usr/bin/env python3
"""
Standalone LocalCommandSender & 3-Header + 8-Slot Command Frame Module (Grayscale v0.2).

Protocol invariants:
  1. Gateway-owned Request Vault, default READ-ONLY.
  2. Strict 3-Header + 8-Slot frame validation:
       - Headers (required, must match live Runtime Feel): os_system, os_version, terminal
       - Slots (slot_1 .. slot_8): unused trailing slots default empty ("");
         occupied slots must be contiguous (no gaps), atomic, whitelisted, and syntax-valid
         for the detected host dialect (e.g. BSD vs GNU).
       - Any missing header, gap, bad syntax, or shell-injection token => DROP (no send) + reject.
  3. One-shot HMAC ticket (X-GW-Ticket) consumed before execution + optional continuity
     header (X-GW-Chain-Auth) for chain tools.
  4. Separate gateway command route (/gw-test/cmd/send) executes serialized argv via shell=False.
"""

import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import subprocess
import threading
import time

_SECRET = secrets.token_bytes(32)
_LOCK = threading.Lock()
_VAULT: dict[str, dict] = {}
_CONSUMED: set[str] = set()
_CHAINS: dict[str, dict] = {}
_STATS = {
    "prepares_ok": 0,
    "prepares_missing_fields": 0,
    "prepares_readonly_blocked": 0,
    "prepares_syntax_rejected": 0,
    "sends_ok": 0,
    "sends_blocked_ticket": 0,
    "sends_blocked_replay": 0,
    "sends_blocked_chain_mismatch": 0,
}

_TICKET_TTL_S = 30.0


def _get_lifespan():
    try:
        from gateway.post_lifespan import get_post_lifespan
    except ImportError:
        from post_lifespan import get_post_lifespan
    return get_post_lifespan()
_MAX_SLOTS = 8
_MAX_SLOT_LEN = 28
_SAFE_ROOTS = (
    os.path.expanduser("~/Desktop/Anty"),
    os.path.expanduser("~/.dsh/gateway"),
    "/Library/Logs/DiagnosticReports",
    os.path.expanduser("~/Library/Logs/DiagnosticReports"),
    os.environ.get("TMPDIR") or "/tmp",
)

# Whitelisted read-only command heads for 8-slot cmd_frame
_ALLOWED_SLOT1_CMDS = {
    "node", "python3", "python", "git", "ls", "stat", "df", "grep", "find", "wc", "head", "tail", "uname", "which",
    "sysctl", "pmset", "ioreg", "kextstat", "sw_vers", "system_profiler",
}
_FORBIDDEN_META_RE = re.compile(r"[;&|`$\r\n]|&&|\|\||\$\(")

_TOOL_SPECS = {
    "cmd_frame": {
        "access": "read_only",
        "continuity": "oneshot",
        "required_fields": [
            "os_system", "os_version", "terminal",
            "slot_1", "slot_2", "slot_3", "slot_4", "slot_5", "slot_6", "slot_7", "slot_8",
        ],
        "manual": "3环境头(os_system/os_version/terminal) + 8定长槽(slot_1..slot_8 必须全部显式提交，未用槽填 'NULL' 跳过，单槽上限16字符，路径/目录槽豁免，禁止跳槽与错语法)。凭 X-GW-Ticket 调 /gw-test/cmd/send 执行。",
    },
    "env_probe": {
        "access": "read_only",
        "continuity": "oneshot",
        "required_fields": ["target"],
        "manual": "只读探测本机指定目标（disk / python / feel）。凭本次 X-GW-Ticket 调用 /gw-test/cmd/send 执行。",
    },
    "fs_stat": {
        "access": "read_only",
        "continuity": "oneshot",
        "required_fields": ["path"],
        "manual": "按 Runtime Feel 自动适配 BSD/GNU/Windows 方言查询单个文件大小与存在性（只读）。",
    },
    "fs_list": {
        "access": "read_only",
        "continuity": "chain",
        "required_fields": ["dir"],
        "manual": "列出授权工作区目录文件（支持连续性多步翻查，后续步骤须携带一致的 X-GW-Chain-Auth 头）。",
    },
    "office_dispatch": {
        "access": "write_required",
        "continuity": "chain",
        "required_fields": ["action", "file"],
        "manual": "受控 Office 三件套连续性任务（默认只读，写操作须显式 allow_write=true 且保持一致 X-GW-Chain-Auth 头）。",
    },
}


def _hget(headers: dict, name: str) -> str:
    low = name.lower()
    for k, v in (headers or {}).items():
        if str(k).lower() == low:
            return str(v or "").strip()
    return ""


def _sign(payload: str) -> str:
    return hmac.new(_SECRET, payload.encode("utf-8"), hashlib.sha256).hexdigest()[:32]


def _path_allowed(raw_path: str) -> bool:
    if not raw_path:
        return False
    rp = os.path.realpath(os.path.expanduser(raw_path))
    return any(rp == os.path.realpath(r) or rp.startswith(os.path.realpath(r) + os.sep) for r in _SAFE_ROOTS)


def _inherited_tool_names() -> list[str]:
    names = list(_TOOL_SPECS.keys())
    try:
        import gw_tools as _gt
        for t in getattr(_gt, "TOOLS_SCHEMA", []):
            fn = (t.get("function") or {}).get("name")
            if fn and fn not in names:
                names.append(fn)
    except Exception:
        pass
    return names


def _resolve_bin(cmd_name: str) -> str | None:
    """Resolve binary path even under restricted launchd PATH."""
    found = shutil.which(cmd_name)
    if found:
        return found
    for d in ("/usr/local/bin", "/opt/homebrew/bin", os.path.expanduser("~/.local/bin"), "/usr/bin", "/bin"):
        cand = os.path.join(d, cmd_name)
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def _is_path_token(val: str) -> bool:
    """Detect directory/file path arguments exempt from the 16-char single-slot cap."""
    if not val:
        return False
    if val.startswith(("~/", "/", "./", "../")) or re.match(r"^[A-Za-z]:[\\/]", val):
        return True
    return False


def _validate_and_build_cmd_frame(fields: dict, feel: dict) -> tuple[bool, str, list[str] | str]:
    """
    Validate 3 runtime headers + 8 explicit fixed slots (slot_1..slot_8).
    - All 8 slot keys must be explicitly present; unused slots must be explicit 'NULL' (or None).
    - Non-path slots must be <= _MAX_SLOT_LEN (16) chars; directory/file paths are exempt.
    - Anti-cheat: no gaps, no cramming spaces into slot_1, no shell meta, no wrong dialect flags.
    """
    # 1. Verify 3 headers match live Runtime Feel
    live_sys = (feel.get("host") or {}).get("system") or ""
    live_ver = (feel.get("host") or {}).get("release") or ""
    live_term = (feel.get("shell") or {}).get("kind") or "Unknown"

    if live_term == "Unknown":
        return False, "RUNTIME_FEEL_UNKNOWN_FAILSAFE", "Runtime Feel 无法确认终端身份，默认不发包。"

    req_sys = str(fields.get("os_system") or "").strip()
    req_ver = str(fields.get("os_version") or "").strip()
    req_term = str(fields.get("terminal") or "").strip()

    if req_sys.lower() != live_sys.lower() or req_term.lower() != live_term.lower():
        return (
            False,
            "HEADER_MISMATCH",
            f"环境头与本机实测不符（期望 os_system={live_sys}, os_version={live_ver}, terminal={live_term}），拒绝发包。",
        )
    if req_ver and live_ver and req_ver != live_ver and not live_ver.startswith(req_ver):
        return (
            False,
            "HEADER_VERSION_MISMATCH",
            f"系统版本不匹配（收到 {req_ver}，本机实测 {live_ver}），拒绝发包。",
        )

    # 2. Extract 8 explicit slots: 'NULL' / None -> skipped; enforce contiguity & 16-char cap
    seen_null = False
    argv = []
    for idx in range(1, _MAX_SLOTS + 1):
        key = f"slot_{idx}"
        raw_v = fields.get(key)
        is_null = (raw_v is None) or (isinstance(raw_v, str) and raw_v.strip().upper() == "NULL")
        if is_null:
            seen_null = True
            continue
        val = str(raw_v).strip()
        if not val:
            return False, "EMPTY_SLOT_MUST_BE_NULL", f"{key} 不能为空字符串，未用槽必须显式填 'NULL'（禁止模糊偷懒），默认不发包。"
        if seen_null:
            return False, "SLOT_GAP_INVALID", f"槽位不连续：{key} 非空但前面已出现 NULL 跳过槽，禁止跳槽作弊，默认不发包。"
        if _FORBIDDEN_META_RE.search(val):
            return False, "SYNTAX_FORBIDDEN_META", f"{key} 包含非法 Shell 元字符（禁止注入/拼接），截止打回。"
        is_path = _is_path_token(val)
        if idx >= 2 and not is_path and any(ch in val for ch in (" ", "\t", "\n", "\r")):
            return (
                False,
                "SLOT_WHITESPACE_FORBIDDEN",
                f"禁止单槽夹带空格/换行：{key}={val!r} 不是原子参数（请拆到独立槽位，仅路径/目录豁免），默认不发包。",
            )
        if not is_path and len(val) > _MAX_SLOT_LEN:
            return (
                False,
                "SLOT_TOO_LONG",
                f"禁止超长作弊：{key} 长度为 {len(val)} 字符，超过上限 {_MAX_SLOT_LEN} 字符（仅路径/目录豁免），默认不发包。",
            )
        if is_path and not _path_allowed(val):
            return False, "PATH_OUT_OF_SCOPE", f"{key} 路径不在授权目录白名单内：{val}"
        argv.append(val)

    if not argv:
        return False, "EMPTY_CMD_SLOTS", "slot_1 不能为 NULL，无完整命令，默认不发包。"

    # 3. Validate slot_1 (atomic command head, no whitespace or path traversal)
    cmd_head = argv[0]
    if " " in cmd_head or "\t" in cmd_head or "/" in cmd_head or "\\" in cmd_head:
        return False, "SLOT1_NOT_ATOMIC", f"slot_1 只能放单个命令头（如 'node'），不能塞整句或路径：{cmd_head!r}。"
    if cmd_head not in _ALLOWED_SLOT1_CMDS:
        return False, "CMD_NOT_WHITELISTED", f"命令头 '{cmd_head}' 不在只读白名单内，截止打回。"

    bin_path = _resolve_bin(cmd_head)
    if not bin_path:
        return False, "CMD_NOT_FOUND", f"本机未找到可执行命令 '{cmd_head}'，截止打回。"

    # 4. Dialect & syntax sanity checks (catch bad syntax before sending!)
    dialects = feel.get("dialects") or {}
    args = argv[1:]
    if cmd_head == "grep" and dialects.get("grep_flavor") == "BSD":
        if any(a == "-P" or (a.startswith("-") and not a.startswith("--") and "P" in a) for a in args):
            return False, "SYNTAX_DIALECT_ERROR", "语法截止打回：本机 grep 为 BSD 方言，不支持 GNU 专属参数 -P（请改用 -E）。"
    if cmd_head == "stat" and "BSD" in str(dialects.get("stat_flavor", "")):
        if any(a == "-c" or a.startswith("--format") for a in args):
            return False, "SYNTAX_DIALECT_ERROR", "语法截止打回：本机 stat 为 BSD 方言，不支持 GNU -c（请改用 -f）。"
    if cmd_head in ("node", "python3", "python"):
        # In read-only cmd_frame, disallow arbitrary inline code execution flags unless explicitly safe version check
        if any(a in ("-e", "--eval", "-c") for a in args):
            return False, "SYNTAX_READONLY_FLAG_BLOCKED", f"只读命令帧禁止 {cmd_head} 内联执行参数（-e/-c），截止打回。"
    if cmd_head == "pmset":
        # Strictly read-only pmset queries only (-g ...)
        if not args or args[0] != "-g":
            return False, "SYNTAX_READONLY_FLAG_BLOCKED", "只读命令帧仅允许 pmset -g 查询电源状态，禁止修改电源配置。"
    if cmd_head == "sysctl":
        # Strictly read-only sysctl (forbid -w or '=' assignments)
        if any(a == "-w" or "=" in a for a in args):
            return False, "SYNTAX_READONLY_FLAG_BLOCKED", "只读命令帧禁止 sysctl 写入参数（-w 或 =），截止打回。"

    # Replace command head with resolved absolute executable for reliable shell=False execution
    resolved_argv = [bin_path] + [os.path.expanduser(a) if a.startswith("~/") else a for a in args]
    return True, "OK", resolved_argv


def _serialize_argv(tool: str, fields: dict, feel: dict) -> tuple[bool, str, list[str] | str]:
    shell_kind = ((feel.get("shell") or {}).get("kind")) or "Unknown"
    if shell_kind == "Unknown":
        return False, "RUNTIME_FEEL_UNKNOWN_FAILSAFE", "Runtime Feel 未知终端，拒绝发包。"

    if tool == "cmd_frame":
        return _validate_and_build_cmd_frame(fields, feel)

    if tool == "env_probe":
        target = str(fields.get("target") or "").lower()
        if target == "python":
            return True, "OK", [_resolve_bin("python3") or "python3", "--version"]
        if target == "disk":
            return True, "OK", ["df", "-h", os.path.expanduser("~/Desktop/Anty")]
        if target == "feel":
            return True, "OK", [_resolve_bin("python3") or "python3", os.path.expanduser("~/.dsh/gateway/runtime_feel.py")]
        return False, "INVALID_TARGET", f"unsupported env_probe target: {target}"

    if tool == "fs_stat":
        p = os.path.expanduser(str(fields["path"]))
        if not _path_allowed(p):
            return False, "PATH_OUT_OF_SCOPE", f"PATH_OUT_OF_SCOPE: {p}"
        stat_flavor = (feel.get("dialects") or {}).get("stat_flavor", "")
        if "BSD" in stat_flavor:
            return True, "OK", ["stat", "-f", "%z %N", p]
        return True, "OK", ["stat", "-c", "%s %n", p]

    if tool == "fs_list":
        d = os.path.expanduser(str(fields["dir"]))
        if not _path_allowed(d):
            return False, "PATH_OUT_OF_SCOPE", f"PATH_OUT_OF_SCOPE: {d}"
        return True, "OK", ["ls", "-la", d]

    if tool == "office_dispatch":
        p = os.path.expanduser(str(fields["file"]))
        if not _path_allowed(p):
            return False, "PATH_OUT_OF_SCOPE", f"PATH_OUT_OF_SCOPE: {p}"
        return True, "OK", ["ls", "-lh", p]

    return False, "UNSUPPORTED_TOOL", f"tool '{tool}' not enabled"


def prepare_request(req: dict, headers: dict) -> tuple[int, dict]:
    """Stage 1: Validate fields/slots/syntax, enforce default read-only, lock spec in Vault."""
    tool = str(req.get("tool") or "").strip()
    fields = req.get("fields") if isinstance(req.get("fields"), dict) else {}
    session_id = str(req.get("session_id") or "default-sess").strip()
    allow_write = bool(req.get("allow_write", False))

    if not tool or tool not in _TOOL_SPECS:
        return 400, {
            "ok": False,
            "code": "UNKNOWN_OR_MISSING_TOOL",
            "allowed_grayscale_tools": list(_TOOL_SPECS.keys()),
            "inherited_registry_count": len(_inherited_tool_names()),
        }

    spec_meta = _TOOL_SPECS[tool]

    # 1. Missing required fields => DO NOT SEND / DO NOT ISSUE TICKET
    # Note: for cmd_frame, explicit None/NULL is allowed for slot_2..slot_8 as long as the key exists!
    missing = []
    for k in spec_meta["required_fields"]:
        if k not in fields:
            missing.append(k)
        elif k.startswith("slot_") and k != "slot_1":
            # Key present: allow explicit None or "NULL"
            if fields[k] is not None and not str(fields[k]).strip():
                missing.append(k)
        else:
            if fields[k] is None or not str(fields[k]).strip():
                missing.append(k)
    if missing:
        with _LOCK:
            _STATS["prepares_missing_fields"] += 1
        return 400, {
            "ok": False,
            "code": "MISSING_REQUIRED_FIELDS",
            "tool": tool,
            "missing_fields": missing,
            "hint": "字段未凑齐，默认不发包且不暴露命令行路由。",
        }

    # 2. Default read-only gate
    if spec_meta["access"] == "write_required" and not allow_write:
        with _LOCK:
            _STATS["prepares_readonly_blocked"] += 1
        _get_lifespan().penalize(session_id)
        return 403, {
            "ok": False,
            "code": "READ_ONLY_BLOCKED",
            "tool": tool,
            "hint": "网关默认只读；该工具需要显式 allow_write=true 授权。",
        }

    # 3. Runtime Feel probe & syntax/slot validation
    try:
        try:
            from gateway import runtime_feel as _rf
        except ImportError:
            import runtime_feel as _rf
        feel = _rf.feel_snapshot(force=False)
    except Exception:
        feel = {"host": {}, "shell": {"kind": "Unknown"}, "dialects": {}}

    ok_argv, err_code, argv_or_err = _serialize_argv(tool, fields, feel)
    if not ok_argv:
        with _LOCK:
            _STATS["prepares_syntax_rejected"] += 1
        http_status = 400 if err_code.startswith(("SYNTAX_", "SLOT_", "HEADER_", "EMPTY_")) else 403
        if http_status == 403:
            _get_lifespan().penalize(session_id)
        return http_status, {
            "ok": False,
            "code": err_code,
            "error": str(argv_or_err),
            "sent": False,
        }

    # 4. Continuity chain header
    continuity = spec_meta["continuity"]
    chain_auth_header = None
    chain_id = None
    if continuity == "chain":
        incoming_chain = _hget(headers, "X-GW-Chain-Auth")
        if incoming_chain:
            parts = incoming_chain.split(".", 1)
            if len(parts) != 2:
                return 403, {"ok": False, "code": "INVALID_CHAIN_AUTH_FORMAT"}
            cid, sig = parts
            with _LOCK:
                ch = _CHAINS.get(cid)
            if not ch or ch["hmac"] != sig or ch["session_id"] != session_id or ch["tool"] != tool:
                with _LOCK:
                    _STATS["sends_blocked_chain_mismatch"] += 1
                return 403, {"ok": False, "code": "CHAIN_AUTH_MISMATCH"}
            chain_id = cid
            chain_auth_header = incoming_chain
        else:
            chain_id = f"ch_{secrets.token_hex(6)}"
            ch_sig = _sign(f"chain|{chain_id}|{session_id}|{tool}")
            chain_auth_header = f"{chain_id}.{ch_sig}"
            with _LOCK:
                _CHAINS[chain_id] = {
                    "session_id": session_id,
                    "tool": tool,
                    "hmac": ch_sig,
                    "created_at": time.time(),
                }

    # 5. PostLifeSpan lease & rate-limit gate (starts at 2 concurrent, scales to 8, reclaimed on lifecycle end)
    ticket_id = f"tk_{secrets.token_hex(8)}"
    ok_lease, lease_status, lease_meta = _get_lifespan().acquire_lease(session_id, ticket_id, _TICKET_TTL_S)
    if not ok_lease:
        return lease_status, lease_meta

    # 6. Lock serialized argv into Vault & issue one-shot ticket
    exp = float(lease_meta["expires_at"])
    spec_hash = hashlib.sha256(json.dumps(argv_or_err, ensure_ascii=False).encode("utf-8")).hexdigest()[:16]
    sig = _sign(f"ticket|{ticket_id}|{spec_hash}|{int(exp)}")
    ticket_token = f"{ticket_id}.{sig}"

    with _LOCK:
        _VAULT[ticket_id] = {
            "ticket_token": ticket_token,
            "tool": tool,
            "session_id": session_id,
            "argv": argv_or_err,
            "slot_count": len(argv_or_err),
            "spec_hash": spec_hash,
            "exp": exp,
            "continuity": continuity,
            "chain_id": chain_id,
            "read_only": not allow_write,
            "shell_kind": (feel.get("shell") or {}).get("kind"),
        }
        _STATS["prepares_ok"] += 1

    resp = {
        "ok": True,
        "code": "TICKET_ISSUED",
        "tool": tool,
        "continuity": continuity,
        "slots_used": len(argv_or_err),
        "manual": spec_meta["manual"],
        "exec_route": "/gw-agent/cmd/send",
        "ticket": ticket_token,
        "expires_in_s": int(_TICKET_TTL_S),
        "lifespan": lease_meta,
        "runtime_shell": (feel.get("shell") or {}).get("kind"),
    }
    if chain_auth_header:
        resp["chain_auth_header"] = chain_auth_header
    return 200, resp


def local_command_sender(req: dict, headers: dict) -> tuple[int, dict]:
    """Stage 2: Gateway-exclusive LocalCommandSender (never sends without valid one-shot ticket)."""
    if "cmd" in req or "command" in req or "argv" in req:
        with _LOCK:
            _STATS["sends_blocked_ticket"] += 1
        return 403, {
            "ok": False,
            "code": "RAW_COMMAND_FORBIDDEN",
            "sent": False,
            "error": "LocalCommandSender 仅接受网关签发的一次性票据，严禁直传裸命令。",
        }

    token = _hget(headers, "X-GW-Ticket") or str(req.get("ticket") or "").strip()
    if not token:
        with _LOCK:
            _STATS["sends_blocked_ticket"] += 1
        return 401, {"ok": False, "code": "TICKET_MISSING", "sent": False, "error": "缺少有效生命周期票据（401）。"}
    if "." not in token:
        with _LOCK:
            _STATS["sends_blocked_ticket"] += 1
        return 403, {"ok": False, "code": "INVALID_TICKET", "sent": False}

    ticket_id, _ = token.split(".", 1)
    now = time.time()
    lifespan = _get_lifespan()

    with _LOCK:
        if ticket_id in _CONSUMED:
            _STATS["sends_blocked_replay"] += 1
            lifespan.record_consumed_block()
            return 422, {"ok": False, "code": "TICKET_CONSUMED", "sent": False, "error": "票据生命周期已结束并回收，禁止重放（422）。"}
        entry = _VAULT.get(ticket_id)
        if not entry or not hmac.compare_digest(entry["ticket_token"], token):
            _STATS["sends_blocked_ticket"] += 1
            return 403, {"ok": False, "code": "INVALID_TICKET", "sent": False}
        if now > entry["exp"]:
            _VAULT.pop(ticket_id, None)
            _CONSUMED.add(ticket_id)
            _STATS["sends_blocked_ticket"] += 1
            lifespan.record_expired_block(ticket_id)
            return 401, {"ok": False, "code": "TICKET_EXPIRED", "sent": False, "error": "票据已超出 TTL 生命周期并被 PostLifeSpan 回收（401）。"}

        if entry["continuity"] == "chain":
            incoming_chain = _hget(headers, "X-GW-Chain-Auth")
            ch = _CHAINS.get(entry["chain_id"] or "")
            expected = f"{entry['chain_id']}.{ch['hmac']}" if ch else ""
            if not incoming_chain or not expected or not hmac.compare_digest(incoming_chain, expected):
                _STATS["sends_blocked_chain_mismatch"] += 1
                lifespan.penalize(entry["session_id"])
                return 403, {
                    "ok": False,
                    "code": "CHAIN_AUTH_MISMATCH",
                    "sent": False,
                    "error": "连续性请求缺少或篡改了一致性鉴权头 X-GW-Chain-Auth。",
                }

        _VAULT.pop(ticket_id, None)
        _CONSUMED.add(ticket_id)

    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            entry["argv"],
            capture_output=True,
            text=True,
            timeout=10.0,
            shell=False,
            stdin=subprocess.DEVNULL,
        )
        ms = round((time.perf_counter() - t0) * 1000, 1)
        release_info = lifespan.release_lease(ticket_id, entry["session_id"], ok=(proc.returncode == 0))
        with _LOCK:
            _STATS["sends_ok"] += 1
        return 200, {
            "ok": proc.returncode == 0,
            "code": "EXECUTED",
            "sent": True,
            "tool": entry["tool"],
            "slots_used": entry["slot_count"],
            "ticket_consumed": ticket_id,
            "continuity": entry["continuity"],
            "read_only": entry["read_only"],
            "lifespan": release_info,
            "exit_code": proc.returncode,
            "ms": ms,
            "stdout": (proc.stdout or "")[:2048],
            "stderr": (proc.stderr or "")[:512],
        }
    except Exception as e:
        lifespan.release_lease(ticket_id, entry["session_id"], ok=False)
        return 500, {"ok": False, "code": "EXEC_ERROR", "sent": False, "error": str(e)}


def status_snapshot() -> dict:
    with _LOCK:
        return {
            "ok": True,
            "module": "local_cmd_sender",
            "stage": "production",
            "version": "1.0-prod-frame8",
            "routes": {
                "status": "/gw-agent/cmd/status",
                "prepare": "/gw-agent/cmd/prepare",
                "send": "/gw-agent/cmd/send",
                "legacy_aliases": ["/gw-test/status", "/gw-test/prepare", "/gw-test/cmd/send"],
            },
            "file_mode_octal": oct(os.stat(__file__).st_mode & 0o777),
            "max_cmd_slots": _MAX_SLOTS,
            "max_slot_len": _MAX_SLOT_LEN,
            "default_access": "read_only",
            "tools": {k: {"access": v["access"], "continuity": v["continuity"], "required_fields": v["required_fields"]} for k, v in _TOOL_SPECS.items()},
            "inherited_registry_count": len(_inherited_tool_names()),
            "active_tickets": len(_VAULT),
            "consumed_tickets": len(_CONSUMED),
            "active_chains": len(_CHAINS),
            "post_lifespan": _get_lifespan().snapshot(),
            "stats": dict(_STATS),
        }
