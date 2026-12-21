#!/usr/bin/env bash
set -euo pipefail

script_dir=$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
electron_dir=$(CDPATH= cd -- "$script_dir/.." && pwd)
project_root=$(CDPATH= cd -- "$electron_dir/.." && pwd)
template="$script_dir/aurora.service.in"
unit_dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
unit_file="$unit_dir/aurora.service"
electron_bin="$electron_dir/node_modules/electron/dist/electron"
skip_install=0
dry_run=0

usage() {
  echo "Usage: $0 [--no-install] [--dry-run]"
  echo "  --no-install  Only write and enable the service (run ./install.sh first)."
  echo "  --dry-run     Print the generated unit without installing it."
}

while (($#)); do
  case "$1" in
    --no-install) skip_install=1 ;;
    --dry-run) dry_run=1; skip_install=1 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
  shift
done

# A full install goes through the top-level installer, which also sets up Node and Python.
if ((skip_install == 0)); then
  exec "$project_root/install.sh" --service
fi

for command in systemctl sed install mktemp mv; do
  ((dry_run)) && break
  if ! command -v "$command" >/dev/null 2>&1; then
    echo "Required command not found: $command" >&2
    exit 1
  fi
done

if ((dry_run == 0)) && [[ ! -x "$electron_bin" ]]; then
  echo "Electron is not installed at: $electron_bin" >&2
  echo "Run ./install.sh from the repository root first." >&2
  exit 1
fi

# Escape replacement-sensitive characters before inserting absolute paths into
# the template. A literal percent must be doubled so systemd does not treat it
# as a unit specifier.
escape_value() {
  printf '%s' "$1" | sed -e 's/[\\&|]/\\&/g' -e 's/%/%%/g' -e 's/"/\\"/g'
}

escaped_electron_dir=$(escape_value "$electron_dir")
escaped_electron_bin=$(escape_value "$electron_bin")

render_unit() {
  sed \
    -e "s|@ELECTRON_DIR@|$escaped_electron_dir|g" \
    -e "s|@ELECTRON_BIN@|$escaped_electron_bin|g" \
    "$template"
}

if ((dry_run == 1)); then
  render_unit
  exit 0
fi

tmp_unit=$(mktemp)
tmp_dest="$unit_file.tmp.$$"
trap 'rm -f "$tmp_unit" "$tmp_dest"' EXIT
render_unit >"$tmp_unit"
# Install beside the destination and rename it into place. A direct `install`
# follows legacy symlinks, which can leave aurora.service pointing at an old
# checkout instead of replacing it with this generated unit.
install -Dm0644 "$tmp_unit" "$tmp_dest"
mv -fT "$tmp_dest" "$unit_file"

systemctl --user daemon-reload
systemctl --user enable --now aurora.service

echo
echo "Aurora now starts with your graphical login."
echo "Installed unit: $unit_file"
systemctl --user --no-pager --full status aurora.service || true
