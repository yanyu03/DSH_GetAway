"""Clean, portable FastAPI application factory (v1.1 Easy Edition: Config Auto-Claim + Official-First Proxy + RuntimeFeel + PostLifeSpan)."""
from __future__ import annotations

import asyncio
import gc
import os
import sys
from contextlib import asynccontextmanager
from typing import Any

try:
    import resource as _resource
except Exception:
    _resource = None

from fastapi import Body, FastAPI, Header, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from aegis_fastapi.command_sender import LocalCommandSenderService
from aegis_fastapi.config import GatewaySettings
from aegis_fastapi.dashboard import DASHBOARD_HTML
from aegis_fastapi.decorators import GatewayPolicyError
from aegis_fastapi.ledger import AegisLedger
from aegis_fastapi.middlewares import (
    ApiTokenAuthMiddleware,
    PostLifeSpanManager,
    PostLifeSpanMiddleware,
    RequestContextMiddleware,
)
from aegis_fastapi.runtime_feel import probe_runtime_feel
from aegis_fastapi.rules_dispatch import RuleDispatchService
from aegis_fastapi.upstream_proxy import UpstreamProxyService, build_bootstrap_manifest
from aegis_fastapi.watchdog import EasyWatchdog


def _process_rss_mb() -> float | None:
    if _resource is None:
        return None
    raw = _resource.getrusage(_resource.RUSAGE_SELF).ru_maxrss
    # macOS reports bytes; Linux reports KiB
    divisor = (1024.0 * 1024.0) if sys.platform == "darwin" else 1024.0
    return round(raw / divisor, 1)


def _open_fd_count() -> int | None:
    for d in ("/proc/self/fd", "/dev/fd"):
        if os.path.isdir(d):
            try:
                return len(os.listdir(d))
            except Exception:
                pass
    return None


