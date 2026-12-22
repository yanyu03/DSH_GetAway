#!/bin/sh
# Safe idempotent installer & rollback tool for DSH Anty Purified Presets.
set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
PATCH_SRC="$SCRIPT_DIR/cordis.anty-purify.patch.yml"
TARGET="${DSH_PATCH_FILE:-$HOME/.dsh/profiles/desktop/cordis.patch.yml}"
MODE="${1:---dry-run}"

if [ ! -f "$PATCH_SRC" ]; then
  echo "ERROR: missing patch template: $PATCH_SRC" >&2
  exit 2
fi

case "$MODE" in
  --dry-run)
    echo "[DRY-RUN] source : $PATCH_SRC ($(wc -l < "$PATCH_SRC" | tr -d ' ') lines)"
    echo "[DRY-RUN] target : $TARGET (exists=$(test -f "$TARGET" && echo yes || echo no))"
    if [ -f "$TARGET" ] && grep -q '# anty-purify-presets:begin' "$TARGET"; then
      echo "[DRY-RUN] status : already installed (re-apply will cleanly replace block)"
    else
      echo "[DRY-RUN] status : ready to append block after automatic timestamp backup"
    fi
    ;;

  --apply)
    if [ ! -f "$TARGET" ]; then
      echo "ERROR: target DSH patch file not found: $TARGET" >&2
      echo "Hint: set DSH_PATCH_FILE=/path/to/cordis.patch.yml" >&2
      exit 2
    fi
    TS=$(date '+%Y%m%d-%H%M%S')
    BAK="${TARGET}.bak-anty-${TS}"
    cp -p "$TARGET" "$BAK"
    echo "[BACKUP] $BAK"

    python3 - "$TARGET" "$PATCH_SRC" <<'PY'
import pathlib, re, sys
target = pathlib.Path(sys.argv[1])
patch = pathlib.Path(sys.argv[2]).read_text(encoding="utf-8").strip()
orig = target.read_text(encoding="utf-8")
pat = re.compile(r"\n?# anty-purify-presets:begin.*?# anty-purify-presets:end\n?", re.S)
cleaned = pat.sub("\n", orig).rstrip()
new_txt = cleaned + "\n\n" + patch + "\n"
target.write_text(new_txt, encoding="utf-8")
print(f"[APPLIED] updated {target} ({len(new_txt)} chars)")
PY
    echo "[DONE] Existing DSH sessions are unaffected; open a new session to select Anty / purified presets."
    ;;

  --rollback)
    LATEST_BAK=$(ls -t "${TARGET}.bak-anty-"* 2>/dev/null | head -n 1 || true)
    if [ -z "$LATEST_BAK" ] || [ ! -f "$LATEST_BAK" ]; then
      echo "ERROR: no backup found matching ${TARGET}.bak-anty-*" >&2
      exit 3
    fi
    cp -p "$LATEST_BAK" "$TARGET"
    echo "[ROLLBACK] restored $TARGET from $LATEST_BAK"
    ;;

  *)
    echo "Usage: sh $0 [--dry-run | --apply | --rollback]" >&2
    exit 1
    ;;
esac
