#!/usr/bin/env bash
# Start Aurora (after ./install.sh).
set -euo pipefail
root=$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
node_bin="${XDG_DATA_HOME:-$HOME/.local/share}/aurora/node/bin"
[[ -d $node_bin ]] && PATH="$node_bin:$PATH"
[[ -x $root/electron/node_modules/electron/dist/electron ]] || { echo "Run ./install.sh first." >&2; exit 1; }
cd "$root/electron"
exec npm start
