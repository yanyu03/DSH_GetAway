#!/usr/bin/env python3
"""session_recorder.py - Lightweight local Session JSONL recorder & read-only dissector for 8799 Gateway.

1. Automatically records every completed gateway step into:
     ~/.dsh/gateway/sessions/<conv_key>_YYYY-MM-DD.jsonl
   with pathology tags (normal / draft_in_thought / overthink_stall) for longitudinal research.
2. Provides read-only dissection (POST /telemetry/dissect) for both DSH exported .zip
   (session.v4.jsonl) and gateway-recorded .jsonl files, archiving structured Markdown reports
   under ~/.dsh/gateway/telemetry/.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
import zipfile
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

GW_DIR = Path(__file__).resolve().parent
SESSIONS_DIR = GW_DIR / "sessions"
TELEMETRY_DIR = GW_DIR / "telemetry"
REPORTS_DIR = TELEMETRY_DIR / "reports"
REPORTS_INDEX = REPORTS_DIR / "index.json"
DSH_SESSIONS_ROOT = Path.home() / ".dsh" / "sessions"
NODE_BIN = "/usr/local/bin/node"

_LOCK = threading.Lock()
_ALLOWED_DISSECT_ROOTS = (
    os.path.realpath(os.path.expanduser("~/Downloads")),
    os.path.realpath(str(SESSIONS_DIR)),
    os.path.realpath(str(DSH_SESSIONS_ROOT)),
    os.path.realpath(os.environ.get("AEGIS_WORKSPACE_ROOT", os.path.expanduser("~/workspace"))),
    os.path.realpath(os.environ.get("TMPDIR") or "/tmp"),
)


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def classify_pathology(out_tok: int, reasoning_tok: int, finish_reason: str, had_tool_calls: bool) -> str:
    if finish_reason in ("length", "max_tokens") and not had_tool_calls and out_tok >= 3500:
        return "overthink_stall"
    if reasoning_tok >= 4500 or out_tok >= 6000:
        return "draft_in_thought" if had_tool_calls else "overthink_spike"
    return "normal"


def record_step(
    conv: str,
    route: str,
    model: str,
    u: dict[str, Any],
    *,
    status: int = 200,
    wall_ms: float = 0.0,
    ttft_ms: float = 0.0,
    cost_usd: float = 0.0,
    finish_reason: str = "",
    had_tool_calls: bool = False,
    macro_flags: list[str] | None = None,
) -> dict[str, Any]:
    """Append one structured step record to ~/.dsh/gateway/sessions/<conv_key>_YYYY-MM-DD.jsonl."""
    ck = re.sub(r"[^A-Za-z0-9._-]", "_", str(conv or "default")[-12:]) or "default"
    in_tok = int(u.get("in") or 0)
    ca_tok = int(u.get("cached") or 0)
    out_tok = int(u.get("out") or 0)
    re_tok = int(u.get("reasoning") or 0)
    hit = round((ca_tok / in_tok), 4) if in_tok else 0.0
    pathology = classify_pathology(out_tok, re_tok, finish_reason, had_tool_calls)

    entry = {
        "ts": _now_iso(),
        "epoch": round(time.time(), 2),
        "conv_key": ck,
        "route": route,
        "model": model,
        "status": int(status),
        "in_tokens": in_tok,
        "cached_tokens": ca_tok,
        "cache_hit": hit,
        "out_tokens": out_tok,
        "reasoning_tokens": re_tok,
        "wall_ms": round(float(wall_ms), 1),
        "ttft_ms": round(float(ttft_ms), 1),
        "cost_usd": round(float(cost_usd), 6),
        "finish_reason": finish_reason,
        "had_tool_calls": bool(had_tool_calls),
        "pathology": pathology,
        "macro_flags": list(macro_flags or []),
    }

    try:
        with _LOCK:
            SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
            path = SESSIONS_DIR / f"{ck}_{datetime.now().strftime('%Y-%m-%d')}.jsonl"
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        pass
    return entry


def list_sessions(limit: int = 20) -> dict[str, Any]:
    SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
    files = sorted(SESSIONS_DIR.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)[:limit]
    items = []
    for p in files:
        rows = []
        try:
            for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.strip():
                    rows.append(json.loads(line))
        except Exception:
            continue
        if not rows:
            continue
        in_s = sum(int(r.get("in_tokens") or 0) for r in rows)
        ca_s = sum(int(r.get("cached_tokens") or 0) for r in rows)
        out_s = sum(int(r.get("out_tokens") or 0) for r in rows)
        cost_s = sum(float(r.get("cost_usd") or 0.0) for r in rows)
        patho = Counter(str(r.get("pathology") or "normal") for r in rows)
        items.append({
            "file": p.name,
            "path": str(p),
            "steps": len(rows),
            "in_tokens": in_s,
            "cache_hit_pct": round(ca_s / in_s * 100.0, 2) if in_s else 0.0,
            "out_tokens": out_s,
            "cost_usd": round(cost_s, 5),
            "pathology": dict(patho),
            "last_ts": rows[-1].get("ts"),
        })
    return {
        "ok": True,
        "sessions_dir": str(SESSIONS_DIR),
        "count": len(items),
        "sessions": items,
    }


def _is_allowed_dissect_path(path: str) -> bool:
    if not path:
        return False
    rp = os.path.realpath(os.path.expanduser(path))
    return any(rp == root or rp.startswith(root + os.sep) for root in _ALLOWED_DISSECT_ROOTS)


def dissect_session(path: str, write_report: bool = True) -> dict[str, Any]:
    """Read-only dissection of a DSH session .zip (session.v4.jsonl) or gateway .jsonl file."""
    if not path or not _is_allowed_dissect_path(path):
        return {
            "ok": False,
            "exit_code": 403,
            "error": "dissect path must be inside ~/Downloads, ~/.dsh/gateway/sessions, Anty, or $TMPDIR",
        }
    rp = Path(os.path.realpath(os.path.expanduser(path)))
    if not rp.is_file():
        return {"ok": False, "exit_code": 404, "error": f"file not found: {rp}"}

    # Read lines in memory (read-only)
    if rp.suffix.lower() == ".zip":
        with zipfile.ZipFile(rp) as zf:
            names = [n for n in zf.namelist() if n.endswith(".jsonl")]
            if not names:
                return {"ok": False, "exit_code": 400, "error": "no .jsonl found inside zip"}
            raw_text = zf.read(names[0]).decode("utf-8", errors="ignore")
            src_kind = f"dsh_zip:{names[0]}"
    elif rp.suffix.lower() in (".zstd", ".zst"):
        if not os.path.exists(NODE_BIN):
            return {"ok": False, "exit_code": 500, "error": "node zstd decoder not found"}
        cp = subprocess.run(
            [
                NODE_BIN,
                "-e",
                "const z=require('zlib'),fs=require('fs');process.stdout.write(z.zstdDecompressSync(fs.readFileSync(process.argv[1])));",
                str(rp),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=20,
        )
        if cp.returncode != 0:
            err = cp.stderr.decode("utf-8", errors="ignore")[:240]
            return {"ok": False, "exit_code": 500, "error": f"zstd decode failed: {err}"}
        raw_text = cp.stdout.decode("utf-8", errors="ignore")
        src_kind = f"dsh_zstd:{rp.name}"
    else:
        raw_text = rp.read_text(encoding="utf-8", errors="ignore")
        src_kind = "jsonl"

    objs = [json.loads(l) for l in raw_text.splitlines() if l.strip()]
    if not objs:
        return {"ok": False, "exit_code": 400, "error": "empty session file"}

    # Detect DSH v4 event stream vs gateway session jsonl
    is_dsh_v4 = any(isinstance(o, dict) and o.get("type") == "assistant/message" for o in objs[:200])

    if is_dsh_v4:
        ev_cnt = Counter(str(o.get("type") or "?") for o in objs)
        tool_cnt = Counter()
        thinks = []
        text_chars = 0
        for o in objs:
            t = o.get("type")
            d = o.get("data") or {}
            if t == "tool/call":
                tool_cnt[str(d.get("name") or "?")] += 1
            elif t == "assistant/message":
                cont = (d.get("message") or {}).get("content") or []
                t_txt = ""
                o_txt = ""
                for b in cont:
                    if not isinstance(b, dict):
                        continue
                    bt = b.get("type")
                    if bt in ("reasoning", "thinking"):
                        t_txt += str(b.get("text") or b.get("thinking") or "")
                    elif bt == "text":
                        o_txt += str(b.get("text") or "")
                text_chars += len(o_txt)
                if t_txt:
                    code_lines = sum(
                        1 for ln in t_txt.splitlines()
                        if re.search(r"^\s*(#|def |int |static |return |if |for |while |\{|\})", ln)
                    )
                    doubts = len(re.findall(r"\b(wait|actually|hold on|let's check|hmm|but)\b", t_txt, re.I))
                    thinks.append({
                        "seq": o.get("seq"),
                        "turn": d.get("turn"),
                        "step": d.get("step"),
                        "think_chars": len(t_txt),
                        "out_chars": len(o_txt),
                        "code_lines": code_lines,
                        "self_doubt": doubts,
                    })
        total_think = sum(x["think_chars"] for x in thinks)
        top_spikes = sorted(thinks, key=lambda x: -x["think_chars"])[:5]
        summary = {
            "format": "dsh_session_v4",
            "source": str(rp),
            "source_kind": src_kind,
            "events_total": len(objs),
            "turns": ev_cnt.get("turn/start", 0),
            "steps": ev_cnt.get("step/start", 0),
            "tool_calls_total": ev_cnt.get("tool/call", 0),
            "retries": ev_cnt.get("llm/retry", 0),
            "compactions": ev_cnt.get("compaction/start", 0),
            "thinking_blocks": len(thinks),
            "thinking_total_chars": total_think,
            "text_total_chars": text_chars,
            "think_to_text_ratio": round(total_think / text_chars, 2) if text_chars else None,
            "buckets": {
                "lt_2k": sum(1 for x in thinks if x["think_chars"] < 2000),
                "2k_to_8k": sum(1 for x in thinks if 2000 <= x["think_chars"] < 8000),
                "8k_to_20k": sum(1 for x in thinks if 8000 <= x["think_chars"] < 20000),
                "ge_20k": sum(1 for x in thinks if x["think_chars"] >= 20000),
            },
            "top_tools": tool_cnt.most_common(10),
            "top_thinking_spikes": top_spikes,
        }
    else:
        in_s = sum(int(r.get("in_tokens") or 0) for r in objs)
        ca_s = sum(int(r.get("cached_tokens") or 0) for r in objs)
        out_s = sum(int(r.get("out_tokens") or 0) for r in objs)
        re_s = sum(int(r.get("reasoning_tokens") or 0) for r in objs)
        cost_s = sum(float(r.get("cost_usd") or 0.0) for r in objs)
        patho = Counter(str(r.get("pathology") or "normal") for r in objs)
        summary = {
            "format": "gateway_session_jsonl",
            "source": str(rp),
            "steps": len(objs),
            "in_tokens": in_s,
            "cached_tokens": ca_s,
            "cache_hit_pct": round(ca_s / in_s * 100.0, 2) if in_s else 0.0,
            "out_tokens": out_s,
            "reasoning_tokens": re_s,
            "cost_usd": round(cost_s, 5),
            "pathology": dict(patho),
        }

    report_path = ""
    if write_report:
        TELEMETRY_DIR.mkdir(parents=True, exist_ok=True)
        safe_stem = re.sub(r"[^A-Za-z0-9._-]", "_", rp.stem)[:60]
        rep = TELEMETRY_DIR / f"dissect_{safe_stem}.md"
        md = [
            f"# Session 解剖研究报告：`{rp.name}`",
            "",
            f"- **解剖时间**：`{_now_iso()}`",
            f"- **格式**：`{summary['format']}`",
            "",
            "```json",
            json.dumps(summary, ensure_ascii=False, indent=2),
            "```",
            "",
        ]
        rep.write_text("\n".join(md), encoding="utf-8")
        report_path = str(rep)

    return {"ok": True, "exit_code": 200, "report_path": report_path, "summary": summary}


def _resolve_dsh_session_path(session_id: str = "", explicit_path: str = "") -> tuple[str, str]:
    """Locate a DSH session file (read-only) by explicit path, session_id, or latest active session."""
    if explicit_path:
        return explicit_path, session_id or Path(explicit_path).stem

    sid = re.sub(r"[^A-Za-z0-9._-]", "", (session_id or "").strip())
    # 1. Exact match under ~/.dsh/sessions/**/<sid>/session.v4.jsonl.zstd
    if sid and DSH_SESSIONS_ROOT.is_dir():
        hits = sorted(
            DSH_SESSIONS_ROOT.glob(f"*/{sid}/session.v4.jsonl.zstd"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if hits:
            return str(hits[0]), sid
        hits_zip = sorted(
            Path.home().joinpath("Downloads").glob(f"*{sid}*.zip"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if hits_zip:
            return str(hits_zip[0]), sid

    # 2. If session_id omitted or 'latest', pick the most recently modified live DSH session
    if not sid or sid.lower() == "latest":
        if DSH_SESSIONS_ROOT.is_dir():
            live = sorted(
                DSH_SESSIONS_ROOT.glob("*/*/session.v4.jsonl.zstd"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            if live:
                return str(live[0]), live[0].parent.name
    return "", sid


def submit_session_report(req: dict[str, Any]) -> dict[str, Any]:
    """Allow DSH to self-submit its own Session for human review; gateway dissects & serializes it."""
    req = req or {}
    req_sid = str(req.get("session_id") or "latest").strip()
    req_path = str(req.get("path") or "").strip()
    title = str(req.get("title") or "DSH Session Self-Report")[:120]
    dsh_summary = str(req.get("summary") or "").strip()[:2000]
    artifacts = req.get("artifacts") or []
    if not isinstance(artifacts, list):
        artifacts = [str(artifacts)]
    artifacts = [str(a)[:200] for a in artifacts[:20]]
    note = str(req.get("note") or "").strip()[:500]

    resolved_path, resolved_sid = _resolve_dsh_session_path(req_sid, req_path)
    if not resolved_path:
        return {
            "ok": False,
            "exit_code": 404,
            "error": f"could not locate DSH session for session_id='{req_sid}' path='{req_path}'",
        }

    dis = dissect_session(resolved_path, write_report=False)
    if not dis.get("ok"):
        return dis

    summary = dis["summary"]
    now_iso = _now_iso()
    ts_tag = datetime.now().strftime("%Y%m%d-%H%M%S")
    safe_sid = re.sub(r"[^A-Za-z0-9._-]", "_", resolved_sid or "session")[:48]

    md_lines = [
        f"# DSH 主动呈报 Session 报告：{title}",
        "",
        f"- **呈报时间**：`{now_iso}`",
        f"- **Session ID**：`{resolved_sid}`",
        f"- **原始轨迹**：`{summary.get('source')}`（`{summary.get('source_kind')}`）",
    ]
    if note:
        md_lines.append(f"- **备注**：{note}")
    md_lines.append("")
    if dsh_summary:
        md_lines += ["## 1. DSH 自述摘要", "", dsh_summary, ""]
    if artifacts:
        md_lines += ["## 2. DSH 声明的交付物", ""] + [f"- `{a}`" for a in artifacts] + [""]

    md_lines += [
        "## 3. 网关客观解剖（实测指标）",
        "",
        f"- **事件总数**：`{summary.get('events_total', summary.get('steps'))}` | **Turn**：`{summary.get('turns', '-')}` | **Step**：`{summary.get('steps', '-')}`",
        f"- **工具调用**：`{summary.get('tool_calls_total', '-')}` | **重试**：`{summary.get('retries', 0)}` | **压缩**：`{summary.get('compactions', 0)}`",
        f"- **思考链总字数**：`{summary.get('thinking_total_chars', '-')}` | **正式文本字数**：`{summary.get('text_total_chars', '-')}` | **思考/输出比**：`{summary.get('think_to_text_ratio', '-')}`",
        f"- **思考长度分布**：`{json.dumps(summary.get('buckets') or {}, ensure_ascii=False)}`",
        f"- **常用工具 Top**：`{json.dumps(summary.get('top_tools') or [], ensure_ascii=False)}`",
        "",
        "### 最长思考峰值 Top-5",
        "",
        "| Seq | Turn | Step | 思考字数 | 输出字数 | 脑内代码行 | 自我拉扯词 |",
        "|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for sp in (summary.get("top_thinking_spikes") or []):
        md_lines.append(
            f"| {sp.get('seq')} | {sp.get('turn')} | {sp.get('step')} | "
            f"{sp.get('think_chars')} | {sp.get('out_chars')} | "
            f"{sp.get('code_lines')} | {sp.get('self_doubt')} |"
        )
    md_lines.append("")
    md_text = "\n".join(md_lines)

    with _LOCK:
        REPORTS_DIR.mkdir(parents=True, exist_ok=True)
        rep_path = REPORTS_DIR / f"report_{ts_tag}_{safe_sid}.md"
        rep_path.write_text(md_text, encoding="utf-8")

        idx_list = []
        if REPORTS_INDEX.exists():
            try:
                idx_list = json.loads(REPORTS_INDEX.read_text(encoding="utf-8"))
                if not isinstance(idx_list, list):
                    idx_list = []
            except Exception:
                idx_list = []
        idx_entry = {
            "submitted_at": now_iso,
            "session_id": resolved_sid,
            "title": title,
            "report_path": str(rep_path),
            "events_total": summary.get("events_total", summary.get("steps")),
            "turns": summary.get("turns"),
            "steps": summary.get("steps"),
            "think_to_text_ratio": summary.get("think_to_text_ratio"),
            "ge_20k_spikes": (summary.get("buckets") or {}).get("ge_20k", 0),
        }
        idx_list.append(idx_entry)
        idx_list = idx_list[-100:]
        tmp = REPORTS_INDEX.with_suffix(".tmp")
        tmp.write_text(json.dumps(idx_list, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, REPORTS_INDEX)

    return {
        "ok": True,
        "exit_code": 200,
        "session_id": resolved_sid,
        "report_path": str(rep_path),
        "view_endpoint": "GET http://127.0.0.1:8799/telemetry/reports?latest=1",
        "metrics": {
            "events_total": summary.get("events_total", summary.get("steps")),
            "turns": summary.get("turns"),
            "steps": summary.get("steps"),
            "think_to_text_ratio": summary.get("think_to_text_ratio"),
            "buckets": summary.get("buckets"),
        },
    }


def list_session_reports(limit: int = 20, latest_md: bool = False) -> dict[str, Any]:
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    idx_list = []
    if REPORTS_INDEX.exists():
        try:
            idx_list = json.loads(REPORTS_INDEX.read_text(encoding="utf-8"))
        except Exception:
            idx_list = []
    if latest_md:
        if not idx_list:
            return {"ok": True, "markdown": "# 暂无 DSH 呈报的 Session 报告\n"}
        rp = Path(idx_list[-1].get("report_path") or "")
        if rp.is_file():
            return {"ok": True, "markdown": rp.read_text(encoding="utf-8", errors="ignore")}
        return {"ok": True, "markdown": "# 最新报告文件不存在\n"}
    return {
        "ok": True,
        "reports_dir": str(REPORTS_DIR),
        "count": len(idx_list),
        "reports": list(reversed(idx_list[-limit:])),
    }
