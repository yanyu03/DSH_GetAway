"""Lightweight portable Watchdog for Aegis FastAPI v1.1 (truncation guard + loop breaker)."""
from __future__ import annotations

import threading
import time
from typing import Any


class EasyWatchdog:
    """Signal-driven watchdog preventing 4096-truncation loops and consecutive blind-edit spirals."""

    def __init__(self, consecutive_fail_limit: int = 3):
        self._lock = threading.Lock()
        self.consecutive_fail_limit = max(2, int(consecutive_fail_limit))
        # session_id -> {"fail_streak": int, "last_tool": str, "truncations": int, "loop_breaks": int}
        self._sessions: dict[str, dict[str, Any]] = {}
        self._stats = {"truncation_nudges": 0, "loop_breaks": 0, "tool_events": 0}

    def _sess_locked(self, sid: str) -> dict[str, Any]:
        s = self._sessions.get(sid)
        if s is None:
            s = {"fail_streak": 0, "last_tool": "", "truncations": 0, "loop_breaks": 0}
            self._sessions[sid] = s
        return s

    def inspect_llm_finish(self, session_id: str, finish_reason: str) -> dict[str, Any] | None:
        if finish_reason in ("length", "max_tokens"):
            with self._lock:
                s = self._sess_locked(session_id)
                s["truncations"] += 1
                self._stats["truncation_nudges"] += 1
            return {
                "code": "WD-E201",
                "nudge": (
                    "[WD-E201] 看门狗截断预警：上轮输出撞穿 max_tokens 被硬截断！"
                    "请立刻把大文件拆成 ≤120 行骨架 + 小步 fs_edit 补全，禁止单步整文件硬塞。"
                ),
            }
        return None

    def record_tool_outcome(self, session_id: str, tool_name: str, ok: bool, detail: str = "") -> dict[str, Any] | None:
        with self._lock:
            self._stats["tool_events"] += 1
            s = self._sess_locked(session_id)
            if ok:
                s["fail_streak"] = 0
                s["last_tool"] = tool_name
                return None

            s["fail_streak"] = (s["fail_streak"] + 1) if s["last_tool"] == tool_name else 1
            s["last_tool"] = tool_name
            if s["fail_streak"] >= self.consecutive_fail_limit:
                s["loop_breaks"] += 1
                self._stats["loop_breaks"] += 1
                streak = s["fail_streak"]
                s["fail_streak"] = 0  # Reset after firing break signal
                return {
                    "code": "WD-E203",
                    "streak": streak,
                    "nudge": (
                        f"[WD-E203] 看门狗循环空转熔断：{tool_name} 已连续失败 {streak} 次！"
                        "禁止继续盲改猜数！请立刻用 fs_read 完整通读出错函数，确认不变量/指针根因后再一次性精准修改，"
                        "如算法过于复杂优先采用简洁正确的数据结构实现。"
                    ),
                }
        return None

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "module": "EasyWatchdog",
                "consecutive_fail_limit": self.consecutive_fail_limit,
                "stats": dict(self._stats),
                "ts": round(time.time(), 1),
            }
