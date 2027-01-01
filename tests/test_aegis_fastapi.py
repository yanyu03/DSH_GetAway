"""Grayscale & production acceptance tests for Aegis Portable FastAPI Gateway."""
from __future__ import annotations

import os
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

    # Out-of-scope path => 403 (with explicit penalty_applied=True)
    bad_path = _valid_frame(feel, slot_1="ls", slot_2="/etc")
    r_path = client.post("/gw/cmd/prepare", json={"session_id": "dec-s", "fields": bad_path})
    assert r_path.status_code == 403
    assert r_path.json()["code"] == "PATH_OUT_OF_SCOPE"
    assert r_path.json()["penalty_applied"] is True
    assert "granted_concurrency" in r_path.json()


def test_global_rate_limit_10_per_min_and_multitenant_10_lock():
    # 1. Global 10 req/min limit across multiple tenants
    settings_rl = GatewaySettings(
        ticket_ttl_seconds=30.0,
        rate_window_seconds=60.0,
        max_requests_per_window=10,
        initial_concurrency=2,
        max_concurrency=10,
    )
    client_rl = TestClient(create_gateway_app(settings_rl))
    h = client_rl.get("/health").json()
    assert "host_resources" in h and "disk_free_mb" in h["host_resources"]

    feel = client_rl.get("/gw/feel").json()
    for i in range(10):
        tid = f"tenant-rl-{i}"
        resp = client_rl.post(
            "/gw/cmd/prepare",
            json={"session_id": tid, "fields": _valid_frame(feel)},
            headers={"X-GW-Session": tid},
        )
        assert resp.status_code == 200, f"req {i} failed: {resp.text}"

    # 11th request from a brand-new tenant must still be blocked by global 10/min cap
    r11 = client_rl.post(
        "/gw/cmd/prepare",
        json={"session_id": "tenant-rl-11", "fields": _valid_frame(feel)},
        headers={"X-GW-Session": "tenant-rl-11"},
    )
    assert r11.status_code == 429 and r11.json()["code"] == "RATE_LIMIT_EXCEEDED"

    # 2. Multi-tenant global concurrency lock = 10 (5 tenants x 2 slots = 10; 6th tenant blocked)
    settings_mt = GatewaySettings(
        ticket_ttl_seconds=30.0,
        rate_window_seconds=60.0,
        max_requests_per_window=30,
        initial_concurrency=2,
        max_concurrency=10,
    )
    client_mt = TestClient(create_gateway_app(settings_mt))
    for t in range(5):
        tid = f"tenant-mt-{t}"
        for _ in range(2):
            resp = client_mt.post(
                "/gw/cmd/prepare",
                json={"session_id": tid, "fields": _valid_frame(feel)},
                headers={"X-GW-Session": tid},
            )
            assert resp.status_code == 200

    # 6th tenant tries to acquire slot 11 -> 429 CONCURRENCY_QUOTA_EXCEEDED with global_active_leases == 10
    r_cap = client_mt.post(
        "/gw/cmd/prepare",
        json={"session_id": "tenant-mt-6", "fields": _valid_frame(feel)},
        headers={"X-GW-Session": "tenant-mt-6"},
    )
    assert r_cap.status_code == 429
    body_cap = r_cap.json()
    assert body_cap["code"] == "CONCURRENCY_QUOTA_EXCEEDED"
    assert body_cap["global_active_leases"] == 10


