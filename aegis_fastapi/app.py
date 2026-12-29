"""Clean, portable FastAPI application factory (built-in RuntimeFeel + PostLifeSpan, zero extra tools)."""
from __future__ import annotations

from typing import Any

from fastapi import Body, FastAPI, Header, Query
from fastapi.responses import JSONResponse

from aegis_fastapi.command_sender import LocalCommandSenderService
from aegis_fastapi.config import GatewaySettings
from aegis_fastapi.decorators import GatewayPolicyError
from aegis_fastapi.middlewares import (
    PostLifeSpanManager,
    PostLifeSpanMiddleware,
    RequestContextMiddleware,
)
from aegis_fastapi.runtime_feel import probe_runtime_feel


def create_gateway_app(settings: GatewaySettings | None = None) -> FastAPI:
    cfg = settings or GatewaySettings()
    lifespan_mgr = PostLifeSpanManager(
        initial_concurrency=cfg.initial_concurrency,
        max_concurrency=cfg.max_concurrency,
        rate_window_seconds=cfg.rate_window_seconds,
        max_requests_per_window=cfg.max_requests_per_window,
    )
    cmd_service = LocalCommandSenderService(cfg, lifespan_mgr)

    app = FastAPI(
        title="Aegis Portable Gateway",
        version=cfg.version,
        docs_url=None,
        redoc_url=None,
    )
    app.add_middleware(PostLifeSpanMiddleware, manager=lifespan_mgr)
    app.add_middleware(RequestContextMiddleware)

    @app.exception_handler(GatewayPolicyError)
    async def handle_policy_error(_, exc: GatewayPolicyError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content=exc.to_payload())

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "version": cfg.version,
            "runtime_feel": probe_runtime_feel(force=False)["host"],
            "post_lifespan": lifespan_mgr.snapshot(),
        }

    @app.get("/gw/feel")
    def get_runtime_feel(force: bool = Query(default=False)) -> dict[str, Any]:
        return probe_runtime_feel(force=force)

    @app.get("/gw/cmd/status")
    def get_cmd_status() -> dict[str, Any]:
        return cmd_service.status()

    @app.post("/gw/cmd/prepare")
    def post_cmd_prepare(
        payload: dict[str, Any] = Body(...),
        x_gw_session: str | None = Header(default=None),
    ) -> dict[str, Any]:
        session_id = str(payload.get("session_id") or x_gw_session or "default")
        fields = payload.get("fields") if isinstance(payload.get("fields"), dict) else {}
        return cmd_service.prepare(
            fields=fields,
            session_id=session_id,
            access_mode=str(payload.get("access_mode") or "read_only"),
            allow_write=bool(payload.get("allow_write", False)),
        )

    @app.post("/gw/cmd/send")
    def post_cmd_send(
        payload: dict[str, Any] = Body(default_factory=dict),
        x_gw_ticket: str = Header(default=""),
    ) -> dict[str, Any]:
        return cmd_service.send(body=payload, ticket_header=x_gw_ticket)

    return app


app = create_gateway_app()
