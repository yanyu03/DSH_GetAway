#!/usr/bin/env python3
"""gw_tools.py - Gateway-native controlled tool registry & agent loop for 8799 DSH Gateway.

Provides:
  - GET  /gw-agent/tools : list registered safe local tools
  - POST /gw-agent/run   : server-side OpenAI tool-calling loop riding on GW-MACRO v2
                           (isolated X-Session-Id; zero interference with DSH main route)
Includes:
  - py_inspect   : Python 3.12 / uv / venv / package & safe read-only inline python3 probe
  - env_probe    : Structured macOS/DSHA toolchain, mirror, and hardware environment profiler
  - zsh_readonly : macOS/zsh norm-enforced read-only terminal (blocks mutations & warns on GNU-only flags)
  - 1401 local tools: run_gl_1401_smoke, run_vk_1401_smoke, run_tsc_canary, ws_health_snapshot
"""
from concurrent.futures import ThreadPoolExecutor
import json
import os
import re
import shutil
import subprocess
import time
import urllib.request

import gw_watchdog as _gw_wd

GW_DIR = os.path.dirname(os.path.abspath(__file__))
AGENT_LOG = os.path.join(GW_DIR, "gw-agent.jsonl")
XCODE_NORM_PATH = os.path.join(GW_DIR, "XCODE_NORM.md")
PRESETS_DIR = os.path.join(GW_DIR, "presets")
MAX_TOOL_OUT_CHARS = 6000

_XCODE_ALLOWED_ROOTS = (
    os.path.realpath(os.environ.get("AEGIS_WORKSPACE_ROOT", os.path.expanduser("~/workspace"))),
    os.path.realpath(os.environ.get("TMPDIR") or "/tmp"),
    "/private/tmp",
)

# Modular task-scoped rules (allocated on demand per interface & task, default read-only)
_RULE_BASE = (
    "你是运行在本机 8799 网关内的自主工程助手。保持流畅自然的分析心流，"
    "写代码或验证时直接调工具拿真实信号反馈，无需在思考里提前默写完整草稿；默认处于只读模式，严禁越权改系统。"
)
_RULE_MODULES = {
    "bsd_shell": "macOS/BSD 终端规范：默认 zsh，用 grep -E / find / stat -f %z / jq / python3（不用 grep -P / stat -c / rg / fd / pwsh）。",
    "python": "Python 规范：使用 ~/.local/bin/python3 (3.12) 与 uv；py_inspect 仅限只读探查。",
    "gpu_1401": "1401/图形诊断规范：优先用 ws_health_snapshot / run_gl_1401_smoke / run_vk_1401_smoke / run_tsc_canary 获取实测指标，不触碰 /Library/GPUBundles 与 EFI。",
    "xcode_ro": "Xcode 规范（当前只读）：xcode_dispatch 仅开放 info / norm / -list / -showBuildSettings / swift typecheck，禁止写盘编译。",
    "xcode_rw": "Xcode 规范（已授权工作区构建）：xcode_dispatch 允许在 Anty 或 $TMPDIR 内执行 metal_compile / swift_check / xcodebuild（强制 CODE_SIGNING_ALLOWED=NO，严禁 sudo/系统路径）。",
    "telemetry": "DSH 自研看门狗与 Session 呈报资格（DSH_WATCHDOG_CHARTER.md）：你有权编写用户态只读看门狗通过 POST /telemetry/register 与 /telemetry/heartbeat 上报指标（周期用 time.monotonic()），并可调用 POST /telemetry/session-report 主动将当前 Session 轨迹呈报给用户审阅。",
}

_TASK_PROFILE_TOOLS = {
    "general": ["env_probe", "zsh_readonly", "read_wd_manual"],
    "python": ["env_probe", "py_inspect", "zsh_readonly", "read_wd_manual"],
    "gpu_1401": ["ws_health_snapshot", "run_gl_1401_smoke", "run_vk_1401_smoke", "run_metal_1401_bench", "run_tsc_canary", "zsh_readonly", "read_wd_manual"],
    "xcode": ["xcode_dispatch", "env_probe", "zsh_readonly", "read_wd_manual"],
    "all": [
        "env_probe", "py_inspect", "zsh_readonly", "xcode_dispatch",
        "ws_health_snapshot", "run_gl_1401_smoke", "run_vk_1401_smoke", "run_metal_1401_bench", "run_tsc_canary", "read_wd_manual",
    ],
    "anty": [
        "env_probe", "py_inspect", "zsh_readonly", "xcode_dispatch",
        "ws_health_snapshot", "run_gl_1401_smoke", "run_vk_1401_smoke", "run_metal_1401_bench", "run_tsc_canary", "read_wd_manual",
    ],
}


def _load_preset_prompt(name: str, model_label: str = "DeepSeek") -> str:
    """Hot-read preset prompt file on every call so edits take effect with zero gateway restart."""
    p = os.path.join(PRESETS_DIR, f"{name}.md")
    if os.path.isfile(p):
        try:
            txt = open(p, "r", encoding="utf-8").read().strip()
            return txt.replace("{{model}}", model_label)
        except Exception:
            pass
    return ""


def list_presets() -> dict:
    items = []
    if os.path.isdir(PRESETS_DIR):
        for fn in sorted(os.listdir(PRESETS_DIR)):
            if fn.endswith(".md"):
                fp = os.path.join(PRESETS_DIR, fn)
                txt = open(fp, "r", encoding="utf-8", errors="ignore").read()
                items.append({
                    "id": fn[:-3],
                    "path": fp,
                    "chars": len(txt),
                    "hot_reload": True,
                })
    return {"ok": True, "presets_dir": PRESETS_DIR, "count": len(items), "presets": items}

_XCODE_READONLY_ACTIONS = {"info", "norm"}
_XCODE_READONLY_BUILD_SUBCMDS = {"-list", "-showBuildSettings"}
_XCODE_READONLY_SWIFT_SUBCMDS = {"typecheck"}


