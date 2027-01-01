#!/usr/bin/env sh
# Aegis DSH Gateway — AI-Friendly Non-Interactive One-Click CLI Installer (macOS / Linux)
#
# Standard (GitHub):
#   curl -fsSL https://raw.githubusercontent.com/yanyu03/DSH_GetAway/main/easy-to-play/one-click.sh | sh
# China Mainland PyPI mirror:
#   curl -fsSL https://raw.githubusercontent.com/yanyu03/DSH_GetAway/main/easy-to-play/one-click.sh | sh -s -- --cn
# Options:
#   --cn            Use Tsinghua PyPI mirror
#   --dir <path>    Install directory (default: ~/.aegis-gateway)
#   --port <port>   Gateway port (default: 8778)
#   --no-dsh        Skip DSH auto-claim even if ~/.dsh exists
#   --check-only    Install, self-test, and claim DSH without starting foreground server
set -eu

REPO_URL="${AEGIS_REPO_URL:-https://github.com/yanyu03/DSH_GetAway.git}"
INSTALL_DIR="${AEGIS_INSTALL_DIR:-$HOME/.aegis-gateway}"
PORT="${AEGIS_PORT:-8778}"
USE_CN=0
NO_DSH=0
CHECK_ONLY=1

while [ "$#" -gt 0 ]; do
  case "$1" in
    --cn) USE_CN=1 ;;
    --no-dsh) NO_DSH=1 ;;
    --start) CHECK_ONLY=0 ;;
    --check-only) CHECK_ONLY=1 ;;
    --dir) shift; INSTALL_DIR="$1" ;;
    --port) shift; PORT="$1" ;;
  esac
  shift
done

echo "=== Aegis DSH Gateway One-Click CLI Installer (macOS/Linux) ==="
command -v git >/dev/null 2>&1 || { echo "[ERROR] git is required." >&2; exit 1; }

if [ -d "$INSTALL_DIR/.git" ]; then
  echo "[1/4] Updating existing repo at $INSTALL_DIR ..."
  git -C "$INSTALL_DIR" pull --ff-only origin main || true
else
  echo "[1/4] Cloning $REPO_URL -> $INSTALL_DIR ..."
  git clone --depth 1 "$REPO_URL" "$INSTALL_DIR"
fi

echo "[2/4] Installing Python venv & running self-test ..."
if [ "$USE_CN" -eq 1 ]; then
  sh "$INSTALL_DIR/easy-to-play/install.sh" --cn --check-only
else
  sh "$INSTALL_DIR/easy-to-play/install.sh" --check-only
fi

DSH_CLAIMED="false"
DSH_HOME_DIR="${DSH_HOME:-$HOME/.dsh}"
if [ "$NO_DSH" -eq 0 ] && [ -f "$DSH_HOME_DIR/profiles/desktop/cordis.patch.yml" ]; then
  echo "[3/4] Detected DSH desktop profile -> running idempotent auto-claim & lifecycle hook ..."
  "$INSTALL_DIR/.venv-easy/bin/python" "$INSTALL_DIR/easy-to-play/claim_dsh.py" --port "$PORT"
  DSH_CLAIMED="true"
else
  echo "[3/4] DSH desktop profile not found (or --no-dsh); skipped DSH auto-claim."
fi

echo "[4/4] Done. Tip: run '$INSTALL_DIR/.venv-easy/bin/python $INSTALL_DIR/easy-to-play/claim_mcp.py --dry-run' to auto-wire Cursor/Claude MCP."
printf '{"ok":true,"install_dir":"%s","port":%s,"dsh_claimed":%s,"dashboard_url":"http://127.0.0.1:%s/ui","health_url":"http://127.0.0.1:%s/health","claim_mcp_cmd":"%s/.venv-easy/bin/python %s/easy-to-play/claim_mcp.py"}\n' \
  "$INSTALL_DIR" "$PORT" "$DSH_CLAIMED" "$PORT" "$PORT" "$INSTALL_DIR" "$INSTALL_DIR"

if [ "$CHECK_ONLY" -eq 0 ]; then
  exec env PYTHONPATH="$INSTALL_DIR" AEGIS_HOST=127.0.0.1 AEGIS_PORT="$PORT" AEGIS_SSE_PACE_MS=14 \
    "$INSTALL_DIR/.venv-easy/bin/python" -m uvicorn aegis_fastapi.app:app --host 127.0.0.1 --port "$PORT"
fi