def test_optional_api_token_guard(monkeypatch):
    monkeypatch.setenv("AEGIS_API_TOKEN", "test-secret-token-123")
    client = _make_client()
    assert client.get("/health").status_code == 200
    assert client.get("/gw/feel").status_code == 401
    assert client.get("/gw/feel", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert client.get("/gw/feel", headers={"Authorization": "Bearer test-secret-token-123"}).status_code == 200
    assert client.get("/gw/feel", headers={"X-Aegis-Token": "test-secret-token-123"}).status_code == 200


def test_readonly_sre_guards_block_mutations():
    client = _make_client()
    feel = client.get("/gw/feel").json()
    for s1, s2 in (
        ("systemctl", "restart"),
        ("wg", "showconf"),
        ("warp-cli", "disconnect"),
        ("ip", "flush"),
        ("curl", "https://example.com"),
    ):
        r = client.post(
            "/gw/cmd/prepare",
            json={"session_id": "ro-sre", "fields": _valid_frame(feel, slot_1=s1, slot_2=s2)},
        )
        assert r.status_code == 400 and r.json()["code"] == "SYNTAX_READONLY_FLAG_BLOCKED", f"{s1} {s2}: {r.text}"


def test_bounded_ram_ttl_cache_zero_disk_wear():
    from aegis_fastapi.upstream_proxy import BoundedTTLCache

    c = BoundedTTLCache(ttl_seconds=3600.0, max_entries=2, max_bytes=1024)
    assert c.get("k1") is None
    c.set("k1", {"a": 1}, 400)
    c.set("k2", {"b": 2}, 400)
    assert c.get("k1") == {"a": 1}
    # Adding k3 (400B) exceeds 1024B -> evicts LRU (k2)
    c.set("k3", {"c": 3}, 400)
    assert c.get("k2") is None
    assert c.get("k1") == {"a": 1}
    snap = c.snapshot()
    assert snap["storage"] == "ram_only_zero_disk_wear"
    assert snap["entries"] == 2 and snap["hits"] == 2
    assert snap["hard_evict_seconds"] == 5400.0

    # Verify 2-stage 1h + 30m reactivation grace eviction (generous margins for shared CI VMs)
    c2 = BoundedTTLCache(ttl_seconds=0.15, grace_seconds=0.60, max_entries=4, max_bytes=1024)
    c2.set("sess", {"v": 1}, 64)
    time.sleep(0.22)  # Past soft TTL (0.15s), well inside grace window (0.75s) -> reactivates!
    assert c2.get("sess") == {"v": 1}
    assert c2.reactivations == 1
    time.sleep(0.85)  # Past soft TTL + grace (0.75s) -> hard evicted, forces reload!
    assert c2.get("sess") is None
    assert c2.evictions_expired >= 1

    # Verify /health exposes GC & resource hygiene metrics & /ui dashboard renders
    with _make_client() as client:
        h = client.get("/health").json()
        assert "gc" in h and h["gc"]["thresholds"] == [1200, 15, 15]
        assert "rss_mb" in h["gc"] and "runs" in h["gc"]
        ui = client.get("/ui")
        assert ui.status_code == 200 and "Aegis DSH Gateway" in ui.text
        root = client.get("/")
        assert root.status_code == 200 and "Aegis DSH Gateway" in root.text


def test_multi_tenant_unique_tokens_isolation_and_byok_enforcement(monkeypatch):
    monkeypatch.setenv("AEGIS_API_TOKEN", "owner-secret-key")
    monkeypatch.setenv("AEGIS_TENANT_TOKENS", "alice:agk_alice_111,bob:agk_bob_222")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-owner-private-balance-never-leak")
    client = _make_client()

    # Unknown token -> 401
    assert client.get("/gw/feel", headers={"X-Aegis-Token": "wrong"}).status_code == 401

    # Valid unique tenant tokens pass auth
    assert client.get("/gw/feel", headers={"X-Aegis-Token": "agk_alice_111"}).status_code == 200
    assert client.get("/gw/feel", headers={"X-Aegis-Token": "agk_bob_222"}).status_code == 200

    # External tenant WITHOUT their own upstream BYOK key MUST NOT use owner's DEEPSEEK_API_KEY
    r_no_byok = client.post(
        "/v1/chat/completions",
        json={"model": "ds_official/deepseek-flash", "messages": [{"role": "user", "content": "hi"}]},
        headers={"X-Aegis-Token": "agk_alice_111"},
    )
    assert r_no_byok.status_code == 401
    assert r_no_byok.json()["code"] == "TENANT_UPSTREAM_KEY_REQUIRED"

    # Tenant session isolation: Alice fills her 2-slot slow-start quota; Bob's identical session_id="shared" is unaffected
    feel = client.get("/gw/feel", headers={"X-Aegis-Token": "agk_alice_111"}).json()
    for _ in range(2):
        assert client.post(
            "/gw/cmd/prepare",
            json={"session_id": "shared", "fields": _valid_frame(feel)},
            headers={"X-Aegis-Token": "agk_alice_111"},
        ).status_code == 200
    # Alice's 3rd slot -> 429
    assert client.post(
        "/gw/cmd/prepare",
        json={"session_id": "shared", "fields": _valid_frame(feel)},
        headers={"X-Aegis-Token": "agk_alice_111"},
    ).status_code == 429
    # Bob's same session_id="shared" still gets 200 cleanly (isolated under bob:shared)
    assert client.post(
        "/gw/cmd/prepare",
        json={"session_id": "shared", "fields": _valid_frame(feel)},
        headers={"X-Aegis-Token": "agk_bob_222"},
    ).status_code == 200


def test_rules_catalog_and_on_demand_request(monkeypatch):
    monkeypatch.setenv("AEGIS_CMD_OPEN_MODE", "true")
    client = TestClient(create_gateway_app())

    cat = client.get("/gw/rules/catalog")
    assert cat.status_code == 200
    cdata = cat.json()
    assert cdata["open_cmd_mode"] is True
    assert any(p["id"] == "core.http_signals" for p in cdata["packs"])

    req = client.post(
        "/gw/rules/request",
        json={
            "session_id": "s-rules",
            "packs": ["core.http_signals", "cmd.open_nondestructive"],
            "discomfort": "需要知道允许哪些开放命令",
        },
    )
    assert req.status_code == 200
    rdata = req.json()
    assert rdata["dispatched_count"] == 2
    assert rdata["live_headers"]["os_system"]

    # Opt-in Anty v2.2 rule card is also available on demand
    req_anty = client.post("/gw/rules/request", json={"session_id": "s-anty", "packs": ["flow.anty_v2"]})
    assert req_anty.status_code == 200
    assert req_anty.json()["cards"][0]["id"] == "flow.anty_v2"

    h = client.get("/health").json()
    assert h["open_cmd_mode"] is True
    assert h["rules_dispatch"]["requests_total"] == 1
    assert h["rules_dispatch"]["discomfort_reports"] == 1


def test_open_nondestructive_cmd_mode_and_http_pinpoint(monkeypatch):
    monkeypatch.setenv("AEGIS_CMD_OPEN_MODE", "true")
    client = TestClient(create_gateway_app())
    feel = client.get("/gw/feel").json()
    host = feel["host"]
    shell = feel["shell"]["kind"]

    def make_frame(*args: str) -> dict:
        f = {"os_system": host["system"], "os_version": host["release"], "terminal": shell}
        for i in range(1, 9):
            f[f"slot_{i}"] = args[i - 1] if i - 1 < len(args) else "NULL"
        return f

    # 1. Non-whitelisted safe tool ('whoami' exists on macOS/Linux/Windows) works in open mode
    r_ok = client.post("/gw/cmd/prepare", json={"session_id": "open-1", "fields": make_frame("whoami")})
    assert r_ok.status_code == 200
    tk = r_ok.json()["ticket"]
    r_exec = client.post("/gw/cmd/send", headers={"X-GW-Ticket": tk}, json={})
    assert r_exec.status_code == 200
    assert r_exec.json()["ok"] is True

    # 2. High-risk command (rm) with relative arg is hard-blocked with 403 HIGH_RISK_CMD_BLOCKED + penalty
    r_rm = client.post("/gw/cmd/prepare", json={"session_id": "open-1", "fields": make_frame("rm", "-rf", "dummy_target")})
    assert r_rm.status_code == 403
    assert r_rm.json()["code"] == "HIGH_RISK_CMD_BLOCKED"
    assert r_rm.json()["penalty_applied"] is True

    # 3. Missing binary returns canonical 404
    r_404 = client.post("/gw/cmd/prepare", json={"session_id": "open-1", "fields": make_frame("nonexistent_bin_xyz_999")})
    assert r_404.status_code == 404
    assert r_404.json()["code"] == "CMD_NOT_FOUND"

    # 4. Forbidden shell metachar returns 400 with exact offending_chars pinpoint
    r_meta = client.post("/gw/cmd/prepare", json={"session_id": "open-1", "fields": make_frame("echo", "a;b")})
    assert r_meta.status_code == 400
    assert r_meta.json()["offending_slot"] == "slot_2"
    assert "';'" in r_meta.json()["offending_chars"]


def test_unified_profile_config_and_external_rules_dir(monkeypatch, tmp_path):
    # Drop an external JSON rule card into AEGIS_RULES_DIR (zero Python hardcoding)
    rules_dir = tmp_path / "rules"
    rules_dir.mkdir()
    (rules_dir / "custom.json").write_text(
        '{"id": "custom.demo", "title": "External Demo Card", "approx_tokens": 42, "keywords": ["demo"], "card": {"rule_1": "loaded from disk"}}',
        encoding="utf-8",
    )
    monkeypatch.setenv("AEGIS_PROFILE", "sandbox")
    monkeypatch.setenv("AEGIS_RULES_DIR", str(rules_dir))
    client = TestClient(create_gateway_app())

    cfg_resp = client.get("/gw/config")
    assert cfg_resp.status_code == 200
    spec = cfg_resp.json()
    assert spec["schema"] == "aegis.config.v1"
    assert spec["profile"] == "sandbox"
    assert spec["open_cmd_mode"] is True
    assert spec["cmd_frame"]["max_slot_length"] == 64
    assert spec["rules_dir_configured"] is True

    req = client.post("/gw/rules/request", json={"packs": ["custom.demo"]})
    assert req.status_code == 200
    assert req.json()["cards"][0]["rules"]["rule_1"] == "loaded from disk"

    # Switch to cloud profile -> byok_only=True, open_cmd_mode=False
    monkeypatch.setenv("AEGIS_PROFILE", "cloud")
    monkeypatch.delenv("AEGIS_CMD_OPEN_MODE", raising=False)
    cloud_client = TestClient(create_gateway_app())
    cspec = cloud_client.get("/gw/config").json()
    assert cspec["profile"] == "cloud"
    assert cspec["byok_only"] is True
    assert cspec["open_cmd_mode"] is False
    assert cspec["lifespan"]["max_requests_per_window"] == 10
    assert cspec["ledger"]["mode"] == "off"


def test_config_doctor_redacted_and_cross_platform(monkeypatch, tmp_path):
    from aegis_fastapi.config import run_doctor

    monkeypatch.setenv("AEGIS_PROFILE", "local")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test-secret-value-1234567890")
    monkeypatch.setenv("AEGIS_LEDGER_DIR", str(tmp_path / "ledger"))
    rep = run_doctor()
    assert rep["ok"] is True
    assert rep["schema"] == "aegis.doctor.v1"
    assert rep["runtime"]["python_ok"] is True
    assert rep["config"]["key_preview"] == "sk-t...7890"
    assert "1234567890" not in str(rep)


def test_ledger_jsonl_and_sqlite_persistence_and_cloud_zero_disk_wear(monkeypatch, tmp_path):
    from aegis_fastapi.ledger import AegisLedger

    # 1. Cloud profile defaults to ledger_mode='off' -> ZERO disk files created!
    cloud_dir = tmp_path / "cloud_ledger"
    monkeypatch.setenv("AEGIS_PROFILE", "cloud")
    monkeypatch.setenv("AEGIS_LEDGER_DIR", str(cloud_dir))
    with TestClient(create_gateway_app()) as c_cloud:
        s = c_cloud.get("/gw/ledger/summary").json()
        assert s["mode"] == "off"
        assert not cloud_dir.exists()

    # 2. JSONL mode survives gateway restart & never stores stdout/prompt/keys
    jsonl_dir = tmp_path / "jsonl_ledger"
    monkeypatch.setenv("AEGIS_PROFILE", "local")
    monkeypatch.setenv("AEGIS_LEDGER_MODE", "jsonl")
    monkeypatch.setenv("AEGIS_LEDGER_DIR", str(jsonl_dir))
    with TestClient(create_gateway_app()) as c1:
        feel = c1.get("/gw/feel").json()
        bad = _valid_frame(feel)
        bad["slot_1"] = "rm"
        assert c1.post("/gw/cmd/prepare", json={"session_id": "s1", "fields": bad}).status_code == 403
        assert c1.post("/gw/rules/request", json={"session_id": "s1", "intent": "http"}).status_code == 200
    # Lifespan exit flushed to disk -> new gateway instance reads persisted 403 & rule events!
    with TestClient(create_gateway_app()) as c2:
        summ = c2.get("/gw/ledger/summary?days=7").json()
        assert summ["mode"] == "jsonl"
        assert summ["cmd"]["blocks_403"] >= 1
        assert summ["rules"]["dispatched"] >= 1
        evs = c2.get("/gw/ledger/events?limit=10&kind=cmd").json()
        assert evs["count"] >= 1 and evs["events"][0]["status_code"] == 403

    # 3. SQLite WAL mode persists & aggregates cleanly
    sq_dir = tmp_path / "sqlite_ledger"
    led = AegisLedger(mode="sqlite", ledger_dir=str(sq_dir))
    led.record_llm(tenant="owner", provider="ds_official", model="deepseek-flash", prompt_tokens=1000, completion_tokens=100, cached_tokens=900, ttft_ms=500, total_ms=1200)
    assert led.flush() == 1
    led2 = AegisLedger(mode="sqlite", ledger_dir=str(sq_dir))
    s2 = led2.summary(days=7)
    assert s2["mode"] == "sqlite"
    assert s2["llm"]["requests"] == 1
    assert s2["llm"]["cache_hit_pct"] == 90.0


def test_mcp_bridge_end_to_end_self_heal_and_execute(monkeypatch):
    import json
    from aegis_fastapi.mcp_bridge import AegisMcpBridge

    monkeypatch.setenv("AEGIS_PROFILE", "local")
    monkeypatch.setenv("AEGIS_LEDGER_MODE", "off")
    client = TestClient(create_gateway_app())

    def test_caller(_base, _tok, method, path, body=None, extra_headers=None):
        hdrs = dict(extra_headers or {})
        if method == "GET":
            r = client.get(path, headers=hdrs)
        else:
            r = client.post(path, json=body, headers=hdrs)
        return r.status_code, r.json()

    bridge = AegisMcpBridge(http_caller=test_caller)

    # 1. initialize & tools/list
    init_resp = bridge.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert init_resp["result"]["serverInfo"]["name"] == "aegis-dsh-gateway-mcp"
    list_resp = bridge.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
    tool_names = [t["name"] for t in list_resp["result"]["tools"]]
    assert tool_names == ["aegis_feel", "aegis_rule_request", "aegis_cmd_run"]

    # 2. aegis_feel & aegis_rule_request
    feel_resp = bridge.handle_message({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "aegis_feel", "arguments": {}}})
    assert feel_resp["result"]["isError"] is False
    rule_resp = bridge.handle_message({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "aegis_rule_request", "arguments": {"intent": "http"}}})
    assert rule_resp["result"]["isError"] is False

    # 3. aegis_cmd_run: >8 tokens MUST reject cleanly (never silently truncate!)
    over_resp = bridge.handle_message({
        "jsonrpc": "2.0", "id": 5, "method": "tools/call",
        "params": {"name": "aegis_cmd_run", "arguments": {"argv": ["git", "log", "-n", "1", "--oneline", "--stat", "--no-color", "--decorate", "HEAD"]}},
    })
    assert over_resp["result"]["isError"] is True
    over_payload = json.loads(over_resp["result"]["content"][0]["text"])
    assert over_payload["http_status"] == 400 and over_payload["code"] == "ARGV_EXCEEDS_MAX_SLOTS"

    # 4. aegis_cmd_run: trigger 403 block -> verify pointer returned -> self-heal with safe argv -> 200 OK!
    bad_resp = bridge.handle_message({"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "aegis_cmd_run", "arguments": {"argv": ["rm", "-rf", "dummy_target"]}}})
    assert bad_resp["result"]["isError"] is True
    bad_payload = json.loads(bad_resp["result"]["content"][0]["text"])
    assert bad_payload["http_status"] == 403 and bad_payload["penalty_applied"] is True

    py_bin = "python" if os.name == "nt" else "python3"
    ok_resp = bridge.handle_message({"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "aegis_cmd_run", "arguments": {"argv": [py_bin, "--version"]}}})
    assert ok_resp["result"]["isError"] is False
    ok_payload = json.loads(ok_resp["result"]["content"][0]["text"])
    assert ok_payload["http_status"] == 200 and ok_payload["ok"] is True


def test_claim_mcp_merge_backup_undo_and_corrupt_json_safety(tmp_path):
    import json
    from pathlib import Path
    from aegis_fastapi.claim_mcp import claim_mcp_clients

    # Prepare fake home with existing Cursor config (other server preserved) and corrupt Claude Code JSON
    fake_home = tmp_path / "home"
    cursor_dir = fake_home / ".cursor"
    cursor_dir.mkdir(parents=True)
    cursor_cfg = cursor_dir / "mcp.json"
    cursor_cfg.write_text(
        json.dumps({"mcpServers": {"other-tool": {"command": "/usr/bin/other", "args": []}}, "theme": "dark"}),
        encoding="utf-8",
    )
    corrupt_claude = fake_home / ".claude.json"
    corrupt_claude.write_text("{broken json!!!", encoding="utf-8")

    # 1. Dry-run does not modify disk & masks secret token
    dry = claim_mcp_clients(
        target="auto",
        dry_run=True,
        api_token="agk_super_secret_token_9876",
        home=fake_home,
        platform_name="darwin",
    )
    assert "9876" in dry["token_preview"] and "super_secret" not in json.dumps(dry)
    assert not (cursor_dir / "mcp.json.aegis.bak").exists()

    # 2. Real claim: merges cursor, creates .aegis.bak, skips corrupt claude-code without overwriting, skips uninstalled claude-desktop
    res = claim_mcp_clients(
        target="auto",
        api_token="agk_super_secret_token_9876",
        home=fake_home,
        platform_name="darwin",
    )
    assert res["ok"] is False  # corrupt claude-code reported as error without crashing cursor claim
    by_t = {r["target"]: r for r in res["results"]}
    assert by_t["cursor"]["status"] == "claimed"
    assert by_t["claude-code"]["status"] == "error_corrupt_json"
    assert by_t["claude-desktop"]["status"] == "skipped_not_installed"
    assert (cursor_dir / "mcp.json.aegis.bak").is_file()
    assert corrupt_claude.read_text(encoding="utf-8") == "{broken json!!!"  # untouched!

    merged = json.loads(cursor_cfg.read_text(encoding="utf-8"))
    assert "other-tool" in merged["mcpServers"] and merged["theme"] == "dark"
    aegis_entry = merged["mcpServers"]["aegis-dsh-gateway"]
    assert Path(aegis_entry["command"]).is_absolute()
    assert aegis_entry["args"] == ["-m", "aegis_fastapi.mcp_bridge"]
    assert "PYTHONPATH" in aegis_entry["env"]

    # 3. Undo removes ONLY aegis-dsh-gateway, preserving other-tool & theme
    undone = claim_mcp_clients(target="cursor", undo=True, home=fake_home, platform_name="darwin")
    assert undone["ok"] is True
    assert undone["results"][0]["status"] == "removed"
    after_undo = json.loads(cursor_cfg.read_text(encoding="utf-8"))
    assert "aegis-dsh-gateway" not in after_undo["mcpServers"]
    assert "other-tool" in after_undo["mcpServers"] and after_undo["theme"] == "dark"


def test_thinking_max_tokens_guardrail_and_ledger_truncated(monkeypatch, tmp_path):
    from aegis_fastapi.ledger import AegisLedger
    from aegis_fastapi.upstream_proxy import UpstreamProxyService

    # 1. Local profile: thinking enabled + max_tokens=4096 -> lifted to 8192 with explicit header
    monkeypatch.setenv("AEGIS_PROFILE", "local")
    monkeypatch.delenv("AEGIS_MIN_THINKING_MAX_TOKENS", raising=False)
    local_cfg = GatewaySettings.from_config("/nonexistent/ci.json")
    assert local_cfg.min_thinking_max_tokens == 8192
    proxy_local = UpstreamProxyService(local_cfg)
    fwd = {"model": "deepseek-flash", "thinking": {"type": "enabled"}, "max_tokens": 4096}
    hdrs: dict[str, str] = {}
    adj = proxy_local._apply_thinking_max_tokens_guard(fwd, hdrs)
    assert adj == "4096->8192"
    assert fwd["max_tokens"] == 8192
    assert hdrs["X-Aegis-Max-Tokens-Adjusted"] == "4096->8192"

    # 2. Cloud profile: default 0 -> NEVER alters tenant max_tokens
    monkeypatch.setenv("AEGIS_PROFILE", "cloud")
    cloud_cfg = GatewaySettings.from_config("/nonexistent/ci.json")
    assert cloud_cfg.min_thinking_max_tokens == 0
    proxy_cloud = UpstreamProxyService(cloud_cfg)
    fwd_c = {"model": "deepseek-flash", "thinking": {"type": "enabled"}, "max_tokens": 1024}
    hdrs_c: dict[str, str] = {}
    assert proxy_cloud._apply_thinking_max_tokens_guard(fwd_c, hdrs_c) == ""
    assert fwd_c["max_tokens"] == 1024
    assert "X-Aegis-Max-Tokens-Adjusted" not in hdrs_c

    # 3. Ledger tracks truncated=True -> summary().llm.truncated_count
    led = AegisLedger(mode="jsonl", ledger_dir=str(tmp_path / "trunc_ledger"))
    led.record_llm(tenant="local", provider="ds_official", model="deepseek-flash", prompt_tokens=500, completion_tokens=4096, cached_tokens=400, truncated=True)
    led.record_llm(tenant="local", provider="ds_official", model="deepseek-flash", prompt_tokens=500, completion_tokens=120, cached_tokens=450, truncated=False)
    assert led.flush() == 2
    s = led.summary(days=7)
    assert s["llm"]["requests"] == 2
    assert s["llm"]["truncated_count"] == 1


def test_doctor_reports_h2_installed_without_warning(monkeypatch):
    from aegis_fastapi.config import run_doctor

    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test-h2-doctor-99999999")
    rep = run_doctor(config_path="/nonexistent/ci.json")
    assert rep["ok"] is True
    assert rep["network"]["h2_installed"] is True
    assert not any("h2" in w for w in rep["warnings"])


def test_inherit_dsh_and_workbuddy_configs_and_claim_mcp(monkeypatch, tmp_path):
    import json
    from aegis_fastapi.claim_mcp import claim_mcp_clients
    from aegis_fastapi.config import discover_local_clients, inherit_deepseek_api_key

    fake_home = tmp_path / "home"
    (fake_home / ".dsh").mkdir(parents=True)
    (fake_home / ".workbuddy").mkdir(parents=True)
    (fake_home / ".workbuddy" / "models.json").write_text(
        json.dumps([{"provider": "deepseek", "baseURL": "https://api.deepseek.com/v1", "apiKey": "sk-wb-inherited-key-20270101"}]),
        encoding="utf-8",
    )

    for k in ("DEEPSEEK_API_KEY", "DS_OFFICIAL_KEY", "DS_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.chdir(tmp_path)  # no local .env

    clients = discover_local_clients(home=fake_home)
    assert "dsh" in clients and "workbuddy" in clients

    key, src = inherit_deepseek_api_key(home=fake_home)
    assert key == "sk-wb-inherited-key-20270101"
    assert "workbuddy" in src

    res = claim_mcp_clients(target="auto", dry_run=True, home=fake_home, platform_name="darwin")
    by_t = {r["target"]: r["status"] for r in res["results"]}
    assert by_t["dsh"] == "dry_run_would_claim"
    assert by_t["workbuddy"] == "dry_run_would_claim"
    assert by_t["cursor"] == "skipped_not_installed"