def select_task_policy(prompt: str, req_body: dict | None = None) -> dict:
    """Allocate minimal rules & tools tailored to the task/interface; read-only by default."""
    req_body = req_body or {}
    allow_write = bool(req_body.get("allow_write", False))
    explicit_profile = str(req_body.get("task_profile") or "").strip().lower()
    p_low = (prompt or "").lower()

    matched_profiles = []
    if explicit_profile in _TASK_PROFILE_TOOLS:
        matched_profiles.append(explicit_profile)
    else:
        if any(k in p_low for k in ("xcode", "metallib", "metal", "swift", "swiftc", "xctrace", "xcodebuild")):
            matched_profiles.append("xcode")
        if any(k in p_low for k in ("1401", "windowserver", "opengl", "vulkan", "moltenvk", "nvk", "tsc", "gpu", "fps")):
            matched_profiles.append("gpu_1401")
        if any(k in p_low for k in ("python", "pip", "uv", "venv", "pytest", ".py", "py_inspect")):
            matched_profiles.append("python")
        if not matched_profiles:
            matched_profiles.append("general")

    # Assemble minimal rule modules
    modules = ["bsd_shell"]
    if "python" in matched_profiles or "all" in matched_profiles:
        modules.append("python")
    if "gpu_1401" in matched_profiles or "all" in matched_profiles:
        modules.append("gpu_1401")
    if "xcode" in matched_profiles or "all" in matched_profiles:
        modules.append("xcode_rw" if allow_write else "xcode_ro")

    if any(k in p_low for k in ("看门狗", "心跳", "遥测", "watchdog", "heartbeat", "telemetry", "supervisor", "定时任务")):
        modules.append("telemetry")

    # Assemble minimal tool list
    explicit_tools = req_body.get("tools")
    if isinstance(explicit_tools, list) and explicit_tools:
        tool_names = [str(t) for t in explicit_tools]
    else:
        seen = set()
        tool_names = []
        for prof in matched_profiles:
            for tn in _TASK_PROFILE_TOOLS.get(prof, []):
                if tn not in seen:
                    seen.add(tn)
                    tool_names.append(tn)

    # Hot-loaded preset mode (anty / standard / chat / cordis — any presets/<id>.md)
    hot_txt = _load_preset_prompt(explicit_profile, str(req_body.get("model") or "DeepSeek")) if explicit_profile else ""
    if hot_txt:
        mode_note = "当前授权：工作区构建已开启（allow_write=true）。" if allow_write else "当前授权：默认只读（read_only=true）。"
        if explicit_profile == "chat":
            tool_names = ["env_probe", "read_wd_manual"]
        elif explicit_profile in ("anty", "standard", "cordis") and not explicit_tools:
            tool_names = list(_TASK_PROFILE_TOOLS["all"])
        system_rules = hot_txt + "\n" + mode_note
        return {
            "read_only": not allow_write,
            "allow_write": allow_write,
            "profiles": [explicit_profile],
            "rule_modules": [f"{explicit_profile}_hot_preset"],
            "tool_names": tool_names,
            "system_rules": system_rules,
        }

    lines = [_RULE_BASE]
    for idx, mod in enumerate(modules, 1):
        lines.append(f"{idx}. {_RULE_MODULES[mod]}")
    system_rules = "\n".join(lines)

    return {
        "read_only": not allow_write,
        "allow_write": allow_write,
        "profiles": matched_profiles,
        "rule_modules": modules,
        "tool_names": tool_names,
        "system_rules": system_rules,
    }


MACOS_ZSH_SYSTEM_RULES = select_task_policy("")["system_rules"]

_COMPASS_CACHE = {"ts": 0.0, "data": None}
_COMPASS_TTL_S = 30.0


def host_compass(force: bool = False) -> dict:
    """Lightweight cached host perception (disk, network, proxy, mirrors, paths) to guide DS directly."""
    now = time.time()
    if not force and _COMPASS_CACHE["data"] is not None and (now - _COMPASS_CACHE["ts"]) < _COMPASS_TTL_S:
        return _COMPASS_CACHE["data"]

    # 1. Disk free & mounted external volumes
    df_out = _run_subproc(["df", "-h", "/System/Volumes/Data"], timeout=3).get("output", "")
    disk_line = df_out.splitlines()[-1] if df_out else ""
    dp = disk_line.split()
    disk_info = {
        "data_total": dp[1] if len(dp) > 4 else "?",
        "data_free": dp[3] if len(dp) > 4 else "?",
        "data_used_pct": dp[4] if len(dp) > 4 else "?",
        "volumes": sorted(os.listdir("/Volumes")) if os.path.isdir("/Volumes") else [],
    }

    # 2. Active network & IP
    en0_ip = _run_subproc(["ipconfig", "getifaddr", "en0"], timeout=3).get("output", "") or "none"
    gw_ip = _run_subproc(["/bin/sh", "-c", "route -n get default 2>/dev/null | awk '/gateway:/{print $2}'"], timeout=3).get("output", "") or "none"

    # 3. Live macOS system proxy (scutil --proxy)
    px_out = _run_subproc(["scutil", "--proxy"], timeout=3).get("output", "")
    http_en = bool(re.search(r"HTTPEnable\s*:\s*1", px_out))
    https_en = bool(re.search(r"HTTPSEnable\s*:\s*1", px_out))
    px_host = (re.search(r"HTTPSProxy\s*:\s*(\S+)", px_out) or re.search(r"HTTPProxy\s*:\s*(\S+)", px_out))
    px_port = (re.search(r"HTTPSPort\s*:\s*(\d+)", px_out) or re.search(r"HTTPPort\s*:\s*(\d+)", px_out))
    proxy_url = f"http://{px_host.group(1)}:{px_port.group(1)}" if (http_en or https_en) and px_host and px_port else None

    # 4. Guidance hints
    hints = []
    if proxy_url:
        hints.append(f"外网/GitHub/HF 下载请带 https_proxy={proxy_url} http_proxy={proxy_url}")
    hints.append("Python 用 ~/.local/bin/python3 (3.12) & uv；Node 用 /usr/local/bin/node (v24) & pnpm")
    if os.path.isdir("/Applications/Xcode.app/Contents/Developer"):
        hints.append("Xcode 16.1 (metal/metallib/swift/xctrace) 已就位；构建/着色器编译请走 xcode_dispatch 或 /gw-agent/xcode")
    hints.append("工作区: $AEGIS_WORKSPACE_ROOT；临时文件放 $TMPDIR/agent-task-<ts> 用完即删")

    data = {
        "ok": True,
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "disk": disk_info,
        "network": {"en0_ip": en0_ip, "default_gateway": gw_ip},
        "proxy": {"enabled": bool(proxy_url), "url": proxy_url},
        "hints": hints,
    }
    _COMPASS_CACHE["ts"] = now
    _COMPASS_CACHE["data"] = data
    return data


def _format_compass_block(c: dict) -> str:
    d = c.get("disk") or {}
    n = c.get("network") or {}
    p = c.get("proxy") or {}
    vols = ", ".join(d.get("volumes") or [])
    px = p.get("url") if p.get("enabled") else "direct(未开系统代理)"
    return (
        "\n\n[HOST-COMPASS 实时环境指路]\n"
        f"- 磁盘: 根数据卷剩余 {d.get('data_free')} / 总 {d.get('data_total')} ({d.get('data_used_pct')} 已用); 挂载卷: [{vols}]\n"
        f"- 网络与代理: en0={n.get('en0_ip')} gw={n.get('default_gateway')} | 系统代理={px}\n"
        f"- 快捷指引: {'；'.join(c.get('hints') or [])}"
    )

