#!/usr/bin/env python3
"""Thin CLI entrypoint for zero-manual MCP auto-claim (delegates to aegis_fastapi.claim_mcp)."""
from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from aegis_fastapi.claim_mcp import run_claim_mcp_cli  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(run_claim_mcp_cli())
