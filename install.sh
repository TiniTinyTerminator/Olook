#!/usr/bin/env bash
# Install Olook into the running Omarchy shell from a checkout.
#
#   ./install.sh          copy this checkout into ~/.config/omarchy/plugins
#   ./install.sh --link   symlink it instead (see the note below)
#   ./install.sh --uninstall
#
# Most people want `omarchy plugin add https://github.com/TiniTinyTerminator/Olook.git`
# instead, and then Settings > General > Finish setup. This script is for
# working on Olook itself.
#
# Copy is the default so the shell can watch the installed plugin. For a
# linked checkout, use `omarchy-shell shell reloadPlugins` after editing.
set -euo pipefail

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PLUGIN_ID="ttt.olook"
PLUGIN_DIR="$HOME/.config/omarchy/plugins/$PLUGIN_ID"
BIN_DIR="$HOME/.local/bin"
MODE="copy"

for arg in "$@"; do
  case "$arg" in
    --copy) MODE="copy" ;;
    --link) MODE="link" ;;
    --uninstall) MODE="uninstall" ;;
    *) echo "Unknown option: $arg" >&2; exit 1 ;;
  esac
done

refresh_plugins() {
  if command -v omarchy-shell >/dev/null 2>&1; then
    omarchy-shell shell "$1" >/dev/null 2>&1 || true
  fi
}

if [[ "$MODE" == "uninstall" ]]; then
  if [[ -x "$PLUGIN_DIR/bin/olook" ]]; then
    "$PLUGIN_DIR/bin/olook" finish-setup --remove >/dev/null 2>&1 || true
  fi
  rm -rf "$PLUGIN_DIR"
  refresh_plugins rescanPlugins
  echo "Olook removed. Mail cache and accounts were left alone:"
  echo "  ~/.config/olook  ~/.local/state/olook"
  if grep -qs "argcshim.so" "$HOME/.config/hypr/hyprland.lua"; then
    echo
    echo "Also drop the LD_PRELOAD line from ~/.config/hypr/hyprland.lua:"
    echo "  it names a file that is now gone, and the dynamic linker will"
    echo "  complain about it in every process you start."
  fi
  exit 0
fi

refresh=rescanPlugins
if [[ -f "$PLUGIN_DIR/manifest.json" ]]; then
  refresh=reloadPlugins
fi

mkdir -p "$(dirname "$PLUGIN_DIR")"
rm -rf "$PLUGIN_DIR"

if [[ "$MODE" == "link" ]]; then
  ln -sfn "$SRC" "$PLUGIN_DIR"
  echo "Linked $SRC -> $PLUGIN_DIR"
else
  mkdir -p "$PLUGIN_DIR"
  cp -r "$SRC/manifest.json" "$SRC/ui" "$SRC/bin" "$SRC/lib" "$SRC/assets" "$PLUGIN_DIR/"
  echo "Copied Olook into $PLUGIN_DIR"
fi

# The command on the PATH, the HTML renderer and the mailto: handler: the same
# steps Settings offers to someone who installed with omarchy plugin add.
"$PLUGIN_DIR/bin/olook" finish-setup --text || true

refresh_plugins "$refresh"

if command -v omarchy >/dev/null 2>&1 && command -v jq >/dev/null 2>&1; then
  # Registration finishes asynchronously after a rescan or reload.
  enabled=""
  for ((attempt = 0; attempt < 20; attempt++)); do
    if plugins=$(omarchy plugin list --json 2>/dev/null); then
      enabled=$(jq -r --arg id "$PLUGIN_ID" '.[] | select(.id == $id) | .enabled' <<<"$plugins" 2>/dev/null) || enabled=""
      [[ -n "$enabled" ]] && break
    else
      break
    fi
    sleep 0.1
  done
  if [[ "$enabled" == true ]]; then
    echo "Olook is already enabled in the bar."
  else
    omarchy plugin enable "$PLUGIN_ID" --section right >/dev/null 2>&1 \
      && echo "Added Olook to the bar." \
      || echo "Could not add the bar widget automatically. Run: omarchy plugin enable $PLUGIN_ID --section right"
  fi
fi

case ":$PATH:" in
  *":$BIN_DIR:"*) ;;
  *) echo "Note: $BIN_DIR is not on your PATH; add it to run 'olook' from a terminal." ;;
esac

echo
echo "The clock-and-calendar widget is its own plugin:"
echo "  omarchy plugin add https://github.com/TiniTinyTerminator/Olook-calendar.git"
echo
echo "Next: olook setup    (add Gmail, Outlook.com, Microsoft 365, or any IMAP account)"
echo "      Super+M        (once you add the keybinding — see README)"
