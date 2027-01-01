"""Lightweight optional async persistence ledger for Aegis FastAPI Gateway (v1.2.0-rc3).

Modes:
  - "off"    : zero disk I/O (default on `cloud` profile to preserve VPS disk life)
  - "jsonl"  : daily rotating YYYY-MM-DD.jsonl files under ledger_dir (default on `local`/`sandbox`)
  - "sqlite" : single SQLite WAL file (ledger.sqlite) under ledger_dir using stdlib sqlite3

Privacy invariant:
  NEVER stores prompt text, completion text, command stdout/stderr, API keys, or raw tokens.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from aegis_fastapi.config import resolve_user_path, safe_chmod_600


class AegisLedger:
    """Thread-safe buffered ledger with zero-blocking enqueue and periodic flush."""

    def __init__(self, mode: str = "jsonl", ledger_dir: str = "~/.aegis/ledger") -> None:
        m = (mode or "off").strip().lower()
        self.mode = m if m in ("off", "jsonl", "sqlite") else "off"
        self.base_dir: Path = resolve_user_path(ledger_dir)
        self._lock = threading.Lock()
        self._queue: list[dict[str, Any]] = []
        self._flushed_total = 0
        self._last_flush_ts = 0.0
        self._sqlite_inited = False

    def _ensure_dir(self) -> None:
        if self.mode == "off":
            return
        self.base_dir.mkdir(parents=True, exist_ok=True)

    def _ensure_sqlite(self) -> Path:
        self._ensure_dir()
        db_path = self.base_dir / "ledger.sqlite"
        if not self._sqlite_inited:
            conn = sqlite3.connect(str(db_path), timeout=5.0)
            try:
                conn.execute("PRAGMA journal_mode=WAL;")
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS events (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        ts REAL NOT NULL,
                        kind TEXT NOT NULL,
                        tenant TEXT NOT NULL,
                        payload TEXT NOT NULL
                    )
                    """
                )
                conn.execute("CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_events_kind ON events(kind);")
                conn.commit()
            finally:
                conn.close()
            safe_chmod_600(db_path)
            self._sqlite_inited = True
        return db_path

    def _enqueue(self, event: dict[str, Any]) -> None:
        if self.mode == "off":
            return
        with self._lock:
            self._queue.append(event)
            if len(self._queue) > 2000:
                self._queue = self._queue[-2000:]

    def record_llm(
        self,
        *,
        tenant: str,
        provider: str,
        model: str,
        prompt_tokens: int,
        completion_tokens: int,
        cached_tokens: int,
        ttft_ms: float = 0.0,
        total_ms: float = 0.0,
        status_code: int = 200,
        truncated: bool = False,
    ) -> None:
        self._enqueue(
            {
                "kind": "llm",
                "ts": round(time.time(), 2),
                "tenant": str(tenant or "local")[:40],
                "provider": str(provider or "")[:40],
                "model": str(model or "")[:80],
                "prompt_tokens": int(prompt_tokens or 0),
                "completion_tokens": int(completion_tokens or 0),
                "cached_tokens": int(cached_tokens or 0),
                "ttft_ms": round(float(ttft_ms or 0.0), 1),
                "total_ms": round(float(total_ms or 0.0), 1),
                "status_code": int(status_code or 200),
                "truncated": bool(truncated),
            }
        )

    def record_cmd(
        self,
        *,
        tenant: str,
        phase: str,
        head: str,
        status_code: int,
        error_code: str = "",
        offending_slot: str = "",
        quota_after: int | None = None,
    ) -> None:
        self._enqueue(
            {
                "kind": "cmd",
                "ts": round(time.time(), 2),
                "tenant": str(tenant or "local")[:40],
                "phase": str(phase or "prepare")[:16],
                "head": str(head or "")[:48],
                "status_code": int(status_code or 200),
                "error_code": str(error_code or "")[:64],
                "offending_slot": str(offending_slot or "")[:24],
                "quota_after": quota_after,
            }
        )

    def record_rule(
        self,
        *,
        tenant: str,
        rule_id: str,
        approx_tokens: int,
    ) -> None:
        self._enqueue(
            {
                "kind": "rule",
                "ts": round(time.time(), 2),
                "tenant": str(tenant or "local")[:40],
                "rule_id": str(rule_id or "")[:64],
                "approx_tokens": int(approx_tokens or 0),
            }
        )

    def flush(self) -> int:
        """Flush buffered events to disk. Returns count written (always 0 when mode='off')."""
        if self.mode == "off":
            return 0
        with self._lock:
            if not self._queue:
                return 0
            batch = self._queue
            self._queue = []

        written = 0
        try:
            if self.mode == "jsonl":
                self._ensure_dir()
                by_day: dict[str, list[dict[str, Any]]] = {}
                for ev in batch:
                    day = datetime.fromtimestamp(float(ev["ts"]), tz=timezone.utc).strftime("%Y-%m-%d")
                    by_day.setdefault(day, []).append(ev)
                for day, rows in by_day.items():
                    fpath = self.base_dir / f"{day}.jsonl"
                    is_new = not fpath.exists()
                    with open(fpath, "a", encoding="utf-8") as f:
                        for row in rows:
                            f.write(json.dumps(row, ensure_ascii=False) + "\n")
                            written += 1
                    if is_new:
                        safe_chmod_600(fpath)
            elif self.mode == "sqlite":
                db_path = self._ensure_sqlite()
                conn = sqlite3.connect(str(db_path), timeout=5.0)
                try:
                    conn.executemany(
                        "INSERT INTO events (ts, kind, tenant, payload) VALUES (?, ?, ?, ?)",
                        [
                            (float(ev["ts"]), str(ev["kind"]), str(ev.get("tenant") or "local"), json.dumps(ev, ensure_ascii=False))
                            for ev in batch
                        ],
                    )
                    conn.commit()
                    written = len(batch)
                finally:
                    conn.close()
        except Exception:
            # Never crash gateway on disk error; re-queue tail safely
            with self._lock:
                self._queue = (batch + self._queue)[-2000:]
            return 0

        with self._lock:
            self._flushed_total += written
            self._last_flush_ts = round(time.time(), 2)
        return written

    def _load_events_since(self, cutoff_ts: float, kind: str | None = None) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        if self.mode == "jsonl" and self.base_dir.is_dir():
            # Read daily files covering cutoff..today
            start_day = datetime.fromtimestamp(cutoff_ts, tz=timezone.utc).date()
            end_day = datetime.now(tz=timezone.utc).date()
            cur = start_day
            while cur <= end_day:
                fpath = self.base_dir / f"{cur.strftime('%Y-%m-%d')}.jsonl"
                if fpath.is_file():
                    try:
                        with open(fpath, "r", encoding="utf-8", errors="ignore") as f:
                            for line in f:
                                s = line.strip()
                                if not s:
                                    continue
                                try:
                                    ev = json.loads(s)
                                except Exception:
                                    continue
                                if float(ev.get("ts") or 0) >= cutoff_ts:
                                    if not kind or ev.get("kind") == kind:
                                        events.append(ev)
                    except Exception:
                        pass
                cur += timedelta(days=1)
        elif self.mode == "sqlite":
            db_path = self.base_dir / "ledger.sqlite"
            if db_path.is_file():
                try:
                    conn = sqlite3.connect(str(db_path), timeout=5.0)
                    try:
                        if kind:
                            rows = conn.execute(
                                "SELECT payload FROM events WHERE ts >= ? AND kind = ? ORDER BY ts ASC",
                                (cutoff_ts, kind),
                            ).fetchall()
                        else:
                            rows = conn.execute(
                                "SELECT payload FROM events WHERE ts >= ? ORDER BY ts ASC",
                                (cutoff_ts,),
                            ).fetchall()
                        for (raw,) in rows:
                            try:
                                events.append(json.loads(raw))
                            except Exception:
                                pass
                    finally:
                        conn.close()
                except Exception:
                    pass

        # Include any unflushed in-memory queue entries
        with self._lock:
            for ev in self._queue:
                if float(ev.get("ts") or 0) >= cutoff_ts:
                    if not kind or ev.get("kind") == kind:
                        events.append(dict(ev))
        return events

    def summary(self, days: int = 7) -> dict[str, Any]:
        days_clamped = max(1, min(90, int(days or 7)))
        if self.mode == "off":
            return {
                "ok": True,
                "mode": "off",
                "days": days_clamped,
                "note": "Memory-only mode active (ledger_mode=off); enable jsonl or sqlite in config for persistence.",
                "llm": {"requests": 0, "prompt_tokens": 0, "cached_tokens": 0, "completion_tokens": 0, "cache_hit_pct": 0.0, "truncated_count": 0},
                "cmd": {"total": 0, "blocks_403": 0, "top_blocked_heads": [], "top_offending_slots": []},
                "rules": {"dispatched": 0, "approx_tokens": 0},
                "by_tenant": {},
            }

        cutoff = time.time() - (days_clamped * 86400.0)
        events = self._load_events_since(cutoff)

        llm_reqs = pt = ct = ot = truncated_count = 0
        cmd_total = blocks_403 = 0
        blocked_heads: Counter[str] = Counter()
        offending_slots: Counter[str] = Counter()
        rules_count = rules_toks = 0
        by_tenant: dict[str, dict[str, int]] = {}

        for ev in events:
            t = str(ev.get("tenant") or "local")
            tb = by_tenant.setdefault(t, {"llm_requests": 0, "prompt_tokens": 0, "cached_tokens": 0, "completion_tokens": 0, "blocks_403": 0})
            k = ev.get("kind")
            if k == "llm":
                llm_reqs += 1
                p = int(ev.get("prompt_tokens") or 0)
                c = int(ev.get("cached_tokens") or 0)
                o = int(ev.get("completion_tokens") or 0)
                pt += p
                ct += c
                ot += o
                if ev.get("truncated"):
                    truncated_count += 1
                tb["llm_requests"] += 1
                tb["prompt_tokens"] += p
                tb["cached_tokens"] += c
                tb["completion_tokens"] += o
            elif k == "cmd":
                cmd_total += 1
                st = int(ev.get("status_code") or 200)
                if st == 403:
                    blocks_403 += 1
                    tb["blocks_403"] += 1
                    if ev.get("head"):
                        blocked_heads[str(ev["head"])] += 1
                if ev.get("offending_slot"):
                    offending_slots[str(ev["offending_slot"])] += 1
            elif k == "rule":
                rules_count += 1
                rules_toks += int(ev.get("approx_tokens") or 0)

        return {
            "ok": True,
            "mode": self.mode,
            "days": days_clamped,
            "llm": {
                "requests": llm_reqs,
                "prompt_tokens": pt,
                "cached_tokens": ct,
                "completion_tokens": ot,
                "cache_hit_pct": round(100.0 * ct / pt, 1) if pt > 0 else 0.0,
                "truncated_count": truncated_count,
            },
            "cmd": {
                "total": cmd_total,
                "blocks_403": blocks_403,
                "top_blocked_heads": [{"head": h, "count": n} for h, n in blocked_heads.most_common(3)],
                "top_offending_slots": [{"slot": s, "count": n} for s, n in offending_slots.most_common(3)],
            },
            "rules": {
                "dispatched": rules_count,
                "approx_tokens": rules_toks,
            },
            "by_tenant": by_tenant,
        }

    def recent_events(self, limit: int = 50, kind: str | None = None, days: int = 7) -> dict[str, Any]:
        lim = max(1, min(200, int(limit or 50)))
        if self.mode == "off":
            return {"ok": True, "mode": "off", "count": 0, "events": []}
        cutoff = time.time() - (max(1, int(days or 7)) * 86400.0)
        events = self._load_events_since(cutoff, kind=(kind.strip().lower() if kind else None))
        events.sort(key=lambda x: float(x.get("ts") or 0), reverse=True)
        sliced = events[:lim]
        return {"ok": True, "mode": self.mode, "count": len(sliced), "events": sliced}

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "mode": self.mode,
                "buffered": len(self._queue),
                "flushed_total": self._flushed_total,
                "last_flush_ts": self._last_flush_ts,
            }
