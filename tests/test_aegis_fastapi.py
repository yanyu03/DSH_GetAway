"""Grayscale & production acceptance tests for Aegis Portable FastAPI Gateway."""
from __future__ import annotations

import time
from fastapi.testclient import TestClient

from aegis_fastapi import GatewaySettings, create_gateway_app


def _make_client(ttl: float = 30.0) -> TestClient:
    settings = GatewaySettings(ticket_ttl_seconds=ttl, initial_concurrency=2, max_concurrency=8)
    return TestClient(create_gateway_app(settings))


def _valid_frame(feel: dict, slot_1: str = "python3", slot_2: str = "--version") -> dict:
    return {
        "os_system": feel["host"]["system"],
        "os_version": feel["host"]["release"],
        "terminal": feel["shell"]["kind"],
        "slot_1": slot_1,
        "slot_2": slot_2,
        "slot_3": "NULL",
        "slot_4": "NULL",
        "slot_5": "NULL",
        "slot_6": "NULL",
        "slot_7": "NULL",
        "slot_8": "NULL",
    }


def test_health_and_builtin_runtime_feel():
    client = _make_client()
    r = client.get("/health")
    assert r.status_code == 200
    assert r.headers.get("X-Request-ID")
    assert r.headers.get("X-Response-Time-Ms")
    assert r.headers.get("X-Content-Type-Options") == "nosniff"

    feel = client.get("/gw/feel").json()
    assert feel["ok"] is True
    assert feel["host"]["system"]
    assert feel["shell"]["kind"] != "Unknown"


def test_bootstrap_autoclaim_and_default_cf_disabled():
    client = _make_client()
    bs = client.get("/gw/bootstrap")
    assert bs.status_code == 200
    data = bs.json()
    assert data["ok"] is True
    assert data["default_provider"] == "ds_official"
    assert data["cf_relay_enabled"] is False
    assert "dsh_official_test" in data["providers"]
    assert data["providers"]["ds_official"]["via_cf"] is False
    assert data["providers"]["dsh_official_test"]["via_cf"] is False
    assert data["dsh_claim_hint"]["provider_id"] == "dsh-official-test"

    provs = client.get("/gw/providers").json()
    assert provs["cf_relay_enabled"] is False
    assert "ds_official" in provs["providers"]
    assert "dsh_official_test" in provs["providers"]


def test_post_lifespan_slow_start_2_to_8_and_status_taxonomy():
    client = _make_client()
    feel = client.get("/gw/feel").json()
    sid = "sess-slowstart"
    body = {"session_id": sid, "fields": _valid_frame(feel)}

    # 1. Initial concurrency = 2 -> 3rd hits 429
    r1 = client.post("/gw/cmd/prepare", json=body, headers={"X-GW-Session": sid})
    r2 = client.post("/gw/cmd/prepare", json=body, headers={"X-GW-Session": sid})
    r3 = client.post("/gw/cmd/prepare", json=body, headers={"X-GW-Session": sid})
    assert r1.status_code == 200 and r2.status_code == 200
    assert r3.status_code == 429 and r3.json()["code"] == "CONCURRENCY_QUOTA_EXCEEDED"
    assert r1.headers.get("X-GW-Concurrency-Quota") == "2/8"

    # 2. Execute 2 -> reclaim -> promote 2 -> 4
    s1 = client.post("/gw/cmd/send", json={}, headers={"X-GW-Ticket": r1.json()["ticket"], "X-GW-Session": sid})
    s2 = client.post("/gw/cmd/send", json={}, headers={"X-GW-Ticket": r2.json()["ticket"], "X-GW-Session": sid})
    assert s1.status_code == 200 and s2.status_code == 200
    assert s2.json()["lifespan"]["granted_concurrency"] == 4

    # 3. Replay consumed ticket => 422
    rep = client.post("/gw/cmd/send", json={}, headers={"X-GW-Ticket": r1.json()["ticket"]})
    assert rep.status_code == 422 and rep.json()["code"] == "TICKET_CONSUMED"

    # 4. Missing ticket => 401
    miss = client.post("/gw/cmd/send", json={})
    assert miss.status_code == 401 and miss.json()["code"] == "TICKET_MISSING"

    # 5. Raw cmd => 403
    raw = client.post("/gw/cmd/send", json={"cmd": "python3 --version"})
    assert raw.status_code == 403 and raw.json()["code"] == "RAW_COMMAND_FORBIDDEN"


def test_expired_ticket_returns_401_and_reclaims():
    client = _make_client(ttl=0.15)
    feel = client.get("/gw/feel").json()
    r1 = client.post("/gw/cmd/prepare", json={"session_id": "exp-s", "fields": _valid_frame(feel)})
    assert r1.status_code == 200
    time.sleep(0.25)
    ex = client.post("/gw/cmd/send", json={}, headers={"X-GW-Ticket": r1.json()["ticket"]})
    assert ex.status_code == 401 and ex.json()["code"] == "TICKET_EXPIRED"


def test_decorators_whitespace_and_readonly_enforcement():
    client = _make_client()
    feel = client.get("/gw/feel").json()

    # Whitespace in slot_2 => 400
    bad_ws = _valid_frame(feel, slot_1="python3", slot_2="--version --help")
    r_ws = client.post("/gw/cmd/prepare", json={"session_id": "dec-s", "fields": bad_ws})
    assert r_ws.status_code == 400 and r_ws.json()["code"] == "SLOT_WHITESPACE_FORBIDDEN"

    # Default read-only gate => 403
    r_ro = client.post(
        "/gw/cmd/prepare",
        json={"session_id": "dec-s", "access_mode": "write_required", "allow_write": False, "fields": _valid_frame(feel)},
    )
    assert r_ro.status_code == 403 and r_ro.json()["code"] == "READ_ONLY_BLOCKED"

    # Out-of-scope path => 403
    bad_path = _valid_frame(feel, slot_1="ls", slot_2="/etc")
    r_path = client.post("/gw/cmd/prepare", json={"session_id": "dec-s", "fields": bad_path})
    assert r_path.status_code == 403 and r_path.json()["code"] == "PATH_OUT_OF_SCOPE"
