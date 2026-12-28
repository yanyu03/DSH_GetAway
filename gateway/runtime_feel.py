#!/usr/bin/env python3
"""
Runtime Feel Layer (v0.2) — Cross-Platform Self-Probing Host & Shell Fingerprint Engine.

Instead of hardcoding OS assumptions, Runtime Feel runs fast, strictly read-only micro-probes
against the live execution environment to identify:
  1. Active shell identity: zsh / bash / sh / pwsh7 / powershell5 / cmd / Unknown
  2. CLI dialect behavior: BSD vs GNU grep/sed/stat (or Windows native)
  3. Live toolchains & local gateway ports (8799, 8788)
  4. Adaptive execution policy + fail-safe readonly degradation when shell is Unknown
"""

import json
import os
import platform
import shutil
import subprocess
import sys
import time
import urllib.request

_CACHE = {"ts": 0.0, "data": None}
_CACHE_TTL_S = 30.0


def _probe(cmd, timeout=1.5):
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
        )
        return {
            "ok": proc.returncode == 0,
            "rc": proc.returncode,
            "stdout": (proc.stdout or "").strip(),
            "stderr": (proc.stderr or "").strip(),
            "ms": round((time.perf_counter() - t0) * 1000, 1),
        }
    except Exception as e:
        return {
            "ok": False,
            "rc": -1,
            "stdout": "",
            "stderr": str(e),
            "ms": round((time.perf_counter() - t0) * 1000, 1),
        }


def detect_shell_from_runtime():
    """Empirically probe the active shell binary and version."""
    is_win = (os.name == "nt")
    candidates = []

    if is_win:
        # Prefer PowerShell 7 (pwsh) -> Windows PowerShell 5.1 -> cmd
        for name in ("pwsh", "powershell", "cmd"):
            p = shutil.which(name)
            if p and p not in candidates:
                candidates.append(p)
        comspec = os.environ.get("COMSPEC") or ""
        if comspec and os.path.exists(comspec) and comspec not in candidates:
            candidates.append(comspec)
    else:
        shell_env = os.environ.get("SHELL") or ""
        if shell_env and os.path.exists(shell_env):
            candidates.append(shell_env)
        for name in ("zsh", "bash", "pwsh", "sh"):
            p = shutil.which(name)
            if p and p not in candidates:
                candidates.append(p)

    for primary in candidates:
        base = os.path.basename(primary).lower()
        if "zsh" in base:
            r = _probe([primary, "-c", "printf 'ZSH:%s' \"$ZSH_VERSION\""])
            if r["ok"] and r["stdout"].startswith("ZSH:"):
                return {"kind": "zsh", "version": r["stdout"].split(":", 1)[1], "bin": primary, "probe_ms": r["ms"]}
        elif "pwsh" in base or "powershell" in base:
            r = _probe([primary, "-NoProfile", "-Command", "$PSVersionTable.PSVersion.ToString()"], timeout=3.0)
            if r["ok"] and r["stdout"]:
                major = r["stdout"].split(".")[0]
                kind = "pwsh7" if major.isdigit() and int(major) >= 7 else "powershell5"
                return {"kind": kind, "version": r["stdout"], "bin": primary, "probe_ms": r["ms"]}
        elif "bash" in base:
            r = _probe([primary, "-c", "printf 'BASH:%s' \"$BASH_VERSION\""])
            if r["ok"] and r["stdout"].startswith("BASH:"):
                return {"kind": "bash", "version": r["stdout"].split(":", 1)[1], "bin": primary, "probe_ms": r["ms"]}
        elif base in ("cmd", "cmd.exe"):
            r = _probe([primary, "/c", "ver"])
            if r["ok"] and r["stdout"]:
                return {"kind": "cmd", "version": r["stdout"], "bin": primary, "probe_ms": r["ms"]}
        elif base == "sh":
            return {"kind": "sh", "version": "posix", "bin": primary, "probe_ms": 0.0}

    return {"kind": "Unknown", "version": "", "bin": candidates[0] if candidates else "", "probe_ms": 0.0}


def detect_cli_dialects(shell_kind: str):
    """Empirically test CLI dialect flags rather than guessing by OS."""
    if shell_kind in ("pwsh7", "powershell5", "cmd"):
        return {
            "grep_pcre": False,
            "grep_flavor": "Windows-Native (Select-String)",
            "sed_flavor": "Windows-Native",
            "stat_flavor": "Windows-Native (Get-Item)",
        }

    dialects = {}
    if shutil.which("grep"):
        r_grep = _probe(["grep", "-P", "a"], timeout=1.0)
        dialects["grep_pcre"] = (r_grep["rc"] != 2 and "invalid option" not in r_grep["stderr"].lower())
        dialects["grep_flavor"] = "GNU" if dialects["grep_pcre"] else "BSD"
    else:
        dialects["grep_pcre"] = False
        dialects["grep_flavor"] = "Missing"

    if shutil.which("sed"):
        r_sed = _probe(["sed", "--version"], timeout=1.0)
        dialects["sed_flavor"] = "GNU" if r_sed["ok"] else "BSD"
    else:
        dialects["sed_flavor"] = "Missing"

    if shutil.which("stat"):
        r_stat_bsd = _probe(["stat", "-f", "%z", "/dev/null"], timeout=1.0)
        r_stat_gnu = _probe(["stat", "-c", "%s", "/dev/null"], timeout=1.0)
        dialects["stat_flavor"] = "BSD (-f %z)" if r_stat_bsd["ok"] else ("GNU (-c %s)" if r_stat_gnu["ok"] else "Unknown")
    else:
        dialects["stat_flavor"] = "Missing"
    return dialects


