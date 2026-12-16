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

install -d "$HERMES_HOME/desktop-plugins"
# The folder itself is the symlink: the Webapp's plugin door follows a linked
# plugin FOLDER (like Electron's readDir) but refuses a plugin.js that is
# itself a final symlink (an entry link could name any file on the host).
if [[ -L "$DEST_DIR" ]]; then
  rm -f "$DEST_DIR"                       # replace an older link of ours
elif [[ -d "$DEST_DIR" ]]; then
  # A real folder of ours holds only the old file-level link; anything else
  # the user put there is theirs — say so and stop.
  if [[ -z "$(ls -A "$DEST_DIR" | grep -v '^plugin\.js$')" ]]; then
    rm -rf "$DEST_DIR"
  else
    echo "$DEST_DIR is a user folder; clear it (or point HERMES_HOME elsewhere) and rerun." >&2
    exit 1
  fi
fi
ln -s "$REPO/hermes_plugin" "$DEST_DIR"

echo "==> $DEST_DIR/plugin.js -> $(readlink -f "$DEST_DIR/plugin.js")"
echo "==> verify: ls -l $DEST_DIR/plugin.js   (must show the repo path)"
echo "The desktop app picks it up within seconds; fallback ⌘K -> Reload desktop plugins."
echo "First enable check: Settings -> Plugins (or Capabilities -> Plugins) -> GlAIss."
