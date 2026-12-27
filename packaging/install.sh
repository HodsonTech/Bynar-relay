#!/bin/sh
# Build Bynar Relay as a single runnable file and install it as `bynartui`
# into ~/.local/bin (or $PREFIX/bin if PREFIX is set). Works on macOS and Linux.
#
#   ./packaging/install.sh
#   bynartui                      # from any terminal
#
# The built file contains bynar_relay.py and needs only python3 on the system.
# Re-run this script after you update the code.

set -eu

REPO="$(cd "$(dirname "$0")/.." && pwd)"
SRC="$REPO/bynar_relay.py"
[ -f "$SRC" ] || { echo "bynar_relay.py not found in $REPO" >&2; exit 1; }

BIN_DIR="${PREFIX:-$HOME/.local}/bin"
TARGET="$BIN_DIR/bynartui"
STAGE="$(mktemp -d "${TMPDIR:-/tmp}/bynartui.XXXXXX")"
trap 'rm -rf "$STAGE"' EXIT

if ! python3 -c "import huggingface_hub" 2>/dev/null; then
    echo "bynartui needs huggingface_hub. Install it with: pip3 install huggingface_hub" >&2
    exit 1
fi

cp "$SRC" "$STAGE/bynar_relay.py"
python3 -m zipapp "$STAGE" \
    --main "bynar_relay:main" \
    --python "/usr/bin/env python3" \
    --output "$STAGE/bynartui.pyz"

mkdir -p "$BIN_DIR"
mv "$STAGE/bynartui.pyz" "$TARGET"
chmod +x "$TARGET"

echo "Installed: $TARGET"
case ":$PATH:" in
*":$BIN_DIR:"*) ;;
*) echo "Note: $BIN_DIR is not on your PATH. Add it to your shell profile." ;;
esac
echo "Run it with: bynartui"