def detect_toolchains():
    tools = {}
    for name in ("python3", "python", "node", "jq", "git", "rg", "fd", "xcodebuild", "adb", "nvidia-smi", "pwsh", "douyin-open-cli"):
        tools[name] = shutil.which(name) is not None
    # Normalize python availability
    tools["python_any"] = bool(tools.get("python3") or tools.get("python"))
    for port in (8799, 8788):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=0.4) as resp:
                tools[f"gw_{port}"] = (resp.status == 200)
        except Exception:
            tools[f"gw_{port}"] = False
    return tools


def build_policy_from_feel(shell_info: dict, dialects: dict, tools: dict) -> dict:
    """Synthesize adaptive execution rules & capability degradation purely from Feel probes."""
    kind = shell_info.get("kind") or "Unknown"
    rules = []
    mode = "standard_adaptive"

    if kind in ("zsh", "bash", "sh"):
        if dialects.get("grep_flavor") == "BSD":
            rules.append("POSIX/BSD shell detected: use `grep -E`, `find`, `stat -f %z`, `sed -i ''` (avoid GNU-only flags).")
        else:
            rules.append("GNU/POSIX shell detected: standard GNU grep/sed/stat supported.")
    elif kind == "pwsh7":
        rules.append("PowerShell 7 detected: use pwsh syntax (`&&` supported); write files as UTF-8 without BOM.")
    elif kind == "powershell5":
        rules.append("Legacy PowerShell 5.1 detected: DO NOT use `&&` (use `;` + `$?`); avoid `Set-Content -Encoding UTF8` BOM trap.")
    elif kind == "cmd":
        rules.append("Windows cmd.exe detected: prefer invoking `python` directly for complex logic; avoid POSIX shell idioms.")
    else:
        mode = "fail_safe_readonly"
        rules.append("Shell kind is Unknown: enforce strict READ-ONLY fail-safe mode until shell identity is verified.")

    available_caps = []
    degraded_caps = []
    cap_map = [
        ("xcode_metal", tools.get("xcodebuild")),
        ("android_adb", tools.get("adb")),
        ("nvidia_gpu", tools.get("nvidia-smi")),
        ("local_llm_8788", tools.get("gw_8788")),
        ("aegis_gw_8799", tools.get("gw_8799")),
        ("douyin_open_cli", tools.get("douyin-open-cli")),
    ]
    for cap, ok in cap_map:
        (available_caps if ok else degraded_caps).append(cap)

    return {
        "mode": mode,
        "rules": rules,
        "available_capabilities": available_caps,
        "degraded_capabilities": degraded_caps,
    }


def feel_snapshot(force: bool = False) -> dict:
    """Return cached or freshly probed Runtime Feel snapshot."""
    now = time.time()
    if not force and _CACHE["data"] is not None and (now - _CACHE["ts"]) < _CACHE_TTL_S:
        return dict(_CACHE["data"], cached=True)

    t0 = time.perf_counter()
    shell_info = detect_shell_from_runtime()
    dialects = detect_cli_dialects(shell_info["kind"])
    tools = detect_toolchains()
    policy = build_policy_from_feel(shell_info, dialects, tools)
    total_ms = round((time.perf_counter() - t0) * 1000, 1)

    snap = {
        "ok": True,
        "feel_version": "0.2",
        "cached": False,
        "probed_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "probe_wall_ms": total_ms,
        "host": {
            "system": platform.system(),
            "release": platform.release(),
            "machine": platform.machine(),
            "python": platform.python_version(),
        },
        "shell": shell_info,
        "dialects": dialects,
        "toolchains": tools,
        "adaptive_policy": policy,
    }
    _CACHE["ts"] = now
    _CACHE["data"] = snap
    return snap


if __name__ == "__main__":
    snap = feel_snapshot(force=True)
    print(json.dumps(snap, ensure_ascii=False, indent=2))
    if "--self-test" in sys.argv:
        # Verify Unknown Fail-Safe and Windows PowerShell 5.1/7 synthesis
        p_unk = build_policy_from_feel({"kind": "Unknown"}, {}, {})
        assert p_unk["mode"] == "fail_safe_readonly", p_unk
        p_ps5 = build_policy_from_feel({"kind": "powershell5"}, {}, {"nvidia-smi": True})
        assert "DO NOT use `&&`" in p_ps5["rules"][0] and "nvidia_gpu" in p_ps5["available_capabilities"]
        p_ps7 = build_policy_from_feel({"kind": "pwsh7"}, {}, {"nvidia-smi": True, "gw_8788": True})
        assert "PowerShell 7" in p_ps7["rules"][0] and "local_llm_8788" in p_ps7["available_capabilities"]
        print("\n[PASS] Runtime Feel self-test passed (live probe + pwsh7/powershell5/Unknown fail-safe).")
