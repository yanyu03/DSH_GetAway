#!/usr/bin/env python3
"""
PostLifeSpan — Dedicated Ticket Lifecycle, Lease Reclamation & Dynamic Rate-Limit Middleware.

Ownership invariant:
  - The model may apply for tickets in batch/pipeline, NEVER owns execution authority.
  - The gateway exclusively schedules concurrency leases, enforces HTTP status boundaries,
    and reclaims leases on completion or TTL expiration.

HTTP Status Taxonomy:
  - 401: Missing or expired ticket (outside lifespan TTL)
  - 422: Consumed / invalid lifespan ticket (replay or non-active lifecycle state)
  - 429: Concurrency quota or rate-limit exceeded (slow-start 2 -> 4 -> 6 -> max 8)
  - 403: Auth / privilege / scope / raw-command violation (throttles concurrency down)
  - 400: Schema / header / slot syntax error
"""
from __future__ import annotations

import threading
import time
from collections import deque

DEFAULT_MAX_CONCURRENCY = 8
INITIAL_CONCURRENCY = 2
RATE_WINDOW_S = 10.0
MAX_REQS_PER_WINDOW = 24
PROMOTE_EVERY_N_OK = 2


class PostLifeSpan:
    def __init__(
        self,
        max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
        initial_concurrency: int = INITIAL_CONCURRENCY,
        rate_window_s: float = RATE_WINDOW_S,
        max_reqs_per_window: int = MAX_REQS_PER_WINDOW,
    ):
        self._lock = threading.Lock()
        self.max_concurrency = max(1, int(max_concurrency))
        self.initial_concurrency = max(1, min(self.max_concurrency, int(initial_concurrency)))
        self.rate_window_s = float(rate_window_s)
        self.max_reqs_per_window = int(max_reqs_per_window)

        # ticket_id -> {"session_id": str, "issued_at": float, "exp": float}
        self._leases: dict[str, dict] = {}
        # session_id -> {"granted": int, "clean_streak": int, "req_ts": deque[float]}
        self._sessions: dict[str, dict] = {}
        self._stats = {
            "leases_granted": 0,
            "reclaimed_completed": 0,
            "reclaimed_expired": 0,
            "blocks_429_concurrency": 0,
            "blocks_429_rate": 0,
            "blocks_401_expired": 0,
            "blocks_422_consumed": 0,
            "promotions": 0,
            "penalties": 0,
        }

    def _get_session_locked(self, session_id: str) -> dict:
        s = self._sessions.get(session_id)
        if s is None:
            s = {
                "granted": self.initial_concurrency,
                "clean_streak": 0,
                "req_ts": deque(),
            }
            self._sessions[session_id] = s
        return s

    def _sweep_expired_locked(self, now: float) -> list[str]:
        expired = [tid for tid, meta in self._leases.items() if now > meta["exp"]]
        for tid in expired:
            self._leases.pop(tid, None)
            self._stats["reclaimed_expired"] += 1
        return expired

    def sweep_expired(self) -> list[str]:
        with self._lock:
            return self._sweep_expired_locked(time.time())

    def acquire_lease(self, session_id: str, ticket_id: str, ttl_s: float) -> tuple[bool, int, dict]:
        """Model applies for a ticket lease; gateway enforces rateLimit + slow-start concurrency (2 -> 8)."""
        now = time.time()
        with self._lock:
            self._sweep_expired_locked(now)
            sess = self._get_session_locked(session_id)

            # 1. Sliding-window request rate limit
            cutoff = now - self.rate_window_s
            while sess["req_ts"] and sess["req_ts"][0] < cutoff:
                sess["req_ts"].popleft()
            if len(sess["req_ts"]) >= self.max_reqs_per_window:
                self._stats["blocks_429_rate"] += 1
                retry_after = max(0.5, round(self.rate_window_s - (now - sess["req_ts"][0]), 2))
                return False, 429, {
                    "ok": False,
                    "code": "RATE_LIMIT_EXCEEDED",
                    "sent": False,
                    "retry_after_s": retry_after,
                    "max_reqs_per_window": self.max_reqs_per_window,
                    "window_s": self.rate_window_s,
                    "error": f"PostLifeSpan 频率限流拦截（{self.max_reqs_per_window} 次/{int(self.rate_window_s)}s）。",
                }

            # 2. Session slow-start concurrency cap (starts at 2, scales up to 8) + global hard cap (8)
            sess_active = sum(1 for m in self._leases.values() if m["session_id"] == session_id)
            global_active = len(self._leases)
            granted_cap = sess["granted"]
            if sess_active >= granted_cap or global_active >= self.max_concurrency:
                self._stats["blocks_429_concurrency"] += 1
                soonest_exp = min(
                    (m["exp"] for m in self._leases.values() if m["session_id"] == session_id),
                    default=now + 1.0,
                )
                return False, 429, {
                    "ok": False,
                    "code": "CONCURRENCY_QUOTA_EXCEEDED",
                    "sent": False,
                    "active_leases": sess_active,
                    "granted_concurrency": granted_cap,
                    "max_concurrency": self.max_concurrency,
                    "global_active_leases": global_active,
                    "retry_after_s": max(0.5, round(soonest_exp - now, 2)),
                    "error": (
                        f"PostLifeSpan 并发配额已满（当前占用 {sess_active}/{granted_cap}，默认上限 {self.max_concurrency}）；"
                        "请先执行现有票据按生命周期回收，网关将按健康执行自动扩容调度。"
                    ),
                }

            # Grant lease
            exp = now + float(ttl_s)
            self._leases[ticket_id] = {
                "session_id": session_id,
                "issued_at": now,
                "exp": exp,
            }
            sess["req_ts"].append(now)
            self._stats["leases_granted"] += 1
            return True, 200, {
                "lease_ticket": ticket_id,
                "active_leases": sess_active + 1,
                "granted_concurrency": granted_cap,
                "max_concurrency": self.max_concurrency,
                "expires_at": round(exp, 3),
                "ttl_s": float(ttl_s),
            }

    def release_lease(self, ticket_id: str, session_id: str, ok: bool = True) -> dict:
        """Reclaim lease upon execution completion and apply gateway AIMD slow-start scheduling."""
        now = time.time()
        with self._lock:
            self._sweep_expired_locked(now)
            self._leases.pop(ticket_id, None)
            self._stats["reclaimed_completed"] += 1
            sess = self._get_session_locked(session_id)
            if ok:
                sess["clean_streak"] += 1
                if sess["clean_streak"] >= PROMOTE_EVERY_N_OK and sess["granted"] < self.max_concurrency:
                    sess["granted"] = min(self.max_concurrency, sess["granted"] + 2)
                    sess["clean_streak"] = 0
                    self._stats["promotions"] += 1
            else:
                sess["clean_streak"] = 0
            return {
                "reclaimed": True,
                "granted_concurrency": sess["granted"],
                "max_concurrency": self.max_concurrency,
            }

    def record_expired_block(self, ticket_id: str) -> None:
        with self._lock:
            if self._leases.pop(ticket_id, None) is not None:
                self._stats["reclaimed_expired"] += 1
            self._stats["blocks_401_expired"] += 1

    def record_consumed_block(self) -> None:
        with self._lock:
            self._stats["blocks_422_consumed"] += 1

    def penalize(self, session_id: str) -> int:
        """On 403 auth/privilege violation, throttle session concurrency back toward initial_concurrency (2)."""
        with self._lock:
            sess = self._get_session_locked(session_id)
            sess["clean_streak"] = 0
            new_cap = max(self.initial_concurrency, sess["granted"] // 2)
            if new_cap != sess["granted"]:
                sess["granted"] = new_cap
            self._stats["penalties"] += 1
            return sess["granted"]

    def snapshot(self) -> dict:
        now = time.time()
        with self._lock:
            self._sweep_expired_locked(now)
            return {
                "middleware": "PostLifeSpan",
                "initial_concurrency": self.initial_concurrency,
                "max_concurrency": self.max_concurrency,
                "rate_window_s": self.rate_window_s,
                "max_reqs_per_window": self.max_reqs_per_window,
                "active_leases": len(self._leases),
                "sessions": {
                    sid: {
                        "granted_concurrency": s["granted"],
                        "clean_streak": s["clean_streak"],
                        "active": sum(1 for m in self._leases.values() if m["session_id"] == sid),
                    }
                    for sid, s in self._sessions.items()
                },
                "stats": dict(self._stats),
            }


_DEFAULT_LIFESPAN = PostLifeSpan()


def get_post_lifespan() -> PostLifeSpan:
    return _DEFAULT_LIFESPAN
