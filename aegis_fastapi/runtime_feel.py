"""Cross-platform RuntimeFeel probe (default built-in, zero host hardcoding)."""
from __future__ import annotations

import os
import platform
import shutil
import subprocess
import threading
import time
from typing import Any

_CACHE_LOCK = threading.Lock()
_CACHE_SNAPSHOT: dict[str, Any] | None = None
_CACHE_TIMESTAMP: float = 0.0
_CACHE_TTL_SECONDS: float = 300.0


def _run_probe(argv: list[str], timeout: float = 1.5) -> tuple[bool, str]:
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
            shell=False,
            stdin=subprocess.DEVNULL,
        )
        out = (proc.stdout or proc.stderr or "").strip()
        return proc.returncode == 0, out.splitlines()[0] if out else ""
    except Exception:
        return False, ""


def _detect_shell() -> dict[str, str]:
    system = platform.system()
    if system == "Windows":
        for candidate, kind in (("pwsh", "pwsh"), ("powershell", "powershell"), ("cmd", "cmd")):
            exe = shutil.which(candidate)
            if exe:
                ver_arg = ["-NoProfile", "-Command", "$PSVersionTable.PSVersion.ToString()"] if kind != "cmd" else ["/c", "ver"]
                _, ver = _run_probe([exe] + ver_arg)
                return {"kind": kind, "path": exe, "version": ver}
        return {"kind": "Unknown", "path": "", "version": ""}

    env_shell = os.environ.get("SHELL", "")
    candidates = [env_shell] if env_shell else []
    candidates.extend(["zsh", "bash", "sh"])
    for cand in candidates:
        exe = cand if (os.path.isabs(cand) and os.path.isfile(cand)) else shutil.which(cand)
        if not exe:
            continue
        name = os.path.basename(exe).lower()
        kind = name if name in ("zsh", "bash", "sh", "fish") else "sh"
        _, ver = _run_probe([exe, "--version"])
        return {"kind": kind, "path": exe, "version": ver}
    return {"kind": "Unknown", "path": "", "version": ""}


def _detect_dialects() -> dict[str, str]:
    system = platform.system()
    if system == "Windows":
        return {"grep_flavor": "NONE", "stat_flavor": "WINDOWS", "sed_flavor": "NONE"}
    _, grep_v = _run_probe(["grep", "--version"])
    grep_flavor = "GNU" if "GNU" in grep_v else ("BSD" if "BSD" in grep_v or system == "Darwin" else "POSIX")
    stat_flavor = "BSD" if system == "Darwin" else "GNU"
    sed_flavor = "BSD" if system == "Darwin" else "GNU"
    return {"grep_flavor": grep_flavor, "stat_flavor": stat_flavor, "sed_flavor": sed_flavor}


def probe_runtime_feel(force: bool = False) -> dict[str, Any]:
    """Return cached or freshly probed host/shell/dialect/toolchain runtime facts."""
    global _CACHE_SNAPSHOT, _CACHE_TIMESTAMP
    now = time.time()
    with _CACHE_LOCK:
        if not force and _CACHE_SNAPSHOT is not None and (now - _CACHE_TIMESTAMP) < _CACHE_TTL_SECONDS:
            return dict(_CACHE_SNAPSHOT)

    t0 = time.perf_counter()
    shell_info = _detect_shell()
    dialects = _detect_dialects()
    py_exe = shutil.which("python3") or shutil.which("python") or ""
    _, py_ver = _run_probe([py_exe, "--version"]) if py_exe else (False, "")
    node_exe = shutil.which("node") or ""
    _, node_ver = _run_probe([node_exe, "--version"]) if node_exe else (False, "")

    snapshot: dict[str, Any] = {
        "ok": True,
        "module": "runtime_feel",
        "probe_wall_ms": round((time.perf_counter() - t0) * 1000, 1),
        "host": {
            "system": platform.system(),
            "release": platform.release(),
            "machine": platform.machine(),
        },
        "shell": shell_info,
        "dialects": dialects,
        "toolchains": {
            "python": {"path": py_exe, "version": py_ver},
            "node": {"path": node_exe, "version": node_ver},
        },
    }
    with _CACHE_LOCK:
        _CACHE_SNAPSHOT = snapshot
        _CACHE_TIMESTAMP = time.time()
    return dict(snapshot)