def create_gateway_app(settings: GatewaySettings | None = None) -> FastAPI:
    cfg = settings or GatewaySettings.from_config()
    lifespan_mgr = PostLifeSpanManager(
        initial_concurrency=cfg.initial_concurrency,
        max_concurrency=cfg.max_concurrency,
        rate_window_seconds=cfg.rate_window_seconds,
        max_requests_per_window=cfg.max_requests_per_window,
    )
    ledger = AegisLedger(mode=cfg.ledger_mode, ledger_dir=cfg.ledger_dir)
    cmd_service = LocalCommandSenderService(cfg, lifespan_mgr, ledger=ledger)
    proxy_service = UpstreamProxyService(cfg, ledger=ledger)
    watchdog = EasyWatchdog(consecutive_fail_limit=3)
    rules_service = RuleDispatchService(rules_dir=cfg.rules_dir, ledger=ledger)
    gc_stats: dict[str, Any] = {"runs": 0, "collected_total": 0, "idle_sessions_swept": 0, "cache_entries_swept": 0}

    @asynccontextmanager
    async def _lifespan(_app: FastAPI):
        import logging as _logging
        _log = _logging.getLogger("uvicorn.error")
        # Tune cyclic GC thresholds to reduce stop-the-world pauses during SSE streaming
        gc.set_threshold(1200, 15, 15)
        interval_s = max(30.0, float(cfg.gc_interval_seconds))
        idle_hard_evict_s = float(cfg.cache_ttl_seconds) + float(cfg.cache_grace_seconds)
        _log.info(
            "[aegis-gc] started thresholds=%s interval=%ss idle_evict=%ss (1h+30m grace)",
            list(gc.get_threshold()), int(interval_s), int(idle_hard_evict_s),
        )

        async def _hygiene_loop():
            while True:
                await asyncio.sleep(interval_s)
                try:
                    swept_sess = lifespan_mgr.sweep_idle_sessions(idle_hard_evict_s)
                    swept_cache = proxy_service.sweep_cache()
                    gc_stats["idle_sessions_swept"] += swept_sess
                    gc_stats["cache_entries_swept"] += swept_cache
                    collected = gc.collect(1)
                    if gc.get_count()[2] >= 12:
                        collected += gc.collect(2)
                    gc_stats["runs"] += 1
                    gc_stats["collected_total"] += int(collected)
                    if swept_sess or swept_cache or collected:
                        _log.info(
                            "[aegis-gc] run=%d collected=%d swept_sessions=%d swept_cache=%d rss_mb=%s open_fds=%s",
                            gc_stats["runs"], collected, swept_sess, swept_cache, _process_rss_mb(), _open_fd_count(),
                        )
                except Exception:
                    pass

        async def _ledger_flush_loop():
            flush_s = max(2.0, float(cfg.ledger_flush_seconds))
            while True:
                await asyncio.sleep(flush_s)
                try:
                    ledger.flush()
                except Exception:
                    pass

        bg_task = asyncio.create_task(_hygiene_loop())
        ledger_task = asyncio.create_task(_ledger_flush_loop()) if cfg.ledger_mode != "off" else None
        try:
            yield
        finally:
            bg_task.cancel()
            if ledger_task is not None:
                ledger_task.cancel()
            for t in (bg_task, ledger_task):
                if t is not None:
                    try:
                        await t
                    except asyncio.CancelledError:
                        pass
            ledger.flush()
            await proxy_service.aclose()

    app = FastAPI(
        title="Aegis Portable Gateway",
        version=cfg.version,
        docs_url=None,
        redoc_url=None,
        lifespan=_lifespan,
    )
    app.add_middleware(PostLifeSpanMiddleware, manager=lifespan_mgr)
    app.add_middleware(ApiTokenAuthMiddleware)
    app.add_middleware(RequestContextMiddleware)

    @app.exception_handler(GatewayPolicyError)
    async def handle_policy_error(_, exc: GatewayPolicyError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content=exc.to_payload())

    _frontend_dir = os.path.join(os.path.dirname(__file__), "frontend")
    _index_html = os.path.join(_frontend_dir, "index.html")
    if os.path.isdir(_frontend_dir):
        app.mount("/ui/assets", StaticFiles(directory=_frontend_dir), name="ui_assets")

    @app.get("/", response_class=HTMLResponse)
    @app.get("/ui", response_class=HTMLResponse)
    def get_dashboard():
        if os.path.isfile(_index_html):
            return FileResponse(_index_html, media_type="text/html; charset=utf-8")
        return HTMLResponse(content=DASHBOARD_HTML)

    @app.get("/health")
    def health() -> dict[str, Any]:
        import shutil as _shutil
        disk_free_mb = round(_shutil.disk_usage(".").free / (1024 * 1024), 1)
        mem_avail_mb = None
        try:
            with open("/proc/meminfo", "r", encoding="utf-8") as mf:
                for line in mf:
                    if line.startswith("MemAvailable:"):
                        mem_avail_mb = round(int(line.split()[1]) / 1024.0, 1)
                        break
        except Exception:
            pass
        return {
            "status": "ok",
            "version": cfg.version,
            "profile": cfg.profile,
            "default_provider": cfg.default_provider,
            "cf_relay_enabled": cfg.cf_relay_enabled,
            "host_resources": {"disk_free_mb": disk_free_mb, "mem_avail_mb": mem_avail_mb},
            "gc": {
                "thresholds": list(gc.get_threshold()),
                "counts": list(gc.get_count()),
                "rss_mb": _process_rss_mb(),
                "open_fds": _open_fd_count(),
                **gc_stats,
            },
            "runtime_feel": probe_runtime_feel(force=False)["host"],
            "post_lifespan": lifespan_mgr.snapshot(),
            "watchdog": watchdog.snapshot(),
            "rules_dispatch": rules_service.snapshot(),
            "ledger": ledger.snapshot(),
            "open_cmd_mode": cfg.open_cmd_mode,
            "byok_only": cfg.byok_only,
        }

    @app.get("/gw/config")
    def get_public_config() -> dict[str, Any]:
        return cfg.to_public_spec()

    @app.get("/gw/ledger/summary")
    def get_ledger_summary(days: int = Query(default=7, ge=1, le=90)) -> dict[str, Any]:
        return ledger.summary(days=days)

    @app.get("/gw/ledger/events")
    def get_ledger_events(
        limit: int = Query(default=50, ge=1, le=200),
        kind: str | None = Query(default=None),
        days: int = Query(default=7, ge=1, le=90),
    ) -> dict[str, Any]:
        return ledger.recent_events(limit=limit, kind=kind, days=days)

    @app.get("/gw/rules/catalog")
    def get_rules_catalog() -> dict[str, Any]:
        return rules_service.catalog(open_cmd_mode=cfg.open_cmd_mode)

    @app.post("/gw/rules/request")
    def post_rules_request(
        request: Request,
        payload: dict[str, Any] = Body(default_factory=dict),
        x_gw_session: str | None = Header(default=None),
    ) -> dict[str, Any]:
        tenant_id = str(getattr(request.state, "tenant_id", "local") or "local")
        raw_sid = str(payload.get("session_id") or x_gw_session or "default")
        scoped_sid = f"{tenant_id}:{raw_sid}" if tenant_id not in ("local", "owner") else raw_sid
        packs = payload.get("packs") if isinstance(payload.get("packs"), list) else None
        return rules_service.request_rules(
            packs=packs,
            intent=str(payload.get("intent") or ""),
            session_id=scoped_sid,
            discomfort=str(payload.get("discomfort") or ""),
            feel=probe_runtime_feel(force=False),
            open_cmd_mode=cfg.open_cmd_mode,
        )

    @app.post("/gw/watchdog/event")
    def post_watchdog_event(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        sid = str(payload.get("session_id") or "default")
        kind = str(payload.get("kind") or "tool")
        if kind == "llm_finish":
            sig = watchdog.inspect_llm_finish(sid, str(payload.get("finish_reason") or ""))
        else:
            sig = watchdog.record_tool_outcome(
                sid,
                str(payload.get("tool") or "unknown"),
                bool(payload.get("ok", True)),
                str(payload.get("detail") or ""),
            )
        return {"ok": True, "signal": sig, "watchdog": watchdog.snapshot()}

    @app.get("/gw/bootstrap")
    def get_bootstrap() -> dict[str, Any]:
        return build_bootstrap_manifest(cfg, probe_runtime_feel(force=False), lifespan_mgr.snapshot())

    @app.get("/gw/providers")
    def get_providers() -> dict[str, Any]:
        return {
            "ok": True,
            "default_provider": cfg.default_provider,
            "cf_relay_enabled": cfg.cf_relay_enabled,
            "providers": cfg.providers,
        }

    @app.get("/gw/telemetry")
    def get_telemetry() -> dict[str, Any]:
        return proxy_service.telemetry_summary()

    @app.get("/gw/feel")
    def get_runtime_feel(force: bool = Query(default=False)) -> dict[str, Any]:
        return probe_runtime_feel(force=force)

    @app.get("/gw/cmd/status")
    def get_cmd_status() -> dict[str, Any]:
        return cmd_service.status()

    @app.post("/gw/cmd/prepare")
    def post_cmd_prepare(
        request: Request,
        payload: dict[str, Any] = Body(...),
        x_gw_session: str | None = Header(default=None),
    ) -> dict[str, Any]:
        tenant_id = str(getattr(request.state, "tenant_id", "local") or "local")
        raw_sid = str(payload.get("session_id") or x_gw_session or "default")
        scoped_sid = f"{tenant_id}:{raw_sid}" if tenant_id not in ("local", "owner") else raw_sid
        fields = payload.get("fields") if isinstance(payload.get("fields"), dict) else {}
        return cmd_service.prepare(
            fields=fields,
            session_id=scoped_sid,
            access_mode=str(payload.get("access_mode") or "read_only"),
            allow_write=bool(payload.get("allow_write", False)),
        )

    @app.post("/gw/cmd/send")
    def post_cmd_send(
        payload: dict[str, Any] = Body(default_factory=dict),
        x_gw_ticket: str = Header(default=""),
    ) -> dict[str, Any]:
        return cmd_service.send(body=payload, ticket_header=x_gw_ticket)

    @app.get("/v1/models")
    def get_v1_models() -> dict[str, Any]:
        items = []
        for pname, pcfg in cfg.providers.items():
            mid = f"{pname}/{pcfg.get('default_model') or 'deepseek-flash'}"
            items.append({"id": mid, "object": "model", "owned_by": pname})
        return {"object": "list", "data": items}

    @app.post("/v1/chat/completions")
    def post_chat_completions(
        request: Request,
        payload: dict[str, Any] = Body(...),
        authorization: str = Header(default=""),
        x_gw_provider: str | None = Header(default=None),
        x_gw_session: str | None = Header(default=None),
    ):
        import secrets as _secrets
        tenant_id = str(getattr(request.state, "tenant_id", "local") or "local")
        gw_tok = os.environ.get("AEGIS_API_TOKEN", "").strip()
        byok_only = cfg.byok_only or (tenant_id not in ("local", "owner"))

        eff_auth = authorization
        if authorization.strip().lower().startswith("bearer "):
            btok = authorization.strip()[7:].strip()
            # Never forward gateway access tokens to upstream providers
            if gw_tok and btok == gw_tok:
                eff_auth = ""
            elif tenant_id not in ("local", "owner"):
                # If tenant accidentally put their gateway token in Authorization without BYOK key
                raw_tmap = os.environ.get("AEGIS_TENANT_TOKENS", "")
                if btok and f":{btok}" in raw_tmap:
                    eff_auth = ""

        # Enforce PostLifeSpan lifecycle & rate-limit for external tenants on /v1/chat/completions
        lease_tid = ""
        lease_sid = f"{tenant_id}:{x_gw_session or 'chat'}"
        if tenant_id not in ("local", "owner"):
            lease_tid = f"chat_{_secrets.token_hex(6)}"
            ok_lease, lease_st, lease_meta = lifespan_mgr.acquire_lease(lease_sid, lease_tid, 120.0)
            if not ok_lease:
                raise GatewayPolicyError(lease_st, lease_meta["code"], lease_meta["error"], extra=lease_meta)

        if bool(payload.get("stream", False)):
            def _release(ok: bool) -> None:
                if lease_tid:
                    lifespan_mgr.release_lease(lease_tid, lease_sid, succeeded=ok)
            extra_resp_headers: dict[str, str] = {}
            try:
                stream_iter = proxy_service.stream_chat_completion(
                    body=payload,
                    provider_hint=x_gw_provider,
                    incoming_auth=eff_auth,
                    tenant_id=tenant_id,
                    byok_only=byok_only,
                    on_done=_release,
                    out_headers=extra_resp_headers,
                )
            except Exception:
                _release(False)
                raise
            sse_headers = {
                "Cache-Control": "no-cache, no-transform",
                "X-Accel-Buffering": "no",
                "Connection": "keep-alive",
                **extra_resp_headers,
            }
            return StreamingResponse(
                stream_iter,
                media_type="text/event-stream; charset=utf-8",
                headers=sse_headers,
            )
        try:
            extra_resp_headers = {}
            status_code, data = proxy_service.forward_chat_completion(
                body=payload,
                provider_hint=x_gw_provider,
                incoming_auth=eff_auth,
                tenant_id=tenant_id,
                byok_only=byok_only,
                out_headers=extra_resp_headers,
            )
            if lease_tid:
                lifespan_mgr.release_lease(lease_tid, lease_sid, succeeded=(status_code == 200))
            return JSONResponse(status_code=status_code, content=data, headers=extra_resp_headers)
        except Exception:
            if lease_tid:
                lifespan_mgr.release_lease(lease_tid, lease_sid, succeeded=False)
            raise

    return app


app = create_gateway_app()
