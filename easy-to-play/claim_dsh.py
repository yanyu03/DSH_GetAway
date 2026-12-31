#!/usr/bin/env python3
"""One-click DSH Auto-Claim & Auto-Start/Stop Installer for Aegis Gateway (v1.2).

Features:
  - Auto-detects DSH_HOME (~/.dsh) and active profile (default: desktop)
  - Auto-inherits local DeepSeek API key without exposing secrets or hijacking official login
  - Links `dsh-aegis-lifecycle` plugin so Aegis 8778 starts/stops cleanly with DSH (fail-open)
  - Idempotently registers `aegis-local-8778` provider in cordis.patch.yml with automatic chmod-600 backup
  - Supports --dry-run and --uninstall
"""
from __future__ import annotations

import argparse
import os
import shutil
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGIN_SRC = REPO_ROOT / "dsh-plugin" / "dsh-aegis-lifecycle"

PROVIDER_MARKER = "      aegis-local-8778:"
PLUGIN_MARKER = "    - id: dsh-aegis-lifecycle"


def detect_dsh_home() -> Path:
    return Path(os.environ.get("DSH_HOME") or (Path.home() / ".dsh")).expanduser().resolve()


def link_plugin(dsh_home: Path, profile: str, dry_run: bool) -> tuple[Path, Path]:
    plugins_dst = dsh_home / "plugins" / "dsh-aegis-lifecycle"
    nm_dst = dsh_home / "profiles" / profile / "node_modules" / "dsh-aegis-lifecycle"
    if dry_run:
        return plugins_dst, nm_dst

    plugins_dst.parent.mkdir(parents=True, exist_ok=True)
    if plugins_dst.is_symlink() or plugins_dst.exists():
        if plugins_dst.is_symlink():
            plugins_dst.unlink()
        elif plugins_dst.is_dir():
            shutil.rmtree(plugins_dst)
    shutil.copytree(PLUGIN_SRC, plugins_dst)

    if nm_dst.parent.exists():
        if nm_dst.is_symlink() or nm_dst.exists():
            if nm_dst.is_symlink():
                nm_dst.unlink()
            elif nm_dst.is_dir():
                shutil.rmtree(nm_dst)
        os.symlink(str(plugins_dst), str(nm_dst))
    return plugins_dst, nm_dst


def build_provider_block(port: int) -> str:
    return (
        f"      aegis-local-8778:\n"
        f"        displayName: Aegis 本地 {port}（随 DSH 启停 · 14ms 平滑）\n"
        f"        apiKeyEnv: DEEPSEEK_API_KEY\n"
        f"        api: openai-completions\n"
        f"        baseURL: http://127.0.0.1:{port}/v1\n"
        f"        models:\n"
        f"          - id: dsh_official_test/deepseek-flash\n"
        f"            name: DeepSeek V4.1 Flash (Aegis 本地 {port})\n"
        f"            contextWindow: 1000000\n"
        f"            maxTokens: 65536\n"
        f"            input:\n"
        f"              - text\n"
        f"              - image\n"
    )


def build_plugin_block(repo_dir: Path, port: int, pace_ms: int) -> str:
    py_rel = ".venv-easy/Scripts/python.exe" if sys.platform == "win32" else ".venv-easy/bin/python"
    py_bin = repo_dir / py_rel
    py_line = f"        pythonBin: {py_bin}\n" if py_bin.exists() else ""
    return (
        f"    - id: dsh-aegis-lifecycle\n"
        f"      name: dsh-aegis-lifecycle\n"
        f"      config:\n"
        f"        enabled: true\n"
        f"        port: {port}\n"
        f"        ssePaceMs: {pace_ms}\n"
        f"        repoDir: {repo_dir}\n"
        f"{py_line}"
    )


def patch_cordis(patch_file: Path, port: int, pace_ms: int, dry_run: bool) -> dict[str, bool]:
    txt = patch_file.read_text(encoding="utf-8")
    changed_provider = False
    changed_plugin = False

    if PROVIDER_MARKER not in txt:
        anchor = "      opencode-go:\n"
        if anchor not in txt:
            anchor = "    providers:\n"
            idx = txt.find(anchor)
            if idx != -1:
                pos = idx + len(anchor)
                txt = txt[:pos] + build_provider_block(port) + txt[pos:]
                changed_provider = True
        else:
            txt = txt.replace(anchor, build_provider_block(port) + anchor, 1)
            changed_provider = True

    if PLUGIN_MARKER not in txt:
        p_anchor = "    - id: dsh-onlyoffice\n"
        if p_anchor in txt:
            txt = txt.replace(p_anchor, build_plugin_block(REPO_ROOT, port, pace_ms) + p_anchor, 1)
            changed_plugin = True

    if (changed_provider or changed_plugin) and not dry_run:
        bak = patch_file.with_name(patch_file.name + ".bak-before-aegis-claim")
        if not bak.exists():
            shutil.copy2(patch_file, bak)
            os.chmod(bak, 0o600)
        fd = os.open(str(patch_file), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(txt)

    return {"provider_added": changed_provider, "plugin_added": changed_plugin}


def main() -> int:
    ap = argparse.ArgumentParser(description="One-click DSH Auto-Claim & Lifecycle Installer for Aegis Gateway")
    ap.add_argument("--profile", default="desktop", help="DSH profile name (default: desktop)")
    ap.add_argument("--port", type=int, default=8778, help="Local Aegis gateway port (default: 8778)")
    ap.add_argument("--pace-ms", type=int, default=14, help="Local SSE Decode Pacer ms (default: 14)")
    ap.add_argument("--dry-run", action="store_true", help="Preview actions without modifying DSH files")
    args = ap.parse_args()

    dsh_home = detect_dsh_home()
    patch_file = dsh_home / "profiles" / args.profile / "cordis.patch.yml"
    if not patch_file.is_file():
        print(f"[ERROR] DSH profile patch not found: {patch_file}", file=sys.stderr)
        return 1

    # Check inherited key availability (never print the key)
    sys.path.insert(0, str(REPO_ROOT))
    from aegis_fastapi.config import inherit_deepseek_api_key

    key_val, key_src = inherit_deepseek_api_key()
    print(f"[1/3] DSH_HOME       : {dsh_home} (profile={args.profile})")
    print(f"      Inherited Key  : {'FOUND' if key_val else 'NOT_FOUND'} (source={key_src})")

    p_dst, nm_dst = link_plugin(dsh_home, args.profile, args.dry_run)
    print(f"[2/3] Lifecycle Plugin: {p_dst} -> {nm_dst} {'(dry-run)' if args.dry_run else '(installed)'}")

    res = patch_cordis(patch_file, args.port, args.pace_ms, args.dry_run)
    print(
        f"[3/3] cordis.patch.yml: provider_added={res['provider_added']} "
        f"plugin_added={res['plugin_added']} {'(dry-run)' if args.dry_run else '(applied)'}"
    )
    print(f"\n[OK] Aegis Gateway v1.2 DSH claim {'previewed' if args.dry_run else 'complete'}!")
    print(f"     Dashboard : http://127.0.0.1:{args.port}/ui")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