# Hard blocklist for zsh_readonly (read-only diagnostics only; allows 2>/dev/null)
_ZSH_DENY_PAT = re.compile(
    r'(\bsudo\b|\brm\s|\bmv\s|\bcp\s|\bchmod\b|\bchown\b|\bdd\s|\bdiskutil\b|\blaunchctl\b'
    r'|\bshutdown\b|\breboot\b|\bkillall\b|\bpkill\b|\bkill\s|\btee\b|\bsed\s+-i'
    r'|\bdefaults\s+write|\bdefaults\s+delete|\bnvram\s+-|(?:^|[^2])>{1,2}\s*/(?!dev/null)|\bcurl\s+.*-[oO])',
    re.I,
)

# Norm guard for GNU-only / missing CLI traps on this macOS host
_GNU_TRAP_RULES = [
    (re.compile(r'\bgrep\s+[^|;]*-[a-zA-Z]*P'), "BSD grep does not support -P; use grep -E or python3"),
    (re.compile(r'\bstat\s+[^|;]*-c\b'), "BSD stat does not support -c; use stat -f '%z %N'"),
    (re.compile(r'(^|[|;&\s])rg\s'), "rg is not installed on this host; use grep -rnE"),
    (re.compile(r'(^|[|;&\s])fd\s'), "fd is not installed on this host; use find"),
    (re.compile(r'(^|[|;&\s])pwsh\b'), "PowerShell (pwsh) is not installed on macOS; use zsh or python3"),
]

# Block destructive calls in py_inspect inline mode
_PY_DENY_PAT = re.compile(
    r'(\bos\.remove\b|\bos\.unlink\b|\bos\.rmdir\b|\bshutil\.rmtree\b|\bos\.system\b'
    r'|\bsubprocess\.(run|Popen|call|check_call|check_output)\b|\bopen\([^)]*[\"\'][wa\+])',
    re.I,
)

