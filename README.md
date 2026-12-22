# Aegis DSH Gateway

A lightweight, local-first LLM governance, observability, and multi-provider outpost gateway designed for DeepSeek / OpenAI-compatible coding agents.

## Why Aegis DSH Gateway?

Without touching upstream provider weights or server configs, local governance + lean presets unlock massive gains in flow, stability, and cost efficiency:

- **KV-Cache Shield (`GW-MACRO v2`)**: Protects `>32K` long-context KV Cache from accidental mode toggles, achieving **97%–98% cache hit rates**.
- **No-Draft Positive Signaling**: Detects `draft_in_thought` / reasoning bloat (`out >= 6000` or `reasoning >= 4500`) and appends a zero-cache-bust tail signal on tool results, reducing in-thought code drafting to near zero.
- **Default Read-Only & Task-Scoped Policy**: Every tool and endpoint defaults to `read_only=true`; rules and tool schemas are dynamically allocated per task (`POST /api/v1/agent/policy`).
- **Encrypted Root Watchdog (`gw_watchdog.py`)**: Enforces `WD-E101..WD-E403` guardrails before tool execution with structured self-correction JSON and a public manual (`docs/WD_MANUAL.md`).
- **Hot-Reloadable Presets (`presets/*.md`)**: Zero-restart prompt iteration (`anty`, `standard`, `chat`, `cordis`, `raw`). In real engineering sessions, switching from bloated 10K presets to lean `anty` reduced average thinking length by **-60.6%**, peak thinking by **-76.9%**, and self-doubt loops by **-63.4%**.
- **Dual-Provider Parallel Outposts**: Dispatch independent upstream providers (`cloud` + `comd`) concurrently (`POST /api/v1/agent/outpost`) for fast cross-verified reconnaissance.
- **Structured Telemetry & Session Dissection**: Built-in companion watchdog heartbeats (`RESEARCH_DIGEST.md`), local JSONL session recording with pathology tagging, and read-only `.zip`/`.jsonl`/`.zstd` dissection.

## Project Structure

```text
aegis-dsh-gateway/
├── config.py                  # Unified env config & OpenAPI 3.0.3 schema
├── gateway/
│   ├── server.py              # Standardized HTTP gateway server
│   ├── macro_controller.py    # GW-MACRO v2 (KV-Cache shield, no-draft signal, spill)
│   ├── gw_watchdog.py         # Encrypted watchdog & WD-E* enforcement
│   ├── auto_relief.py         # 3-tier forward pressure relief (250K/320K/460K)
│   ├── gw_tools.py            # Controlled tools, task policy, Xcode dispatch, dual outpost
│   ├── dsh_telemetry.py       # Companion watchdog registry & Markdown digest serializer
│   └── session_recorder.py    # Local session recorder & read-only dissector
├── presets/                   # Hot-reloaded prompts (anty, standard, chat, cordis, raw)
├── docs/                      # Watchdog manual, Xcode norm, telemetry charter
├── tests/                     # Offline unit tests & secret/PII leak gate
├── API.md                     # Standardized REST API specification
└── .env.example               # Environment configuration template
```

## Quick Start

```bash
cp .env.example .env
# Edit .env with your own upstream API keys

# Run offline self-tests & secret-leak check
python3 tests/test_gateway_std.py

# Start the gateway
python3 gateway/server.py
```

See [API.md](API.md) for the complete standardized endpoint reference and `GET /api/v1/openapi.json` for the machine-readable schema.

## License

MIT
