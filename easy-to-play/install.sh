#!/usr/bin/env sh
# Aegis Gateway EasyToPlay One-Click Installer (macOS / Linux)
# Usage:
#   sh easy-to-play/install.sh              # Install, self-test, and start on 127.0.0.1:8799
#   sh easy-to-play/install.sh --cn         # Use Tsinghua PyPI mirror (China mainland)
#   sh easy-to-play/install.sh --check-only # Install & run self-test without starting server
set -eu

SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
REPO_ROOT="$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)"
cd "$REPO_ROOT"

USE_CN=0
CHECK_ONLY=0
for arg in "$@"; do
  case "$arg" in
    --cn) USE_CN=1 ;;
    --check-only) CHECK_ONLY=1 ;;
  esac
done

PY_BIN=""
for cand in python3 python; do
  if command -v "$cand" >/dev/null 2>&1; then
    PY_BIN="$(command -v "$cand")"
    break
  fi
done
if [ -z "$PY_BIN" ]; then
  echo "[ERROR] Python 3.10+ not found. Please install Python 3 first." >&2
  exit 1
fi

echo "[1/5] Using Python: $($PY_BIN --version)"
VENV_DIR="$REPO_ROOT/.venv-easy"
if [ ! -d "$VENV_DIR" ]; then
  if ! "$PY_BIN" -c "import ensurepip" >/dev/null 2>&1; then
    echo "[ERROR] Python venv/ensurepip module is missing." >&2
    echo "        On Ubuntu/Debian, run: sudo apt-get update && sudo apt-get install -y python3-venv" >&2
    exit 1
  fi
  echo "[2/5] Creating virtual environment at $VENV_DIR ..."
  "$PY_BIN" -m venv "$VENV_DIR"
else
  echo "[2/5] Reusing existing virtual environment at $VENV_DIR"
fi

PIP_BIN="$VENV_DIR/bin/pip"
VENV_PY="$VENV_DIR/bin/python"
if [ "$USE_CN" -eq 1 ]; then
  echo "[3/5] Installing EasyToPlay dependencies via Tsinghua PyPI mirror ..."
  "$PIP_BIN" install -q -i https://pypi.tuna.tsinghua.edu.cn/simple -r "$REPO_ROOT/requirements-easy.txt"
else
  echo "[3/5] Installing EasyToPlay dependencies ..."
  "$PIP_BIN" install -q -r "$REPO_ROOT/requirements-easy.txt"
fi

if [ ! -f "$REPO_ROOT/.env" ] && [ -f "$REPO_ROOT/.env.example" ]; then
  cp "$REPO_ROOT/.env.example" "$REPO_ROOT/.env"
  echo "[4/5] Created .env from .env.example (edit .env if you add cloud API keys)"
else
  echo "[4/5] .env ready"
fi

echo "[5/5] Running serialized command-frame & PostLifeSpan self-test ..."
PYTHONPATH="$REPO_ROOT" "$VENV_PY" -m pytest -q "$REPO_ROOT/tests/test_aegis_fastapi.py"

if [ "$CHECK_ONLY" -eq 1 ]; then
  echo "[OK] EasyToPlay self-test passed (--check-only mode)."
  exit 0
fi

HOST="${AEGIS_HOST:-127.0.0.1}"
PORT="${AEGIS_PORT:-8799}"
echo ""
echo "=== Aegis EasyToPlay Gateway v1.0.0-beta Ready ==="
echo "  Health      : http://$HOST:$PORT/health"
echo "  RuntimeFeel : http://$HOST:$PORT/gw/feel"
echo "  Cmd Status  : http://$HOST:$PORT/gw/cmd/status"
echo "  Demo Script : $VENV_PY easy-to-play/demo_cmd_frame.py"
echo ""
exec "$VENV_PY" -m uvicorn aegis_fastapi.app:app --host "$HOST" --port "$PORT"
