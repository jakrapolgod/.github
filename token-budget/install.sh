#!/usr/bin/env bash
# Install token-budget into ~/.claude/skills and register statusLine + hooks.
# Usage: ./install.sh            install / update
#        ./install.sh uninstall  remove hooks + statusLine, restore model
set -euo pipefail

SRC="$(cd "$(dirname "$0")" && pwd)"
DEST="$HOME/.claude/skills/token-budget"

if [[ "${1:-}" == "uninstall" ]]; then
  python3 "$DEST/scripts/budget.py" uninstall
  echo "ลบโฟลเดอร์ skill ได้ด้วย: rm -rf \"$DEST\""
  exit 0
fi

python3 -c 'import sys; sys.exit(sys.version_info < (3, 9))' \
  || { echo "ต้องใช้ Python 3.9 ขึ้นไป"; exit 1; }

mkdir -p "$DEST/scripts"
cp "$SRC/SKILL.md" "$DEST/"
cp "$SRC/scripts/budget.py" "$DEST/scripts/"
# Keep the user's config (and its chain_statusline) on update.
[[ -f "$DEST/config.json" ]] || cp "$SRC/config.json" "$DEST/"
chmod +x "$DEST/scripts/budget.py"

python3 "$DEST/scripts/budget.py" install
