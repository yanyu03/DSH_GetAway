"""Standardized Pure-ASGI middlewares: RequestContextMiddleware, ApiTokenAuthMiddleware & PostLifeSpanMiddleware."""
from __future__ import annotations

import hmac
import json
import os
import threading
import time
import uuid
from collections import deque
from typing import Any

from starlette.datastructures import MutableHeaders


def _get_header(scope: dict[str, Any], name_lower: bytes) -> str:
    for k, v in scope.get("headers") or ():
        if k.lower() == name_lower:
            return v.decode("latin-1").strip()
    return ""


class RequestContextMiddleware:
    """Pure ASGI middleware attaching X-Request-ID, X-Response-Time-Ms & baseline security headers (zero SSE buffering)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        request_id = _get_header(scope, b"x-request-id") or f"req_{uuid.uuid4().hex[:12]}"
        scope.setdefault("state", {})["request_id"] = request_id
        started = time.perf_counter()

        async def send_wrapper(message):
            if message.get("type") == "http.response.start":
                elapsed_ms = round((time.perf_counter() - started) * 1000, 1)
                headers = MutableHeaders(scope=message)
                headers["X-Request-ID"] = request_id
                headers["X-Response-Time-Ms"] = str(elapsed_ms)
                headers["X-Content-Type-Options"] = "nosniff"
                headers["X-Frame-Options"] = "DENY"
            await send(message)

        await self.app(scope, receive, send_wrapper)


class PostLifeSpanManager:
    """Ticket lease lifecycle & slow-start rate-limit scheduler (initial 2 -> max 8)."""

    def __init__(
        self,
        initial_concurrency: int = 2,
        max_concurrency: int = 8,
        rate_window_seconds: float = 10.0,
        max_requests_per_window: int = 24,
        promote_every_n_ok: int = 2,
    ):
        self._lock = threading.Lock()
        self.max_concurrency = max(1, int(max_concurrency))
        self.initial_concurrency = max(1, min(self.max_concurrency, int(initial_concurrency)))
        self.rate_window_seconds = float(rate_window_seconds)
        self.max_requests_per_window = int(max_requests_per_window)
        self.promote_every_n_ok = max(1, int(promote_every_n_ok))

        self._active_leases: dict[str, dict[str, Any]] = {}
        self._sessions: dict[str, dict[str, Any]] = {}
        self._global_req_ts: deque[float] = deque()
        self._stats: dict[str, int] = {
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

    def _session_locked(self, session_id: str) -> dict[str, Any]:
        sess = self._sessions.get(session_id)
        if sess is None:
            sess = {"granted": self.initial_concurrency, "clean_streak": 0, "req_ts": deque()}
            self._sessions[session_id] = sess
        return sess

    def _sweep_expired_locked(self, now: float) -> list[str]:
        expired = [tid for tid, meta in self._active_leases.items() if now > meta["exp"]]
        for tid in expired:
            self._active_leases.pop(tid, None)
            self._stats["reclaimed_expired"] += 1
        return expired

    def acquire_lease(self, session_id: str, ticket_id: str, ttl_seconds: float) -> tuple[bool, int, dict[str, Any]]:
        now = time.time()
        with self._lock:
            self._sweep_expired_locked(now)
            sess = self._session_locked(session_id)

            # 1. Global + per-session sliding-window request rate limit (protects small VPS)
            cutoff = now - self.rate_window_seconds
            while self._global_req_ts and self._global_req_ts[0] < cutoff:
                self._global_req_ts.popleft()
            while sess["req_ts"] and sess["req_ts"][0] < cutoff:
                sess["req_ts"].popleft()
            if len(self._global_req_ts) >= self.max_requests_per_window or len(sess["req_ts"]) >= self.max_requests_per_window:
                self._stats["blocks_429_rate"] += 1
                oldest = self._global_req_ts[0] if self._global_req_ts else sess["req_ts"][0]
                retry_after = max(0.5, round(self.rate_window_seconds - (now - oldest), 2))
                return False, 429, {
                    "ok": False,
                    "code": "RATE_LIMIT_EXCEEDED",
                    "sent": False,
                    "retry_after_s": retry_after,
                    "window_s": self.rate_window_seconds,
                    "max_reqs_per_window": self.max_requests_per_window,
                    "error": f"Rate limit exceeded ({self.max_requests_per_window} req/{int(self.rate_window_seconds)}s).",
                }

            sess_active = sum(1 for m in self._active_leases.values() if m["session_id"] == session_id)
            granted_cap = sess["granted"]
            if sess_active >= granted_cap or len(self._active_leases) >= self.max_concurrency:
                self._stats["blocks_429_concurrency"] += 1
                return False, 429, {
                    "ok": False,
                    "code": "CONCURRENCY_QUOTA_EXCEEDED",
                    "sent": False,
                    "active_leases": sess_active,
                    "global_active_leases": len(self._active_leases),
                    "granted_concurrency": granted_cap,
                    "max_concurrency": self.max_concurrency,
                    "error": f"Concurrency quota full (session={sess_active}/{granted_cap}, global={len(self._active_leases)}/{self.max_concurrency}).",
                }

            exp = now + float(ttl_seconds)
            self._active_leases[ticket_id] = {"session_id": session_id, "issued_at": now, "exp": exp}
            sess["req_ts"].append(now)
            self._global_req_ts.append(now)
            self._stats["leases_granted"] += 1
            return True, 200, {
                "lease_ticket": ticket_id,
                "active_leases": sess_active + 1,
                "granted_concurrency": granted_cap,
                "max_concurrency": self.max_concurrency,
                "expires_at": round(exp, 3),
                "ttl_s": float(ttl_seconds),
            }

    def release_lease(self, ticket_id: str, session_id: str, succeeded: bool = True) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            self._sweep_expired_locked(now)
            self._active_leases.pop(ticket_id, None)
            self._stats["reclaimed_completed"] += 1
            sess = self._session_locked(session_id)
            if succeeded:
                sess["clean_streak"] += 1
                if sess["clean_streak"] >= self.promote_every_n_ok and sess["granted"] < self.max_concurrency:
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
            if self._active_leases.pop(ticket_id, None) is not None:
                self._stats["reclaimed_expired"] += 1
            self._stats["blocks_401_expired"] += 1

    def record_consumed_block(self) -> None:
        with self._lock:
            self._stats["blocks_422_consumed"] += 1

    def penalize(self, session_id: str) -> int:
        with self._lock:
            sess = self._session_locked(session_id)
            sess["clean_streak"] = 0
            sess["granted"] = max(self.initial_concurrency, sess["granted"] // 2)
            self._stats["penalties"] += 1
            return sess["granted"]

    def session_quota(self, session_id: str) -> tuple[int, int]:
        with self._lock:
            sess = self._sessions.get(session_id)
            granted = sess["granted"] if sess else self.initial_concurrency
            return granted, self.max_concurrency

    def snapshot(self) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            self._sweep_expired_locked(now)
            return {
                "middleware": "PostLifeSpan",
                "initial_concurrency": self.initial_concurrency,
                "max_concurrency": self.max_concurrency,
                "active_leases": len(self._active_leases),
                "tracked_sessions": len(self._sessions),
                "stats": dict(self._stats),
            }

    def sweep_idle_sessions(self, max_idle_seconds: float = 3600.0) -> int:
        """Evict idle session state older than max_idle_seconds with zero active leases."""
        now = time.time()
        removed = 0
        with self._lock:
            self._sweep_expired_locked(now)
            active_sids = {v["session_id"] for v in self._active_leases.values()}
            stale = []
            for sid, sess in self._sessions.items():
                if sid in active_sids:
                    continue
                last_ts = sess["req_ts"][-1] if sess["req_ts"] else 0.0
                if now - last_ts > max_idle_seconds:
                    stale.append(sid)
            for sid in stale:
                self._sessions.pop(sid, None)
                removed += 1
        return removed


class PostLifeSpanMiddleware:
    """Pure ASGI middleware exposing X-GW-Concurrency-Quota headers with zero SSE body wrapping."""

    def __init__(self, app, manager: PostLifeSpanManager):
        self.app = app
        self.manager = manager

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or not str(scope.get("path") or "").startswith("/gw/cmd"):
            await self.app(scope, receive, send)
            return
        session_id = _get_header(scope, b"x-gw-session") or "default"

        async def send_wrapper(message):
            if message.get("type") == "http.response.start":
                granted, max_cap = self.manager.session_quota(session_id)
                headers = MutableHeaders(scope=message)
                headers["X-GW-Concurrency-Quota"] = f"{granted}/{max_cap}"
            await send(message)

        await self.app(scope, receive, send_wrapper)


class ApiTokenAuthMiddleware:
    """Pure ASGI optional Bearer / X-Aegis-Token guard (active only when AEGIS_API_TOKEN is set; zero SSE wrapping)."""

    def __init__(self, app, token: str | None = None):
        self.app = app
        self._token = (token if token is not None else os.environ.get("AEGIS_API_TOKEN", "")).strip()

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or not self._token or scope.get("path") in ("/health", "/ui", "/"):
            await self.app(scope, receive, send)
            return
        auth = _get_header(scope, b"authorization")
        bearer = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        hdr_tok = _get_header(scope, b"x-aegis-token")
        candidate = bearer or hdr_tok
        if not candidate or not hmac.compare_digest(candidate, self._token):
            body = json.dumps(
                {"ok": False, "code": "API_TOKEN_REQUIRED", "error": "Valid Authorization Bearer or X-Aegis-Token required."}
            ).encode("utf-8")
            await send({
                "type": "http.response.start",
                "status": 401,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode("ascii")),
                ],
            })
            await send({"type": "http.response.body", "body": body, "more_body": False})
            return
        await self.app(scope, receive, send)
