#!/usr/bin/env python3
"""Offline unit tests & secret/PII leak gate for Aegis DSH Gateway."""
from __future__ import annotations

import os
import py_compile
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "gateway"))

import config  # noqa: E402
import macro_controller  # noqa: E402
import gw_tools  # noqa: E402


def test_syntax() -> None:
    py_files = list(REPO.rglob("*.py"))
    assert len(py_files) >= 8, f"expected >=8 python files, got {len(py_files)}"
    for p in py_files:
        py_compile.compile(str(p), doraise=True)
    print(f"[PASS] py_compile ({len(py_files)} files)")


def test_openapi_and_presets() -> None:
    spec = config.openapi_spec()
    assert spec["openapi"] == "3.0.3"
    assert "/api/v1/agent/outpost" in spec["paths"]
    assert "/api/v1/telemetry/session-report" in spec["paths"]
    presets = sorted(p.stem for p in (REPO / "presets").glob("*.md"))
    for req in ("anty", "chat", "cordis", "raw", "standard"):
        assert req in presets, f"missing preset {req}"
    print(f"[PASS] openapi ({len(spec['paths'])} paths) & presets ({presets})")


def test_default_readonly_and_policy() -> None:
    pol = gw_tools.select_task_policy("check python uv")
    assert pol["read_only"] is True
    assert "python" in pol["rule_modules"]

    deny = gw_tools.xcode_dispatch({"action": "metal_compile", "src": "/tmp/a.metal"})
    assert deny["ok"] is False and deny["exit_code"] == 403
    print("[PASS] default read-only & task-scoped policy")


def test_no_draft_signal() -> None:
    conv = "ut-open-src-nodraft"
    macro_controller.record_post_response(
        conv, "deepseek/deepseek-v4.1-flash", "comd",
        {"in": 48000, "cached": 46000, "unc": 2000, "out": 6500, "reasoning": 5000},
        finish_reason="tool_calls", had_tool_calls=True,
    )
    req = {
        "model": "deepseek/deepseek-v4.1-flash",
        "messages": [
            {"role": "user", "content": "next"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "bash", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "ok"},
        ],
    }
    macro_controller.apply_pre_request(req, conv=conv, model="deepseek/deepseek-v4.1-flash", protocol="openai", headers={})
    assert "thinking" not in req
    assert "无需在思考里提前默写" in req["messages"][-1]["content"]
    print("[PASS] GW-MACRO v2 no-draft positive signal (KV-Cache safe)")


def test_zero_secrets_or_personal_paths() -> None:
    secret_pats = [
        (re.compile(r"/Users/macos\b"), "hardcoded personal macOS home path"),
        (re.compile(r"\bsk-[A-Za-z0-9]{20,}\b"), "possible API key (sk-...)"),
        (re.compile(r"Bearer\s+[A-Za-z0-9._-]{24,}"), "possible hardcoded Bearer token"),
        (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"), "private key block"),
    ]
    hits = []
    for p in REPO.rglob("*"):
        if not p.is_file() or ".git" in p.parts or "__pycache__" in p.parts:
            continue
        if p.name == Path(__file__).name:
            continue
        txt = p.read_text(encoding="utf-8", errors="ignore")
        for pat, desc in secret_pats:
            m = pat.search(txt)
            if m:
                hits.append(f"{p.relative_to(REPO)}: {desc} -> {m.group(0)[:40]}")
    assert not hits, "SECRET/PII GATE FAILED:\n  " + "\n  ".join(hits)
    print("[PASS] zero secrets / zero personal paths leak gate")


if __name__ == "__main__":
    test_syntax()
    test_openapi_and_presets()
    test_default_readonly_and_policy()
    test_no_draft_signal()
    test_zero_secrets_or_personal_paths()
    print("ALL_STANDARD_GATEWAY_TESTS_PASSED")