TOOLS_SCHEMA = [
    {
        "type": "function",
        "function": {
            "name": "env_probe",
            "description": "Structured macOS/DSHA environment & toolchain profiler: returns OS/CPU/RAM, paths & versions of python3/uv/node/pnpm/jq/git/clang/dsha, missing tools (rg/fd/pwsh), mirror status, and 8799 gateway health.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "py_inspect",
            "description": "Python environment perception & safe read-only inline python3 runner. Modes: 'info' (Python/uv/venv/key packages), 'check_pkg' (check specific package versions), or 'eval' (run a short read-only python3 -c snippet).",
            "parameters": {
                "type": "object",
                "properties": {
                    "mode": {
                        "type": "string",
                        "enum": ["info", "check_pkg", "eval"],
                        "description": "Inspection mode (default 'info').",
                    },
                    "packages": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Package names to check when mode='check_pkg'.",
                    },
                    "code": {
                        "type": "string",
                        "description": "Short read-only Python 3 snippet to run when mode='eval' (no file writes/deletes).",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "zsh_readonly",
            "description": "Execute a read-only macOS zsh command adhering to BSD/macOS norms (no grep -P, no stat -c, no rg/fd/pwsh, no writes/sudo; 15s timeout).",
            "parameters": {
                "type": "object",
                "properties": {
                    "cmd": {"type": "string", "description": "Read-only BSD-compatible zsh command."}
                },
                "required": ["cmd"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_gl_1401_smoke",
            "description": "Run local compiled OpenGL 4.1 VBO stress test (1000 iterations) on RTX 4060 with our custom OpenGL<->NVMTL 1401 linked bridge.",
            "parameters": {
                "type": "object",
                "properties": {
                    "with_bridge": {"type": "boolean", "description": "Attach libgl_nvmtl_1401_bridge.dylib (default true)."}
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_vk_1401_smoke",
            "description": "Run local compiled Vulkan smoke & 300-frame benchmark on RTX 4060.",
            "parameters": {
                "type": "object",
                "properties": {
                    "backend": {"type": "string", "enum": ["nvk", "moltenvk"]},
                    "frames": {"type": "integer"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_metal_1401_bench",
            "description": "Run solidified 1401 Metal 3.1 benchmark (offline .metallib + 3-in-flight async + zero-copy IOSurface 1024x1024 RGBA8 + GPU HW timing).",
            "parameters": {
                "type": "object",
                "properties": {
                    "frames": {"type": "integer", "description": "Frame count (default 300, max 1000)."}
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_tsc_canary",
            "description": "Run local compiled multi-thread clock/TSC canary probing rdtscp, mach_absolute_time, CLOCK_MONOTONIC_RAW, CLOCK_MONOTONIC, and time(NULL).",
            "parameters": {
                "type": "object",
                "properties": {
                    "seconds": {"type": "integer"},
                    "guarded": {"type": "boolean"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_wd_manual",
            "description": "Read the public Gateway Watchdog error-code manual (WD-E101..WD-E403) to understand why an action or thought was blocked and how to self-correct.",
            "parameters": {
                "type": "object",
                "properties": {
                    "code": {"type": "string", "description": "Optional specific error code like 'WD-E403' or empty for full manual."}
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "xcode_dispatch",
            "description": "Controlled Xcode 16.1 / Metal / Swift dispatcher adhering to XCODE_NORM.md. Actions: 'info' (toolchain/SDK probe), 'norm' (read Xcode norm), 'metal_compile' (.metal -> .metallib), 'swift_check' (swift build/test/typecheck), 'build' (safe xcodebuild in Anty/$TMPDIR with CODE_SIGNING_ALLOWED=NO).",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["info", "norm", "metal_compile", "swift_check", "build"],
                        "description": "Xcode dispatch action (default 'info').",
                    },
                    "workdir": {"type": "string", "description": "Workspace directory under $AEGIS_WORKSPACE_ROOT or $TMPDIR (for build/swift_check)."},
                    "src": {"type": "string", "description": "Path to .metal source file (for metal_compile)."},
                    "out": {"type": "string", "description": "Optional output .metallib path (for metal_compile)."},
                    "std": {"type": "string", "description": "Metal language standard, e.g. 'metal3.1' or 'metal3.2'."},
                    "subcmd": {"type": "string", "description": "Subcommand: build/test/typecheck (swift_check) or build/test/clean/-list/-showBuildSettings (build)."},
                    "scheme": {"type": "string", "description": "Optional Xcode scheme name (for build)."},
                    "configuration": {"type": "string", "description": "Optional Debug or Release (for build)."},
                    "sdk": {"type": "string", "description": "Optional SDK name, default 'macosx'."},
                    "target_file": {"type": "string", "description": "Swift file path for swift_check subcmd='typecheck'."},
                    "timeout": {"type": "integer", "description": "Timeout in seconds (max 180)."},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ws_health_snapshot",
            "description": "Collect real-time WindowServer health snapshot (PID, RSS, CPU, uptime, today's .ips crashes, NVAccel/IOSurface counts, memory_pressure).",
            "parameters": {"type": "object", "properties": {}},
        },
    },
]


def _run_subproc(cmd, env=None, timeout=15, cwd=None):
    t0 = time.time()
    try:
        cp = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=timeout,
            env=env,
            cwd=cwd,
        )
        out = cp.stdout or ""
        if len(out) > MAX_TOOL_OUT_CHARS:
            out = out[:2500] + f"\n...[truncated {len(out)} chars]...\n" + out[-3000:]
        return {
            "ok": cp.returncode == 0,
            "exit_code": cp.returncode,
            "ms": round((time.time() - t0) * 1000.0, 1),
            "output": out.strip(),
        }
    except subprocess.TimeoutExpired:
        return {"ok": False, "exit_code": 124, "ms": round((time.time() - t0) * 1000.0, 1), "output": f"timeout after {timeout}s"}
    except Exception as e:
        return {"ok": False, "exit_code": -1, "ms": round((time.time() - t0) * 1000.0, 1), "output": f"exec error: {e}"}


def _cmd_ver(bin_name, flag="--version", path_str=None, env=None):
    p = shutil.which(bin_name, path=path_str)
    if not p:
        return {"present": False, "path": None, "version": None}
    r = _run_subproc([p, flag], env=env, timeout=5)
    first = (r.get("output") or "").splitlines()[0] if r.get("output") else ""
    return {"present": True, "path": p, "version": first[:100]}


def _do_env_probe(env: dict) -> dict:
    t0 = time.time()
    pstr = env.get("PATH")
    os_ver = _run_subproc(["sw_vers"], env=env, timeout=5).get("output", "").replace("\n", " | ")
    cpu = _run_subproc(["sysctl", "-n", "machdep.cpu.brand_string"], env=env, timeout=5).get("output", "")
    cores = _run_subproc(["sysctl", "-n", "hw.ncpu"], env=env, timeout=5).get("output", "")
    mem_b = _run_subproc(["sysctl", "-n", "hw.memsize"], env=env, timeout=5).get("output", "0")
    ram_gb = round(int(mem_b) / (1024**3), 1) if mem_b.isdigit() else 0

    tools = {
        "python3": _cmd_ver("python3", "--version", pstr, env),
        "uv": _cmd_ver("uv", "--version", pstr, env),
        "node": _cmd_ver("node", "-v", pstr, env),
        "pnpm": _cmd_ver("pnpm", "-v", pstr, env),
        "jq": _cmd_ver("jq", "--version", pstr, env),
        "git": _cmd_ver("git", "--version", pstr, env),
        "clang": _cmd_ver("clang", "--version", pstr, env),
        "xcodebuild": _cmd_ver("xcodebuild", "-version", pstr, env),
        "swift": _cmd_ver("swift", "--version", pstr, env),
        "metal": {
            "present": bool(_run_subproc(["xcrun", "--find", "metal"], env=env, timeout=5).get("ok")),
            "path": _run_subproc(["xcrun", "--find", "metal"], env=env, timeout=5).get("output") or None,
        },
        "grep": _cmd_ver("grep", "--version", pstr, env),
        "rg": _cmd_ver("rg", "--version", pstr, env),
        "fd": _cmd_ver("fd", "--version", pstr, env),
        "pwsh": _cmd_ver("pwsh", "--version", pstr, env),
        "dsha": {"present": bool(shutil.which("dsha", path=pstr)), "path": shutil.which("dsha", path=pstr)},
    }
    mirror_sh = os.path.expanduser("~/.agents/use-mirror.sh")
    mirror_status = _run_subproc([mirror_sh, "status"], env=env, timeout=5).get("output", "")[:400] if os.path.exists(mirror_sh) else "not found"

    info = {
        "os": os_ver,
        "arch": os.uname().machine,
        "cpu": cpu,
        "logical_cores": cores,
        "ram_gb": ram_gb,
        "shell": os.environ.get("SHELL", "/bin/zsh"),
        "bsd_norms": "BSD grep/stat/sed (NO grep -P, NO stat -c, NO rg/fd/pwsh)",
        "tools": tools,
        "mirror_status": mirror_status,
    }
    return {
        "ok": True,
        "exit_code": 0,
        "ms": round((time.time() - t0) * 1000.0, 1),
        "output": json.dumps(info, ensure_ascii=False, indent=2),
    }


def _do_py_inspect(args: dict, env: dict) -> dict:
    py = os.path.expanduser("~/.local/bin/python3")
    if not os.path.exists(py):
        py = shutil.which("python3") or "python3"
    mode = str(args.get("mode") or "info").strip().lower()

    if mode == "info":
        snippet = (
            "import sys, os, importlib.metadata as md, json; "
            "pkgs = sorted((d.metadata['Name'], d.version) for d in md.distributions() if d.metadata.get('Name')); "
            "print(json.dumps({'executable': sys.executable, 'version': sys.version.split()[0], "
            "'prefix': sys.prefix, 'venv': os.environ.get('VIRTUAL_ENV'), 'pkg_count': len(pkgs), "
            "'sample_pkgs': pkgs[:20]}, ensure_ascii=False))"
        )
        return _run_subproc([py, "-c", snippet], env=env, timeout=10)

    if mode == "check_pkg":
        pkgs = args.get("packages") or []
        if not isinstance(pkgs, list) or not pkgs:
            return {"ok": False, "exit_code": 2, "ms": 0.0, "output": "missing 'packages' list"}
        safe_pkgs = [str(x)[:64] for x in pkgs[:20]]
        snippet = (
            "import importlib.metadata as md, json, sys; "
            "res = {}; "
            "for p in json.loads(sys.argv[1]):\n"
            "  try: res[p] = md.version(p)\n"
            "  except Exception: res[p] = None\n"
            "print(json.dumps(res, ensure_ascii=False))"
        )
        return _run_subproc([py, "-c", snippet, json.dumps(safe_pkgs)], env=env, timeout=10)

    if mode == "eval":
        code = str(args.get("code") or "").strip()
        if not code:
            return {"ok": False, "exit_code": 2, "ms": 0.0, "output": "missing 'code'"}
        if _PY_DENY_PAT.search(code):
            return {"ok": False, "exit_code": 126, "ms": 0.0, "output": "blocked by py_inspect read-only policy (file mutation/subprocess forbidden)"}
        return _run_subproc([py, "-c", code], env=env, timeout=10)

    return {"ok": False, "exit_code": 2, "ms": 0.0, "output": f"unknown mode: {mode}"}


def _is_allowed_xcode_path(path: str) -> bool:
    if not path:
        return False
    rp = os.path.realpath(os.path.expanduser(path))
    for root in _XCODE_ALLOWED_ROOTS:
        if rp == root or rp.startswith(root + os.sep):
            return True
    return False


def _safe_token(val: str, max_len: int = 80) -> bool:
    return bool(val) and len(val) <= max_len and bool(re.fullmatch(r"[A-Za-z0-9._+\-/]+", val))


def xcode_dispatch(args: dict | None = None, env: dict | None = None, allow_write: bool | None = None) -> dict:
    """Controlled Xcode 16.1 / Metal / Swift dispatcher (XCODE_NORM.md); read-only by default."""
    args = args or {}
    t0 = time.time()
    action = str(args.get("action") or "info").strip().lower()
    if allow_write is None:
        allow_write = bool(args.get("allow_write", False))
    base_env = dict(env or os.environ)
    local_bin = os.path.expanduser("~/.local/bin")
    if local_bin not in base_env.get("PATH", ""):
        base_env["PATH"] = f"{local_bin}:/usr/local/bin:{base_env.get('PATH', '/usr/bin:/bin')}"

    # Enforce default read-only policy unless explicitly authorized
    is_mutating = (
        action == "metal_compile"
        or (action == "swift_check" and str(args.get("subcmd") or "build").strip().lower() not in _XCODE_READONLY_SWIFT_SUBCMDS)
        or (action == "build" and str(args.get("subcmd") or "build").strip() not in _XCODE_READONLY_BUILD_SUBCMDS)
    )
    if is_mutating and not allow_write:
        return {
            "ok": False,
            "exit_code": 403,
            "ms": 0.0,
            "read_only_blocked": True,
            "output": (
                f"XCODE-NORM read-only default: action='{action}' subcmd='{args.get('subcmd') or ''}' "
                "requires explicit allow_write=true (read-only actions: info, norm, swift_check:typecheck, build:-list/-showBuildSettings)."
            ),
        }

    if action == "norm":
        try:
            with open(XCODE_NORM_PATH, "r", encoding="utf-8") as f:
                txt = f.read()
        except Exception as e:
            txt = f"XCODE_NORM.md unreadable: {e}"
        return {"ok": True, "exit_code": 0, "ms": round((time.time() - t0) * 1000.0, 1), "output": txt}

    if action == "info":
        dev_dir = _run_subproc(["xcode-select", "-p"], env=base_env, timeout=5).get("output", "")
        xb_ver = _run_subproc(["xcodebuild", "-version"], env=base_env, timeout=5).get("output", "").replace("\n", " | ")
        fl = _run_subproc(["xcodebuild", "-checkFirstLaunchStatus"], env=base_env, timeout=5)
        sdks_raw = _run_subproc(["xcodebuild", "-showsdks"], env=base_env, timeout=8).get("output", "")
        sdks = [l.strip() for l in sdks_raw.splitlines() if "-sdk " in l]
        xc_tools = {}
        for t in ("metal", "metallib", "swift", "swiftc", "clang", "xctrace"):
            r = _run_subproc(["xcrun", "--find", t], env=base_env, timeout=5)
            xc_tools[t] = r.get("output") if r.get("ok") else None
        payload = {
            "ok": bool(dev_dir and xc_tools.get("metal")),
            "developer_dir": dev_dir,
            "xcode_version": xb_ver,
            "first_launch_ok": fl.get("exit_code") == 0,
            "sdks": sdks,
            "tools": xc_tools,
            "allowed_roots": list(_XCODE_ALLOWED_ROOTS),
            "default_mode": "read_only",
            "readonly_actions": ["info", "norm", "swift_check:typecheck", "build:-list", "build:-showBuildSettings"],
            "write_actions_require_allow_write": ["metal_compile", "swift_check:build/test", "build:build/test/clean"],
            "norm_doc": XCODE_NORM_PATH,
            "actions": ["info", "norm", "metal_compile", "swift_check", "build"],
        }
        return {
            "ok": payload["ok"],
            "exit_code": 0 if payload["ok"] else 1,
            "ms": round((time.time() - t0) * 1000.0, 1),
            "data": payload,
            "output": json.dumps(payload, ensure_ascii=False, indent=2),
        }

    if action == "metal_compile":
        src = str(args.get("src") or "").strip()
        if not src or not src.endswith(".metal"):
            return {"ok": False, "exit_code": 2, "ms": 0.0, "output": "XCODE-NORM: 'src' must be a .metal file path"}
        src_rp = os.path.realpath(os.path.expanduser(src))
        if not _is_allowed_xcode_path(src_rp) or not os.path.isfile(src_rp):
            return {"ok": False, "exit_code": 403, "ms": 0.0, "output": f"XCODE-NORM denied: src not found or outside allowed workspace: {src}"}
        out = str(args.get("out") or "").strip() or (src_rp[:-6] + ".metallib")
        out_rp = os.path.realpath(os.path.expanduser(out))
        if not _is_allowed_xcode_path(out_rp) or not out_rp.endswith(".metallib"):
            return {"ok": False, "exit_code": 403, "ms": 0.0, "output": f"XCODE-NORM denied: out must end with .metallib inside allowed workspace: {out}"}
        std = str(args.get("std") or "metal3.1").strip()
        if not _safe_token(std, 40):
            return {"ok": False, "exit_code": 2, "ms": 0.0, "output": f"XCODE-NORM: invalid Metal std '{std}'"}
        air_path = out_rp + ".tmp.air"
        os.makedirs(os.path.dirname(out_rp), exist_ok=True)
        r1 = _run_subproc(["xcrun", "-sdk", "macosx", "metal", f"-std={std}", "-O2", "-c", src_rp, "-o", air_path], env=base_env, timeout=60)
        if not r1.get("ok"):
            if os.path.exists(air_path):
                os.remove(air_path)
            return r1
        r2 = _run_subproc(["xcrun", "-sdk", "macosx", "metallib", air_path, "-o", out_rp], env=base_env, timeout=30)
        if os.path.exists(air_path):
            os.remove(air_path)
        if not r2.get("ok"):
            return r2
        size_b = os.path.getsize(out_rp) if os.path.exists(out_rp) else 0
        return {
            "ok": True,
            "exit_code": 0,
            "ms": round((time.time() - t0) * 1000.0, 1),
            "output": json.dumps({"ok": True, "src": src_rp, "metallib": out_rp, "bytes": size_b, "std": std}, ensure_ascii=False),
        }

    if action == "swift_check":
        workdir = str(args.get("workdir") or "").strip()
        wd_rp = os.path.realpath(os.path.expanduser(workdir)) if workdir else ""
        if not _is_allowed_xcode_path(wd_rp) or not os.path.isdir(wd_rp):
            return {"ok": False, "exit_code": 403, "ms": 0.0, "output": f"XCODE-NORM denied: workdir must exist inside allowed workspace: {workdir}"}
        subcmd = str(args.get("subcmd") or "build").strip().lower()
        timeout = max(10, min(180, int(args.get("timeout") or 90)))
        if subcmd in ("build", "test"):
            return _run_subproc(["xcrun", "swift", subcmd], env=base_env, timeout=timeout, cwd=wd_rp)
        if subcmd == "typecheck":
            tf = str(args.get("target_file") or "").strip()
            tf_rp = os.path.realpath(os.path.expanduser(tf)) if tf else ""
            if not tf_rp or not _is_allowed_xcode_path(tf_rp) or not os.path.isfile(tf_rp):
                return {"ok": False, "exit_code": 403, "ms": 0.0, "output": "XCODE-NORM denied: target_file must exist inside allowed workspace"}
            return _run_subproc(["xcrun", "swiftc", "-typecheck", tf_rp], env=base_env, timeout=timeout, cwd=wd_rp)
        return {"ok": False, "exit_code": 2, "ms": 0.0, "output": f"XCODE-NORM: unsupported swift_check subcmd '{subcmd}'"}

    if action == "build":
        workdir = str(args.get("workdir") or "").strip()
        wd_rp = os.path.realpath(os.path.expanduser(workdir)) if workdir else ""
        if not _is_allowed_xcode_path(wd_rp) or not os.path.isdir(wd_rp):
            return {"ok": False, "exit_code": 403, "ms": 0.0, "output": f"XCODE-NORM denied: workdir must exist inside allowed workspace: {workdir}"}
        subcmd = str(args.get("subcmd") or "build").strip()
        if subcmd not in ("build", "test", "clean", "-list", "-showBuildSettings"):
            return {"ok": False, "exit_code": 403, "ms": 0.0, "output": f"XCODE-NORM denied: subcmd '{subcmd}' not in whitelist"}
        cmd = ["xcodebuild"]
        scheme = str(args.get("scheme") or "").strip()
        if scheme:
            if not _safe_token(scheme, 80):
                return {"ok": False, "exit_code": 2, "ms": 0.0, "output": f"XCODE-NORM: invalid scheme '{scheme}'"}
            cmd += ["-scheme", scheme]
        cfg = str(args.get("configuration") or "").strip()
        if cfg:
            if cfg not in ("Debug", "Release"):
                return {"ok": False, "exit_code": 2, "ms": 0.0, "output": "XCODE-NORM: configuration must be Debug or Release"}
            cmd += ["-configuration", cfg]
        sdk = str(args.get("sdk") or "macosx").strip()
        if not _safe_token(sdk, 40):
            return {"ok": False, "exit_code": 2, "ms": 0.0, "output": f"XCODE-NORM: invalid sdk '{sdk}'"}
        if subcmd in ("build", "test", "clean"):
            cmd += ["-sdk", sdk, "CODE_SIGNING_ALLOWED=NO", subcmd]
        else:
            cmd += [subcmd]
        timeout = max(15, min(180, int(args.get("timeout") or 120)))
        return _run_subproc(cmd, env=base_env, timeout=timeout, cwd=wd_rp)

    return {"ok": False, "exit_code": 2, "ms": 0.0, "output": f"XCODE-NORM: unknown action '{action}'"}


def execute_tool(name: str, args: dict, session_id: str = "", prev_sig: str = "", allow_write: bool = False) -> dict:
    args = args or {}

    # Gateway-root encrypted watchdog pre-tool check (runs BEFORE any tool executes)
    wd = _gw_wd.enforce_tool_call(name, args, session_id=session_id, prev_sig=prev_sig)
    if not wd.get("allowed"):
        return {
            "ok": False,
            "exit_code": 403,
            "ms": 0.0,
            "wd_code": wd.get("code"),
            "output": wd.get("message") or "[WD-BLOCKED]",
        }

    if name == "read_wd_manual":
        return {"ok": True, "exit_code": 0, "ms": 0.2, "output": _gw_wd.read_manual(args.get("code") or "")}

    base_env = dict(os.environ)
    local_bin = os.path.expanduser("~/.local/bin")
    if local_bin not in base_env.get("PATH", ""):
        base_env["PATH"] = f"{local_bin}:/usr/local/bin:{base_env.get('PATH', '/usr/bin:/bin')}"
    base_env["MESA_SHADER_CACHE_DIR"] = os.path.expanduser("~/.cache/nvmtl-mesa")
    os.makedirs(base_env["MESA_SHADER_CACHE_DIR"], exist_ok=True)

    if name == "env_probe":
        return _do_env_probe(base_env)

    if name == "py_inspect":
        return _do_py_inspect(args, base_env)

    if name == "zsh_readonly":
        cmd = str(args.get("cmd") or "").strip()
        if not cmd:
            return {"ok": False, "exit_code": 2, "ms": 0.0, "output": "empty cmd"}
        if _ZSH_DENY_PAT.search(cmd):
            return {"ok": False, "exit_code": 126, "ms": 0.0, "output": "blocked by zsh_readonly policy (mutating/privileged command forbidden)"}
        for pat, msg in _GNU_TRAP_RULES:
            if pat.search(cmd):
                return {"ok": False, "exit_code": 2, "ms": 0.0, "output": f"BSD/macOS norm violation: {msg}"}
        return _run_subproc(["/bin/zsh", "-lc", cmd], env=base_env, timeout=15)

    if name == "run_gl_1401_smoke":
        with_bridge = bool(args.get("with_bridge", True))
        env = dict(base_env)
        if with_bridge:
            env["DYLD_INSERT_LIBRARIES"] = "$AEGIS_WORKSPACE_ROOT/1401-moltenvk-custom/libgl_nvmtl_1401_bridge.dylib"
            env["GL_1401_GUARD_QUIET"] = "0"
        return _run_subproc(["$AEGIS_WORKSPACE_ROOT/1401-moltenvk-custom/gl_1401_smoke"], env=env, timeout=15)

    if name == "run_vk_1401_smoke":
        backend = str(args.get("backend") or "nvk").strip().lower()
        frames = max(30, min(600, int(args.get("frames") or 300)))
        env = dict(base_env)
        if backend == "moltenvk":
            env["VK_ICD_FILENAMES"] = "$AEGIS_WORKSPACE_ROOT/1401-moltenvk-custom/MoltenVK_icd.json"
            env["MVK_CONFIG_USE_METAL_ARGUMENT_BUFFERS"] = "1"
            lib = "$AEGIS_WORKSPACE_ROOT/1401-moltenvk-custom/moltenvk/MoltenVK/MoltenVK/dynamic/dylib/macOS/libMoltenVK.dylib"
        else:
            env["VK_ICD_FILENAMES"] = "/Library/GPUBundles/nvmtl/nvk_icd.json"
            lib = "/Library/GPUBundles/nvmtl/libvulkan.1.4.362.dylib"
        return _run_subproc(
            ["$AEGIS_WORKSPACE_ROOT/1401-moltenvk-custom/vk_1401_smoke", lib, str(frames)],
            env=env,
            timeout=15,
        )

    if name == "run_metal_1401_bench":
        frames = max(30, min(1000, int(args.get("frames") or 300)))
        bdir = "$AEGIS_WORKSPACE_ROOT/1401-moltenvk-custom/metal_chain_bench"
        return _run_subproc(
            [f"{bdir}/metal_chain_bench", str(frames), f"{bdir}/bench_kernel.metal", f"{bdir}/bench_kernel.metallib"],
            env=base_env,
            timeout=30,
        )

    if name == "run_tsc_canary":
        secs = max(2, min(8, int(args.get("seconds") or 3)))
        guarded = bool(args.get("guarded", False))
        env = dict(base_env)
        if guarded:
            env["DYLD_INSERT_LIBRARIES"] = "$AEGIS_WORKSPACE_ROOT/1401-moltenvk-custom/libgl_nvmtl_1401_bridge.dylib"
            env["GL_1401_GUARD_QUIET"] = "0"
        return _run_subproc(
            ["$AEGIS_WORKSPACE_ROOT/ds-tsc-canary/tsc_canary", str(secs)],
            env=env,
            timeout=secs + 10,
        )

    if name == "xcode_dispatch":
        return xcode_dispatch(args, env=base_env, allow_write=allow_write)

    if name == "ws_health_snapshot":
        script = (
            'WS_PID=$(pgrep -x WindowServer | head -n 1); '
            'ps -p "$WS_PID" -o pid,rss,%cpu,etime,comm; '
            'echo "ws_ips_total=$(ls /Library/Logs/DiagnosticReports/WindowServer* 2>/dev/null | wc -l | tr -d " ")"; '
            'echo "nvaccel_clients=$(ioreg -r -c NVAccel -l -w0 2>/dev/null | grep -c IOUserClientCreator)"; '
            'echo "iosurface_clients=$(ioreg -l -w0 2>/dev/null | grep -oE "\\"IOSurfaceClient\\"=[0-9]+" | head -n 1)"; '
            'memory_pressure -Q 2>/dev/null | grep -i "free percentage" || true'
        )
        return _run_subproc(["/bin/sh", "-c", script], env=base_env, timeout=10)

    return {"ok": False, "exit_code": 127, "ms": 0.0, "output": f"unknown tool: {name}"}


def list_tools() -> dict:
    return {
        "ok": True,
        "count": len(TOOLS_SCHEMA),
        "tools": [t["function"]["name"] for t in TOOLS_SCHEMA],
        "schemas": TOOLS_SCHEMA,
    }


def _append_agent_log(entry: dict):
    try:
        entry["ts"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        with open(AGENT_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        pass


def run_gw_agent(req_body: dict, gw_port: int = 8799) -> dict:
    prompt = str(req_body.get("prompt") or "").strip()
    if not prompt:
        return {"ok": False, "error": "missing 'prompt'"}

    model = str(req_body.get("model") or "cloud/deepseek-v4.1-flash")
    max_steps = max(1, min(8, int(req_body.get("max_steps") or 6)))
    max_tokens = max(512, min(8192, int(req_body.get("max_tokens") or 3072)))
    session_id = str(req_body.get("session_id") or f"gw-agent-{int(time.time())}")
    inject_compass = bool(req_body.get("inject_compass", True))
    policy = select_task_policy(prompt, req_body)
    allow_write = policy["allow_write"]
    allowed_tool_set = set(policy["tool_names"])
    active_schemas = [t for t in TOOLS_SCHEMA if t["function"]["name"] in allowed_tool_set]
    base_sys = str(req_body.get("system") or policy["system_rules"])
    compass = host_compass() if inject_compass else None
    sys_msg = base_sys + (_format_compass_block(compass) if compass else "")

    messages = [
        {"role": "system", "content": sys_msg},
        {"role": "user", "content": prompt},
    ]

    t_start = time.time()
    tool_trace = []
    wd_events = []
    usage_total = {"prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0, "cost_usd": 0.0}
    final_answer = ""
    steps_done = 0
    prev_tool_sig = ""
    force_defib_next = False
    force_defib_cache_shield = False

    for step in range(1, max_steps + 1):
        steps_done = step
        payload = {
            "model": model,
            "messages": messages,
            "tools": active_schemas,
            "tool_choice": "auto",
            "max_tokens": max_tokens,
            "temperature": 0.2,
        }
        if force_defib_next:
            force_defib_next = False
            if not force_defib_cache_shield:
                payload["thinking"] = {"type": "disabled"}
            payload["reasoning_effort"] = "low"
        req = urllib.request.Request(
            f"http://127.0.0.1:{gw_port}/v1/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer local-gw-agent",
                "X-Session-Id": session_id,
            },
        )
        t_llm = time.time()
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except Exception as e:
            return {"ok": False, "error": f"upstream llm call failed at step {step}: {e}", "tool_trace": tool_trace}
        llm_ms = round((time.time() - t_llm) * 1000.0, 1)

        u = data.get("usage") or {}
        usage_total["prompt_tokens"] += int(u.get("prompt_tokens") or 0)
        usage_total["completion_tokens"] += int(u.get("completion_tokens") or 0)
        usage_total["cached_tokens"] += int((u.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
        oc_cost = (u.get("opencode") or {}).get("list_cost")
        if oc_cost is not None:
            usage_total["cost_usd"] = round(usage_total["cost_usd"] + float(oc_cost), 6)

        ch = (data.get("choices") or [{}])[0]
        msg = ch.get("message") or {}
        tcs = msg.get("tool_calls") or []
        content = msg.get("content") or ""
        fin = ch.get("finish_reason") or ""

        # Gateway-root Thunder-Think post-LLM enforcement
        wd_post = _gw_wd.enforce_llm_response(fin, u, bool(tcs), content, session_id=session_id)
        if wd_post.get("action") == "kill_and_defib":
            wd_events.append({"step": step, "code": wd_post["code"], "action": "kill_and_defib"})
            force_defib_next = True
            force_defib_cache_shield = bool(wd_post.get("cache_shield"))
            messages.append({"role": "user", "content": wd_post["nudge"]})
            continue
        elif wd_post.get("action") == "warn":
            wd_events.append({"step": step, "code": wd_post["code"], "action": "warn"})

        if not tcs:
            if fin in ("length", "max_tokens") and content.strip() and step < max_steps:
                # Anti-truncation continuation so DS feedback is never cut off mid-sentence
                final_answer += content
                messages.append({"role": "assistant", "content": content})
                messages.append({"role": "user", "content": "请接着上一句继续补完剩余结论，不要重复前文。"})
                continue
            final_answer += content
            break

        messages.append({"role": "assistant", "content": content, "tool_calls": tcs})

        for tc in tcs:
            fn = tc.get("function") or {}
            tname = str(fn.get("name") or "")
            raw_args = fn.get("arguments") or "{}"
            try:
                parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
            except Exception:
                parsed_args = {}
            res = execute_tool(tname, parsed_args, session_id=session_id, prev_sig=prev_tool_sig, allow_write=allow_write)
            if res.get("ok"):
                prev_tool_sig = f"{tname}:{json.dumps(parsed_args, ensure_ascii=False, sort_keys=True)}"
            elif res.get("wd_code"):
                wd_events.append({"step": step, "code": res["wd_code"], "tool": tname})
            tool_trace.append({
                "step": step,
                "llm_ms": llm_ms,
                "tool": tname,
                "args": parsed_args,
                "ok": res.get("ok"),
                "exit_code": res.get("exit_code"),
                "wd_code": res.get("wd_code"),
                "tool_ms": res.get("ms"),
                "output_preview": (res.get("output") or "")[:240],
            })
            messages.append({
                "role": "tool",
                "tool_call_id": tc.get("id") or f"call_{step}_{tname}",
                "content": res.get("output") or "",
            })

    total_ms = round((time.time() - t_start) * 1000.0, 1)
    result = {
        "ok": True,
        "session_id": session_id,
        "model": model,
        "steps": steps_done,
        "total_ms": total_ms,
        "usage": usage_total,
        "compass_injected": bool(compass),
        "policy": {
            "read_only": policy["read_only"],
            "profiles": policy["profiles"],
            "rule_modules": policy["rule_modules"],
            "tools_allocated": policy["tool_names"],
        },
        "wd_events": wd_events,
        "tool_trace": tool_trace,
        "answer": final_answer,
    }
    _append_agent_log({
        "session_id": session_id,
        "model": model,
        "steps": steps_done,
        "total_ms": total_ms,
        "tools_used": [t["tool"] for t in tool_trace],
        "usage": usage_total,
    })
    return result


def run_dual_outpost(req_body: dict, gw_port: int = 8799) -> dict:
    """Dispatch dual-provider DeepSeek outposts (cloud + comd) in parallel under full gateway rules.

    Default read-only, session-isolated, zero interference with DSH main session.
    """
    req_body = req_body or {}
    outposts = req_body.get("outposts")
    base_prompt = str(req_body.get("prompt") or "").strip()
    ts = int(time.time())

    if not isinstance(outposts, list) or not outposts:
        if not base_prompt:
            return {"ok": False, "error": "missing 'outposts' list or 'prompt'"}
        outposts = [
            {
                "name": "outpost-cloud",
                "model": str(req_body.get("cloud_model") or "cloud/deepseek-v4.1-flash"),
                "prompt": base_prompt,
                "task_profile": req_body.get("task_profile") or "",
            },
            {
                "name": "outpost-comd",
                "model": str(req_body.get("comd_model") or "comd/deepseek/deepseek-v4.1-flash"),
                "prompt": base_prompt,
                "task_profile": req_body.get("task_profile") or "",
            },
        ]

    # Cap concurrency to 4 outposts to keep host & upstreams clean
    outposts = outposts[:4]
    default_allow_write = bool(req_body.get("allow_write", False))
    default_max_steps = max(1, min(8, int(req_body.get("max_steps") or 5)))
    default_max_tokens = max(512, min(8192, int(req_body.get("max_tokens") or 2048)))
    default_compass = bool(req_body.get("inject_compass", False))

    def _run_one(idx: int, spec: dict) -> dict:
        name = str(spec.get("name") or f"outpost-{idx+1}")
        sub_req = {
            "prompt": str(spec.get("prompt") or base_prompt).strip(),
            "model": str(spec.get("model") or ("cloud/deepseek-v4.1-flash" if idx % 2 == 0 else "comd/deepseek/deepseek-v4.1-flash")),
            "session_id": str(spec.get("session_id") or f"{name}-{ts}-{idx}"),
            "task_profile": spec.get("task_profile", req_body.get("task_profile") or ""),
            "tools": spec.get("tools"),
            "allow_write": bool(spec.get("allow_write", default_allow_write)),
            "inject_compass": bool(spec.get("inject_compass", default_compass)),
            "max_steps": max(1, min(8, int(spec.get("max_steps") or default_max_steps))),
            "max_tokens": max(512, min(8192, int(spec.get("max_tokens") or default_max_tokens))),
        }
        if spec.get("system"):
            sub_req["system"] = spec["system"]
        res = run_gw_agent(sub_req, gw_port=gw_port)
        res["outpost_name"] = name
        return res

    t0 = time.time()
    results = []
    with ThreadPoolExecutor(max_workers=len(outposts)) as pool:
        futs = [pool.submit(_run_one, i, sp) for i, sp in enumerate(outposts)]
        for f in futs:
            try:
                results.append(f.result())
            except Exception as e:
                results.append({"ok": False, "error": str(e)})

    wall_ms = round((time.time() - t0) * 1000.0, 1)
    total_cost = round(sum(float((r.get("usage") or {}).get("cost_usd") or 0.0) for r in results), 6)
    return {
        "ok": all(bool(r.get("ok")) for r in results),
        "outpost_count": len(results),
        "wall_ms": wall_ms,
        "total_cost_usd": total_cost,
        "results": results,
    }
