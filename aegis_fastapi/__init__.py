"""Aegis Portable FastAPI Gateway — Host-agnostic, minimal, built-in RuntimeFeel + PostLifeSpan."""
from aegis_fastapi.app import create_gateway_app
from aegis_fastapi.config import GatewaySettings
from aegis_fastapi.runtime_feel import probe_runtime_feel

__all__ = ["create_gateway_app", "GatewaySettings", "probe_runtime_feel"]
