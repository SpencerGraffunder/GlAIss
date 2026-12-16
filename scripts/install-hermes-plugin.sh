#!/usr/bin/env bash
# Install/refresh the GlAIss Hermes plugin (desktop + webapp UI).
#
# Symlinks hermes_plugin/plugin.js into the Hermes desktop plugin folder so
# the desktop app hot-reloads the plugin on every save in the repo (no
# reinstall step after editing). No sudo; nothing on mpu's services is
# touched. The app watches the folder and loads the plugin within seconds;
# fallback: ⌘K -> "Reload desktop plugins" in the desktop app.
#
#   scripts/install-hermes-plugin.sh            # default profile
#   HERMES_HOME=~/.hermes/profiles/x scripts/install-hermes-plugin.sh
#
# Uninstall: delete the folder this script prints.
set -euo pipefail

REPO="${REPO:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
HERMES_HOME="${HERMES_HOME:-$HOME/.hermes}"
DEST_DIR="$HERMES_HOME/desktop-plugins/glaiss"

if [[ ! -f "$REPO/hermes_plugin/plugin.js" ]]; then
  echo "not found: $REPO/hermes_plugin/plugin.js" >&2
  exit 1
fi

install -d "$DEST_DIR"
# -n: never follow an existing directory symlink; -f: replace an old plain
# copy with the symlink.
ln -sfn "$REPO/hermes_plugin/plugin.js" "$DEST_DIR/plugin.js"

echo "==> $DEST_DIR/plugin.js -> $(readlink -f "$DEST_DIR/plugin.js")"
echo "==> verify: ls -l $DEST_DIR/plugin.js   (must show the repo path)"
echo "The desktop app picks it up within seconds; fallback ⌘K -> Reload desktop plugins."
echo "First enable check: Settings -> Plugins (or Capabilities -> Plugins) -> GlAIss."
