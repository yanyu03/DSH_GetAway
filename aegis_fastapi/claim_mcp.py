"""Zero-manual cross-platform MCP auto-claim for Cursor / Claude Code / Claude Desktop (v1.2.0-rc4).

Safely merges ONLY `mcpServers["aegis-dsh-gateway"]` using `Path(sys.executable).resolve()`
and `PYTHONPATH` pointing to the repository root, creating a one-time `.aegis.bak` backup
and skipping corrupted JSON files without overwriting.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any

from aegis_fastapi.config import mask_secret, safe_chmod_600

SERVER_KEY = "aegis-dsh-gateway"


def default_repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def detect_client_paths(home: Path | None = None, platform_name: str | None = None) -> dict[str, Path]:
    """Return canonical MCP config file paths for supported clients across macOS / Linux / Windows."""
    h = (home or Path.home()).expanduser().resolve()
    plat = (platform_name or sys.platform).lower()

    if plat.startswith("darwin"):
        claude_desktop = h / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
    elif plat.startswith("win"):
        appdata = os.environ.get("APPDATA")
        base_appdata = Path(appdata) if appdata else (h / "AppData" / "Roaming")
        claude_desktop = base_appdata / "Claude" / "claude_desktop_config.json"
    else:
        claude_desktop = h / ".config" / "Claude" / "claude_desktop_config.json"

    return {
        "dsh": h / ".dsh" / "mcp.json",
        "workbuddy": h / ".workbuddy" / "mcp.json",
        "cursor": h / ".cursor" / "mcp.json",
        "claude-code": h / ".claude.json",
        "claude-desktop": claude_desktop,
        "windsurf": h / ".codeium" / "windsurf" / "mcp_config.json",
    }


def build_mcp_entry(
    *,
    base_url: str = "http://127.0.0.1:8778",
    api_token: str = "",
    python_exe: str | None = None,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    exe = str(Path(python_exe or sys.executable).resolve())
    root = str((repo_root or default_repo_root()).resolve())
    env_map: dict[str, str] = {
        "AEGIS_BASE_URL": base_url.strip() or "http://127.0.0.1:8778",
        "PYTHONPATH": root,
    }
    if api_token.strip():
        env_map["AEGIS_API_TOKEN"] = api_token.strip()
    return {
        "command": exe,
        "args": ["-m", "aegis_fastapi.mcp_bridge"],
        "env": env_map,
    }


def _redacted_entry(entry: dict[str, Any]) -> dict[str, Any]:
    out = dict(entry)
    env_copy = dict(out.get("env") or {})
    if "AEGIS_API_TOKEN" in env_copy:
        env_copy["AEGIS_API_TOKEN"] = mask_secret(env_copy["AEGIS_API_TOKEN"])
    out["env"] = env_copy
    return out


def claim_single_target(
    name: str,
    cfg_path: Path,
    entry: dict[str, Any],
    *,
    explicit: bool = False,
    dry_run: bool = False,
    undo: bool = False,
) -> dict[str, Any]:
    parent_exists = cfg_path.parent.is_dir()
    file_exists = cfg_path.is_file()

    if not explicit and not parent_exists and not file_exists:
        return {"target": name, "path": str(cfg_path), "status": "skipped_not_installed"}

    # For claude-code (~/.claude.json), parent is home dir (always exists), so in auto mode only claim if ~/.claude.json or ~/.claude exists
    if name == "claude-code" and not explicit and not file_exists and not (cfg_path.parent / ".claude").is_dir():
        return {"target": name, "path": str(cfg_path), "status": "skipped_not_installed"}

    if undo:
        if not file_exists:
            return {"target": name, "path": str(cfg_path), "status": "skipped_missing"}
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("Root JSON is not an object")
        except Exception as e:
            return {"target": name, "path": str(cfg_path), "status": "error_corrupt_json", "error": str(e)[:120]}
        servers = data.get("mcpServers")
        if not isinstance(servers, dict) or SERVER_KEY not in servers:
            return {"target": name, "path": str(cfg_path), "status": "noop_not_present"}
        if dry_run:
            return {"target": name, "path": str(cfg_path), "status": "dry_run_would_remove", "key": SERVER_KEY}
        servers.pop(SERVER_KEY, None)
        cfg_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return {"target": name, "path": str(cfg_path), "status": "removed", "key": SERVER_KEY}

    # Claim / merge mode
    if file_exists:
        try:
            raw_txt = cfg_path.read_text(encoding="utf-8")
            data = json.loads(raw_txt) if raw_txt.strip() else {}
            if not isinstance(data, dict):
                raise ValueError("Root JSON is not an object")
        except Exception as e:
            return {"target": name, "path": str(cfg_path), "status": "error_corrupt_json", "error": str(e)[:120]}
    else:
        data = {}

    servers = data.get("mcpServers")
    if servers is None:
        servers = {}
        data["mcpServers"] = servers
    elif not isinstance(servers, dict):
        return {"target": name, "path": str(cfg_path), "status": "error_corrupt_json", "error": "mcpServers is not an object"}

    if dry_run:
        return {
            "target": name,
            "path": str(cfg_path),
            "status": "dry_run_would_claim",
            "entry": _redacted_entry(entry),
        }

    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    backup_path = Path(str(cfg_path) + ".aegis.bak")
    backed_up = False
    if file_exists and not backup_path.exists():
        shutil.copy2(cfg_path, backup_path)
        safe_chmod_600(backup_path)
        backed_up = True

    servers[SERVER_KEY] = entry
    cfg_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if "AEGIS_API_TOKEN" in (entry.get("env") or {}):
        safe_chmod_600(cfg_path)

    return {
        "target": name,
        "path": str(cfg_path),
        "status": "claimed",
        "backup": str(backup_path) if backed_up else ("existing" if backup_path.exists() else "none"),
        "entry": _redacted_entry(entry),
    }


def claim_mcp_clients(
    *,
    target: str = "auto",
    dry_run: bool = False,
    undo: bool = False,
    base_url: str = "",
    api_token: str | None = None,
    home: Path | None = None,
    platform_name: str | None = None,
    python_exe: str | None = None,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    paths = detect_client_paths(home=home, platform_name=platform_name)
    eff_url = (base_url or os.environ.get("AEGIS_BASE_URL") or "http://127.0.0.1:8778").strip()
    eff_tok = (api_token if api_token is not None else os.environ.get("AEGIS_API_TOKEN", "")).strip()
    entry = build_mcp_entry(base_url=eff_url, api_token=eff_tok, python_exe=python_exe, repo_root=repo_root)

    if target in ("auto", "all"):
        selected = list(paths.keys())
        explicit = False
    elif target in paths:
        selected = [target]
        explicit = True
    else:
        raise ValueError(f"Unknown target '{target}'. Choose from: auto, all, {', '.join(paths.keys())}")

    results = [
        claim_single_target(name, paths[name], entry, explicit=explicit, dry_run=dry_run, undo=undo)
        for name in selected
    ]
    has_err = any(r["status"].startswith("error_") for r in results)
    return {
        "ok": not has_err,
        "schema": "aegis.claim_mcp.v1",
        "action": "undo" if undo else ("dry_run" if dry_run else "claim"),
        "target": target,
        "base_url": eff_url,
        "token_preview": mask_secret(eff_tok),
        "results": results,
    }


def run_claim_mcp_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="claim_mcp.py",
        description="Zero-manual cross-platform MCP auto-claim for Cursor / Claude Code / Claude Desktop",
    )
    parser.add_argument("--target", default="auto", choices=["auto", "all", "dsh", "workbuddy", "cursor", "claude-code", "claude-desktop", "windsurf"])
    parser.add_argument("--dry-run", action="store_true", help="Preview changes without modifying files")
    parser.add_argument("--undo", action="store_true", help="Remove only the aegis-dsh-gateway MCP entry")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Output machine-readable JSON")
    parser.add_argument("--base-url", default="", help="Override AEGIS_BASE_URL (default http://127.0.0.1:8778)")
    args = parser.parse_args(argv)

    report = claim_mcp_clients(
        target=args.target,
        dry_run=bool(args.dry_run),
        undo=bool(args.undo),
        base_url=args.base_url,
    )
    if args.as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"[Aegis MCP Claim] action={report['action']} base_url={report['base_url']} token={report['token_preview']}")
        for r in report["results"]:
            extra = f" ({r['error']})" if r.get("error") else ""
            print(f"  - {r['target']:14s} [{r['status']}] {r['path']}{extra}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(run_claim_mcp_cli())
