#!/usr/bin/env sh
# Copy the Anki add-on into an Anki data folder (keeps your add-on settings).
#   scripts/install_addon.sh                      -> every folder found below
#   scripts/install_addon.sh ~/path/to/folder -> just that one (an Anki data or "-b" base folder)
set -e
SRC="$(cd "$(dirname "$0")/.." && pwd)/addon/ankiscribe"
if [ $# -eq 0 ]; then
  for d in "${XDG_DATA_HOME:-$HOME/.local/share}/Anki2" "$HOME/Library/Application Support/Anki2" \
           "$HOME/.var/app/net.ankiweb.Anki/data/Anki2" "$HOME"/.anki_data/*; do
    if [ -d "$d/addons21" ]; then set -- "$@" "$d"; fi
  done
fi
[ $# -gt 0 ] || { echo "No Anki data folder found; pass one as an argument." >&2; exit 1; }
for base in "$@"; do
  dest="$base/addons21/ankiscribe"
  mkdir -p "$dest"
  for f in "$SRC"/*; do
    case "$(basename "$f")" in __pycache__|meta.json) continue;; esac
    cp -R "$f" "$dest/"
  done
  echo "Installed into $dest"
done
echo "Restart Anki to load it."
