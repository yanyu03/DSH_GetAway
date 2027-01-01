"""Official-first OpenAI-compatible upstream proxy & DSH Agent Auto-Claim bootstrap."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import threading
import time
import urllib.error
import urllib.request
from collections import OrderedDict
from typing import Any

try:
    import httpx as _httpx
except Exception:
    _httpx = None

try:
    import h2 as _h2  # noqa: F401
    _HTTP2_AVAILABLE = True
except Exception:
    _HTTP2_AVAILABLE = False

from aegis_fastapi.config import GatewaySettings, inherit_deepseek_api_key
from aegis_fastapi.decorators import GatewayPolicyError


class BoundedTTLCache:
    """Zero-disk-wear in-memory LRU cache with 1h TTL + 30m reactivation grace window (safe for 2 GB VPS)."""

    def __init__(
        self,
        ttl_seconds: float = 3600.0,
        grace_seconds: float = 1800.0,
        max_entries: int = 256,
        max_bytes: int = 12 * 1024 * 1024,
    ):
        self.ttl_seconds = float(ttl_seconds)
        self.grace_seconds = float(grace_seconds)
        self.max_entries = int(max_entries)
        self.max_bytes = int(max_bytes)
        self._lock = threading.Lock()
        # key -> (soft_exp, hard_exp, size_bytes, value)
        self._store: OrderedDict[str, tuple[float, float, int, Any]] = OrderedDict()
        self._bytes = 0
        self.hits = 0
        self.misses = 0
        self.reactivations = 0
        self.evictions_expired = 0

    def _evict_expired_locked(self, now: float) -> int:
        expired = [k for k, (_, hard_exp, _, _) in self._store.items() if hard_exp <= now]
        for k in expired:
            _, _, sz, _ = self._store.pop(k)
            self._bytes -= sz
        self.evictions_expired += len(expired)
        return len(expired)

    def get(self, key: str) -> Any | None:
        now = time.time()
        with self._lock:
            self._evict_expired_locked(now)
            item = self._store.get(key)
            if item is None:
                self.misses += 1
                return None
            soft_exp, hard_exp, sz, val = item
            # Second activation during the 30-min grace window refreshes TTL instead of evicting
            if now >= soft_exp:
                self.reactivations += 1
            new_soft = now + self.ttl_seconds
            new_hard = new_soft + self.grace_seconds
            self._store[key] = (new_soft, new_hard, sz, val)
            self._store.move_to_end(key)
            self.hits += 1
            return val

    def set(self, key: str, value: Any, size_bytes: int) -> None:
        if size_bytes <= 0 or size_bytes > self.max_bytes:
            return
        now = time.time()
        soft_exp = now + self.ttl_seconds
        hard_exp = soft_exp + self.grace_seconds
        with self._lock:
            self._evict_expired_locked(now)
            if key in self._store:
                _, _, old_sz, _ = self._store.pop(key)
                self._bytes -= old_sz
            while self._store and (len(self._store) >= self.max_entries or self._bytes + size_bytes > self.max_bytes):
                _, (_, _, old_sz, _) = self._store.popitem(last=False)
                self._bytes -= old_sz
            self._store[key] = (soft_exp, hard_exp, size_bytes, value)
            self._bytes += size_bytes

    def sweep(self) -> int:
        with self._lock:
            return self._evict_expired_locked(time.time())

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            self._evict_expired_locked(time.time())
            return {
                "storage": "ram_only_zero_disk_wear",
                "ttl_seconds": self.ttl_seconds,
                "grace_seconds": self.grace_seconds,
                "hard_evict_seconds": self.ttl_seconds + self.grace_seconds,
                "entries": len(self._store),
                "max_entries": self.max_entries,
                "used_kb": round(self._bytes / 1024.0, 1),
                "max_mb": round(self.max_bytes / (1024 * 1024), 1),
                "hits": self.hits,
                "misses": self.misses,
                "reactivations": self.reactivations,
                "evictions_expired": self.evictions_expired,
            }


class UpstreamProxyService:
    """Routes /v1/chat/completions to official DeepSeek by default (CF relay OFF unless explicitly configured)."""

    def __init__(self, settings: GatewaySettings, ledger: Any = None):
        self.settings = settings
        self.ledger = ledger
        self._lock = threading.Lock()
        self._records: list[dict[str, Any]] = []
        self._inflight: dict[str, dict[str, Any]] = {}
        self._cache = BoundedTTLCache(
            ttl_seconds=float(settings.cache_ttl_seconds),
            grace_seconds=float(settings.cache_grace_seconds),
            max_entries=int(os.environ.get("AEGIS_CACHE_MAX_ENTRIES", "256")),
            max_bytes=int(float(os.environ.get("AEGIS_CACHE_MAX_MB", "12")) * 1024 * 1024),
        )
        self._sse_pace_ms = float(settings.sse_pace_ms)
        self._http_client = (
            _httpx.Client(
                http2=_HTTP2_AVAILABLE,
                timeout=120.0,
                limits=_httpx.Limits(max_connections=32, max_keepalive_connections=16, keepalive_expiry=300.0),
            )
            if _httpx is not None
            else None
        )
        self._async_client: Any = None

    def _get_async_client(self):
        if _httpx is None:
            return None
        if self._async_client is None or getattr(self._async_client, "is_closed", False):
            self._async_client = _httpx.AsyncClient(
                http2=_HTTP2_AVAILABLE,
                timeout=_httpx.Timeout(connect=10.0, read=120.0, write=30.0, pool=10.0),
                limits=_httpx.Limits(max_connections=32, max_keepalive_connections=16, keepalive_expiry=300.0),
            )
        return self._async_client

    def resolve_provider(self, provider_hint: str | None = None, model_name: str = "") -> tuple[str, dict[str, Any], str]:
        name = (provider_hint or "").strip()
        clean_model = model_name.strip()

        if not name and "/" in clean_model:
            prefix, rest = clean_model.split("/", 1)
            if prefix in self.settings.providers:
                name = prefix
                clean_model = rest

        if not name:
            name = self.settings.default_provider
        if name not in self.settings.providers:
            raise GatewayPolicyError(400, "UNKNOWN_PROVIDER", f"Unknown provider '{name}'.")

        pcfg = self.settings.providers[name]
        if not clean_model:
            clean_model = str(pcfg.get("default_model") or "deepseek-flash")
        return name, pcfg, clean_model

    def _resolve_api_key(
        self,
        pcfg: dict[str, Any],
        incoming_auth: str = "",
        *,
        byok_only: bool = False,
    ) -> tuple[str, str]:
        if incoming_auth.lower().startswith("bearer "):
            tok = incoming_auth[7:].strip()
            if tok and tok not in ("local", "aegis", "none", "test"):
                return tok, "tenant:byok"
        if byok_only:
            return "", "byok_required"
        env_key_name = str(pcfg.get("api_key_env") or "DEEPSEEK_API_KEY")
        if env_key_name == "DEEPSEEK_API_KEY":
            inherited, src = inherit_deepseek_api_key()
            if inherited:
                return inherited, src
        env_val = os.environ.get(env_key_name, "").strip()
        if env_val:
            return env_val, f"env:{env_key_name}"
        return "", "missing"

    def _resolve_endpoint(self, pcfg: dict[str, Any]) -> tuple[str, bool]:
        wants_cf = bool(pcfg.get("via_cf", False))
        if wants_cf and self.settings.cf_relay_enabled and self.settings.cf_relay_base_url:
            return self.settings.cf_relay_base_url.rstrip("/") + "/chat/completions", True
        base_url = str(pcfg.get("base_url") or "https://api.deepseek.com/v1").rstrip("/")
        return base_url + "/chat/completions", False

    def _apply_thinking_max_tokens_guard(
        self, fwd_body: dict[str, Any], out_headers: dict[str, str] | None
    ) -> str:
        """Transparently lift low max_tokens in thinking mode to prevent reasoning truncation."""
        floor = int(getattr(self.settings, "min_thinking_max_tokens", 0) or 0)
        if floor <= 0:
            return ""
        thinking = fwd_body.get("thinking")
        is_thinking = isinstance(thinking, dict) and str(thinking.get("type") or "").lower() == "enabled"
        if not is_thinking:
            return ""
        raw_mt = fwd_body.get("max_tokens")
        if isinstance(raw_mt, int) and not isinstance(raw_mt, bool) and 0 < raw_mt < floor:
            fwd_body["max_tokens"] = floor
            adj = f"{raw_mt}->{floor}"
            if out_headers is not None:
                out_headers["X-Aegis-Max-Tokens-Adjusted"] = adj
            return adj
        return ""

    def forward_chat_completion(
        self,
        body: dict[str, Any],
        provider_hint: str | None = None,
        incoming_auth: str = "",
        *,
        tenant_id: str = "local",
        byok_only: bool = False,
        out_headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        prov_name, pcfg, target_model = self.resolve_provider(provider_hint, str(body.get("model") or ""))
        api_key, key_src = self._resolve_api_key(pcfg, incoming_auth, byok_only=byok_only)
        if not api_key:
            code = "TENANT_UPSTREAM_KEY_REQUIRED" if byok_only else "UPSTREAM_API_KEY_MISSING"
            msg = (
                "Tenant BYOK mode active: pass your own upstream API key in Authorization: Bearer <key>."
                if byok_only
                else f"No API key inherited for provider '{prov_name}'. Set {pcfg.get('api_key_env', 'DEEPSEEK_API_KEY')}."
            )
            raise GatewayPolicyError(401, code, msg)

        endpoint, used_cf = self._resolve_endpoint(pcfg)
        fwd_body = dict(body)
        fwd_body["model"] = target_model
        fwd_body["stream"] = False  # Easy v1.1 telemetry proxy uses JSON mode for clean accounting
        if "thinking" not in fwd_body and isinstance(pcfg.get("default_thinking"), dict):
            fwd_body["thinking"] = dict(pcfg["default_thinking"])
        if "reasoning_effort" not in fwd_body and pcfg.get("default_reasoning_effort"):
            fwd_body["reasoning_effort"] = str(pcfg["default_reasoning_effort"])
        self._apply_thinking_max_tokens_guard(fwd_body, out_headers)

        cache_eligible = (
            fwd_body.get("temperature") == 0
            or fwd_body.get("temperature") == 0.0
            or bool(fwd_body.pop("_aegis_cache_ok", False))
        )
        cache_key = ""
        if cache_eligible:
            cache_key = hashlib.sha256(
                json.dumps(
                    {"t": tenant_id, "p": prov_name, "m": target_model, "msgs": fwd_body.get("messages")},
                    sort_keys=True,
                    ensure_ascii=False,
                ).encode("utf-8")
            ).hexdigest()
            cached = self._cache.get(cache_key)
            if cached is not None:
                return 200, cached

        t0 = time.perf_counter()
        endpoints = [(endpoint, used_cf)]
        fallback_url = str(pcfg.get("fallback_base_url") or "").strip().rstrip("/")
        if fallback_url:
            endpoints.append((fallback_url + "/chat/completions", False))

        raw = ""
        status_code = 502
        failover_used = False
        last_exc: Exception | None = None
        for idx, (ep, ep_cf) in enumerate(endpoints):
            hdrs = {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            }
            payload_bytes = json.dumps(fwd_body, ensure_ascii=False).encode("utf-8")
            if self._http_client is not None:
                try:
                    resp = self._http_client.post(ep, content=payload_bytes, headers=hdrs)
                    raw = resp.text
                    status_code = resp.status_code
                    if status_code in (502, 503, 504) and idx + 1 < len(endpoints):
                        continue
                    if status_code >= 400:
                        try:
                            return status_code, json.loads(raw)
                        except Exception:
                            return status_code, {"ok": False, "code": "UPSTREAM_HTTP_ERROR", "error": raw[:400]}
                    used_cf = ep_cf
                    failover_used = idx > 0
                    break
                except Exception as exc:
                    last_exc = exc
                    if idx + 1 < len(endpoints):
                        continue
                    raise GatewayPolicyError(502, "UPSTREAM_UNREACHABLE", f"Failed reaching {ep}: {exc}")
            else:
                req = urllib.request.Request(ep, data=payload_bytes, headers=hdrs, method="POST")
                try:
                    with urllib.request.urlopen(req, timeout=120) as resp:
                        raw = resp.read().decode("utf-8", errors="replace")
                        status_code = resp.status
                        used_cf = ep_cf
                        failover_used = idx > 0
                        break
                except urllib.error.HTTPError as err:
                    raw = err.read().decode("utf-8", errors="replace")
                    status_code = err.code
                    if err.code in (502, 503, 504) and idx + 1 < len(endpoints):
                        continue
                    try:
                        return err.code, json.loads(raw)
                    except Exception:
                        return err.code, {"ok": False, "code": "UPSTREAM_HTTP_ERROR", "error": raw[:400]}
                except Exception as exc:
                    last_exc = exc
                    if idx + 1 < len(endpoints):
                        continue
                    raise GatewayPolicyError(502, "UPSTREAM_UNREACHABLE", f"Failed reaching {ep}: {exc}")
        if not raw and last_exc is not None:
            raise GatewayPolicyError(502, "UPSTREAM_UNREACHABLE", str(last_exc))

        wall_ms = round((time.perf_counter() - t0) * 1000, 1)
        data = json.loads(raw)
        if cache_eligible and cache_key and status_code == 200:
            self._cache.set(cache_key, data, len(raw.encode("utf-8")))
        usage = data.get("usage") or {}
        pt = int(usage.get("prompt_tokens") or 0)
        ct = int(usage.get("prompt_cache_hit_tokens") or (usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
        ot = int(usage.get("completion_tokens") or 0)
        hit_pct = round(100.0 * ct / pt, 1) if pt > 0 else 0.0
        choice0 = (data.get("choices") or [{}])[0]
        msg = choice0.get("message") or {}
        think_chars = len(msg.get("reasoning_content") or "")
        is_truncated = str(choice0.get("finish_reason") or "").lower() == "length"

        elapsed_s = round(wall_ms / 1000.0, 2)
        tps = round(ot / elapsed_s, 1) if elapsed_s > 0 and ot > 0 else 0.0
        rec = {
            "ts": round(time.time(), 2),
            "tenant": tenant_id,
            "provider": prov_name,
            "model": target_model,
            "via_cf": used_cf,
            "key_source": key_src,
            "stream": False,
            "status": "done",
            "wall_ms": wall_ms,
            "elapsed_s": elapsed_s,
            "tps": tps,
            "prompt_tokens": pt,
            "cached_tokens": ct,
            "cache_hit_pct": hit_pct,
            "completion_tokens": ot,
            "think_chars": think_chars,
            "rollover_advised": pt >= self.settings.window_rollover_tokens,
        }
        with self._lock:
            self._records.append(rec)
            if len(self._records) > 200:
                self._records = self._records[-200:]
        if self.ledger is not None:
            self.ledger.record_llm(
                tenant=tenant_id,
                provider=prov_name,
                model=target_model,
                prompt_tokens=pt,
                completion_tokens=ot,
                cached_tokens=ct,
                ttft_ms=wall_ms,
                total_ms=wall_ms,
                status_code=status_code,
                truncated=is_truncated,
            )
        return status_code, data

    def stream_chat_completion(
        self,
        body: dict[str, Any],
        provider_hint: str | None = None,
        incoming_auth: str = "",
        *,
        tenant_id: str = "local",
        byok_only: bool = False,
        on_done=None,
        out_headers: dict[str, str] | None = None,
    ):
        """Yield SSE frames on the async event loop (zero-buffering, tenant-isolated BYOK)."""
        prov_name, pcfg, target_model = self.resolve_provider(provider_hint, str(body.get("model") or ""))
        api_key, key_src = self._resolve_api_key(pcfg, incoming_auth, byok_only=byok_only)
        if not api_key:
            code = "TENANT_UPSTREAM_KEY_REQUIRED" if byok_only else "UPSTREAM_API_KEY_MISSING"
            msg = (
                "Tenant BYOK mode active: pass your own upstream API key in Authorization: Bearer <key>."
                if byok_only
                else f"No API key inherited for provider '{prov_name}'. Set {pcfg.get('api_key_env', 'DEEPSEEK_API_KEY')}."
            )
            raise GatewayPolicyError(401, code, msg)
        endpoint, used_cf = self._resolve_endpoint(pcfg)
        fwd_body = dict(body)
        fwd_body["model"] = target_model
        fwd_body["stream"] = True
        if "stream_options" not in fwd_body:
            fwd_body["stream_options"] = {"include_usage": True}
        if "thinking" not in fwd_body and isinstance(pcfg.get("default_thinking"), dict):
            fwd_body["thinking"] = dict(pcfg["default_thinking"])
        if "reasoning_effort" not in fwd_body and pcfg.get("default_reasoning_effort"):
            fwd_body["reasoning_effort"] = str(pcfg["default_reasoning_effort"])
        self._apply_thinking_max_tokens_guard(fwd_body, out_headers)

        hdrs = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
            "Accept": "text/event-stream",
            "Accept-Encoding": "identity",
        }
        payload_bytes = json.dumps(fwd_body, ensure_ascii=False).encode("utf-8")

        def _extract_meta_from_line(raw_line: bytes) -> tuple[int, int, int, bool]:
            s = raw_line.strip()
            if not s.startswith(b"data:") or (b'"usage"' not in s and b'"finish_reason"' not in s):
                return 0, 0, 0, False
            body_bytes = s[5:].strip()
            if not body_bytes or body_bytes == b"[DONE]":
                return 0, 0, 0, False
            try:
                obj = json.loads(body_bytes.decode("utf-8", errors="ignore"))
                trunc = False
                choices = obj.get("choices") or []
                if choices and str(choices[0].get("finish_reason") or "").lower() == "length":
                    trunc = True
                u = obj.get("usage") or {}
                p = int(u.get("prompt_tokens") or 0) if u else 0
                c = int(u.get("prompt_cache_hit_tokens") or (u.get("prompt_tokens_details") or {}).get("cached_tokens") or 0) if u else 0
                o = int(u.get("completion_tokens") or 0) if u else 0
                return p, c, o, trunc
            except Exception:
                return 0, 0, 0, False

        async def _agen():
            t0 = time.perf_counter()
            ttft_ms = 0.0
            req_id = f"req_{int(time.time() * 1000)}_{id(fwd_body) & 0xffff:x}"
            pt = ct = ot = 0
            is_truncated = False
            pace_s = max(0.0, self._sse_pace_ms / 1000.0)
            last_emit = 0.0
            succeeded = False
            with self._lock:
                self._inflight[req_id] = {
                    "ts": round(time.time(), 2),
                    "tenant": tenant_id,
                    "provider": prov_name,
                    "model": target_model,
                    "stream": True,
                    "status": "in_flight",
                    "prompt_tokens": 0,
                    "cached_tokens": 0,
                    "cache_hit_pct": 0.0,
                    "completion_tokens": 0,
                    "elapsed_s": 0.0,
                    "tps": 0.0,
                }
            try:
                aclient = self._get_async_client()
                if aclient is not None:
                    async with aclient.stream("POST", endpoint, content=payload_bytes, headers=hdrs) as resp:
                        if pace_s <= 0.0:
                            # Zero-copy raw byte passthrough for minimum decode latency
                            tail_buf = b""
                            async for chunk in resp.aiter_bytes():
                                if chunk:
                                    if ttft_ms == 0.0:
                                        ttft_ms = round((time.perf_counter() - t0) * 1000, 1)
                                    yield chunk
                                    if b'"usage"' in chunk or b'"finish_reason"' in chunk or tail_buf:
                                        tail_buf = (tail_buf + chunk)[-4096:]
                            if tail_buf:
                                for raw_ln in tail_buf.splitlines():
                                    p, c, o, tr = _extract_meta_from_line(raw_ln)
                                    if p or c or o:
                                        pt, ct, ot = p or pt, c or ct, o or ot
                                    if tr:
                                        is_truncated = True
                        else:
                            async for line in resp.aiter_lines():
                                if line.startswith("data:") and "[DONE]" not in line:
                                    now_p = time.perf_counter()
                                    if last_emit > 0.0:
                                        gap = now_p - last_emit
                                        if gap < pace_s:
                                            await asyncio.sleep(pace_s - gap)
                                    last_emit = time.perf_counter()
                                raw_b = (line + "\n").encode("utf-8")
                                yield raw_b
                                p, c, o, tr = _extract_meta_from_line(raw_b)
                                if p or c or o:
                                    pt, ct, ot = p or pt, c or ct, o or ot
                                if tr:
                                    is_truncated = True
                else:
                    req = urllib.request.Request(endpoint, data=payload_bytes, headers=hdrs, method="POST")
                    with urllib.request.urlopen(req, timeout=120) as resp:
                        while True:
                            raw_line = resp.readline()
                            if not raw_line:
                                break
                            yield raw_line
                            p, c, o, tr = _extract_meta_from_line(raw_line)
                            if p or c or o:
                                pt, ct, ot = p or pt, c or ct, o or ot
                            if tr:
                                is_truncated = True
                succeeded = True
            finally:
                if on_done is not None:
                    try:
                        on_done(succeeded)
                    except Exception:
                        pass
                wall_ms = round((time.perf_counter() - t0) * 1000, 1)
                elapsed_s = round(wall_ms / 1000.0, 2)
                tps = round(ot / elapsed_s, 1) if elapsed_s > 0 and ot > 0 else 0.0
                hit_pct = round(100.0 * ct / pt, 1) if pt > 0 else 0.0
                with self._lock:
                    self._inflight.pop(req_id, None)
                    self._records.append({
                        "ts": round(time.time(), 2),
                        "tenant": tenant_id,
                        "provider": prov_name,
                        "model": target_model,
                        "via_cf": used_cf,
                        "key_source": key_src,
                        "wall_ms": wall_ms,
                        "elapsed_s": elapsed_s,
                        "tps": tps,
                        "stream": True,
                        "status": "done" if succeeded else "error",
                        "prompt_tokens": pt,
                        "cached_tokens": ct,
                        "cache_hit_pct": hit_pct,
                        "completion_tokens": ot,
                        "think_chars": 0,
                        "rollover_advised": pt >= self.settings.window_rollover_tokens,
                    })
                    if len(self._records) > 200:
                        self._records = self._records[-200:]
                if self.ledger is not None:
                    self.ledger.record_llm(
                        tenant=tenant_id,
                        provider=prov_name,
                        model=target_model,
                        prompt_tokens=pt,
                        completion_tokens=ot,
                        cached_tokens=ct,
                        ttft_ms=ttft_ms,
                        total_ms=wall_ms,
                        status_code=200 if succeeded else 502,
                        truncated=is_truncated,
                    )

        return _agen()

    def sweep_cache(self) -> int:
        return self._cache.sweep()

    async def aclose(self) -> None:
        if self._async_client is not None and not getattr(self._async_client, "is_closed", True):
            try:
                await self._async_client.aclose()
            except Exception:
                pass
        if self._http_client is not None:
            try:
                self._http_client.close()
            except Exception:
                pass

    def telemetry_summary(self) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            recs = list(self._records)
            live = []
            for item in self._inflight.values():
                row = dict(item)
                row["elapsed_s"] = round(max(0.0, now - float(row.get("ts") or now)), 1)
                live.append(row)
        tot_pt = sum(r["prompt_tokens"] for r in recs)
        tot_ct = sum(r["cached_tokens"] for r in recs)
        tot_ot = sum(r["completion_tokens"] for r in recs)
        # In-flight first, then newest completed first
        combined_recent = live + list(reversed(recs[-15:]))
        return {
            "ok": True,
            "requests": len(recs),
            "in_flight": len(live),
            "prompt_tokens": tot_pt,
            "cached_tokens": tot_ct,
            "cache_hit_pct": round(100.0 * tot_ct / tot_pt, 1) if tot_pt else 0.0,
            "completion_tokens": tot_ot,
            "sse_pace_ms": self._sse_pace_ms,
            "http2_upstream": _HTTP2_AVAILABLE,
            "temp_cache": self._cache.snapshot(),
            "recent": combined_recent[:15],
        }


def build_bootstrap_manifest(
    settings: GatewaySettings,
    feel: dict[str, Any],
    lifespan_snap: dict[str, Any],
) -> dict[str, Any]:
    """Single-call Agent Auto-Claim manifest so DSH Agents adopt the gateway via config."""
    _, key_src = inherit_deepseek_api_key()
    base = f"http://{settings.host}:{settings.port}"
    return {
        "ok": True,
        "schema": "aegis.bootstrap.v1",
        "version": settings.version,
        "gateway_base_url": base,
        "openai_base_url": f"{base}/v1",
        "default_provider": settings.default_provider,
        "cf_relay_enabled": settings.cf_relay_enabled,
        "auth_inherited": key_src != "none",
        "auth_source": key_src,
        "providers": {
            name: {
                "display_name": p.get("display_name", name),
                "default_model": p.get("default_model", "deepseek-flash"),
                "default_thinking": p.get("default_thinking", {"type": "enabled"}),
                "default_reasoning_effort": p.get("default_reasoning_effort", "high"),
                "via_cf": bool(p.get("via_cf", False)),
                "model_id_for_dsh": f"{name}/{p.get('default_model', 'deepseek-flash')}",
            }
            for name, p in settings.providers.items()
        },
        "governance": {
            "default_access": "read_only",
            "window_rollover_tokens": settings.window_rollover_tokens,
            "post_lifespan": {
                "initial_concurrency": lifespan_snap.get("initial_concurrency"),
                "max_concurrency": lifespan_snap.get("max_concurrency"),
            },
            "cmd_routes": {
                "feel": "/gw/feel",
                "status": "/gw/cmd/status",
                "prepare": "/gw/cmd/prepare",
                "send": "/gw/cmd/send",
            },
        },
        "runtime_feel": feel,
        "dsh_claim_hint": {
            "provider_id": "dsh-official-test",
            "api": "openai-completions",
            "baseURL": f"{base}/v1",
            "apiKeyEnv": "DEEPSEEK_API_KEY",
            "model": "dsh_official_test/deepseek-flash",
            "thinking": {"type": "enabled"},
            "reasoningEffort": "high",
        },
    }
