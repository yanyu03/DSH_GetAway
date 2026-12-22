# Aegis DSH Gateway — Standardized API Specification (v1)

Base URL: `http://127.0.0.1:8799` (configurable via `AEGIS_GW_HOST` / `AEGIS_GW_PORT`)

## Conventions

- **Default Read-Only**: All agent and dispatch endpoints operate with `allow_write=false` unless explicitly authorized in the request body.
- **Standard JSON Response**:
  - Success: `{"ok": true, ...}` (HTTP `200`)
  - Denial / Boundary Violation: `{"ok": false, "exit_code": 403, "error": "..."}` (HTTP `403`)
  - Validation Error: `{"ok": false, "error": "..."}` (HTTP `400`)
- **Versioning & Backward Compatibility**: Every management endpoint is exposed under the canonical `/api/v1/*` namespace while maintaining backward-compatible aliases (`/gw-agent/*`, `/telemetry/*`, `/macro/*`, `/pressure/*`).
- **Machine-Readable Contract**: `GET /api/v1/openapi.json`

---

## 1. Core Proxy & Governance

| Method | Canonical Path | Legacy Alias | Description |
|---|---|---|---|
| `GET` | `/health` | — | Gateway liveness, upstream warmup status, daily spend |
| `POST` | `/v1/chat/completions` | — | OpenAI-compatible governed proxy (`X-Session-Id`, `X-Gw-No-Macro`) |
| `GET` | `/api/v1/macro/status` | `/macro/status` | `GW-MACRO v2` session state (`W`, `defibs`, `draft_signals`, `spills`) |
| `GET` | `/api/v1/pressure` | `/pressure` | Forward pressure relief state (250K / 320K / 460K / 500K) |
| `POST` | `/api/v1/pressure/checkpoint` | `/pressure/checkpoint` | Trigger 4-pillar handoff `CHECKPOINT.md` |

## 2. Controlled Agent, Presets & Xcode Dispatch

| Method | Canonical Path | Legacy Alias | Description |
|---|---|---|---|
| `GET` | `/api/v1/agent/tools` | `/gw-agent/tools` | List registered controlled local tools & schemas |
| `GET` | `/api/v1/agent/presets` | `/gw-agent/presets` | List hot-reloaded prompt presets (`presets/*.md`) |
| `POST` | `/api/v1/agent/policy` | `/gw-agent/policy` | Preview task-scoped rules & tool subset allocation |
| `GET` | `/api/v1/agent/watchdog` | `/gw-agent/watchdog` | Encrypted watchdog stats & `WD-E*` code catalog |
| `GET` | `/api/v1/agent/compass` | `/gw-agent/compass` | Cached host environment compass (disk/net/proxy) |
| `GET` | `/api/v1/agent/xcode` | `/gw-agent/xcode` | Probe Xcode/Metal/Swift/SDK availability |
| `POST` | `/api/v1/agent/xcode` | `/gw-agent/xcode` | Controlled Xcode/Metal/Swift action (read-only unless `allow_write=true`) |
| `POST` | `/api/v1/agent/run` | `/gw-agent/run` | Execute governed single-agent tool loop |
| `POST` | `/api/v1/agent/outpost` | `/gw-agent/outpost` | Dispatch dual-provider (`cloud` + `comd`) parallel outposts |

## 3. Telemetry, Watchdogs & Session Dissection

| Method | Canonical Path | Legacy Alias | Description |
|---|---|---|---|
| `POST` | `/api/v1/telemetry/register` | `/telemetry/register` | Register a read-only companion watchdog |
| `POST` | `/api/v1/telemetry/heartbeat` | `/telemetry/heartbeat` | Push heartbeat metrics; auto-redacts secrets & updates `RESEARCH_DIGEST.md` |
| `GET` | `/api/v1/telemetry/status` | `/telemetry/status` | List registered watchdogs and liveness (`ALIVE`/`STALE`) |
| `GET` | `/api/v1/telemetry/digest` | `/telemetry/digest` | Fetch serialized Markdown digest (`?format=json` for JSON) |
| `GET` | `/api/v1/telemetry/sessions` | `/telemetry/sessions` | List gateway-recorded local session traces & pathology counts |
| `POST` | `/api/v1/telemetry/dissect` | `/telemetry/dissect` | Read-only dissection of `.zip`/`.jsonl`/`.zstd` session files |
| `POST` | `/api/v1/telemetry/session-report` | `/telemetry/session-report` | Self-report a session with dual-view Markdown archival |
| `GET` | `/api/v1/telemetry/reports` | `/telemetry/reports` | List archived reports (`?latest=1` returns raw Markdown) |
