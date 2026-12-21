#!/usr/bin/env bash
# Aurora installer for Linux. Safe to run again: it repairs whatever is missing.
set -euo pipefail

root=$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
data="${XDG_DATA_HOME:-$HOME/.local/share}/aurora"
conf="$HOME/.config/aurora"
service=0 minimal=0 system=1

usage() {
  cat <<'U'
Usage: ./install.sh [options]
  --service             also start Aurora at login (systemd user service)
  --minimal             core app only: skip the voice and vision Python packages
  --no-system-packages  never call sudo or the system package manager
  -h, --help            show this help
U
}
for arg in "$@"; do
  case "$arg" in
    --service) service=1 ;;
    --minimal) minimal=1 ;;
    --no-system-packages) system=0 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $arg" >&2; usage >&2; exit 2 ;;
  esac
done

warnings=()
say()  { printf '\n\033[1;32m==> %s\033[0m\n' "$*"; }
warn() { printf '\033[1;33mWarning: %s\033[0m\n' "$*" >&2; warnings+=("$*"); }
die()  { printf '\033[1;31mError: %s\033[0m\n' "$*" >&2; exit 1; }
have() { command -v "$1" >/dev/null 2>&1; }
retry() { local n; for n in 1 2 3; do "$@" && return 0; echo "Attempt $n failed: $*" >&2; sleep $((n * 3)); done; return 1; }

[[ $(uname -s) == Linux ]] || die "Aurora's installer supports Linux only."
if ((EUID == 0)) && [[ -z ${AURORA_ALLOW_ROOT:-} ]]; then
  die "Do not run this with sudo; it asks for sudo itself when needed. (Containers: AURORA_ALLOW_ROOT=1)"
fi
case $(uname -m) in
  x86_64) node_arch=x64 ;;
  aarch64|arm64) node_arch=arm64 ;;
  *) die "Unsupported CPU architecture: $(uname -m) (x86_64 or arm64 needed)." ;;
esac

# ---------- system packages ----------
as_root() {
  if ((EUID == 0)); then "$@"; elif have sudo; then sudo "$@"; else return 1; fi
}
pm=""
for candidate in apt-get dnf pacman zypper; do have "$candidate" && { pm=$candidate; break; }; done

pkg_install() {  # install packages one by one if the batch fails, so one bad name does not block the rest
  local run p
  case $pm in
    apt-get) run=(env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends) ;;
    dnf)     run=(dnf install -y) ;;
    pacman)  run=(pacman -S --needed --noconfirm) ;;
    zypper)  run=(zypper --non-interactive install) ;;
  esac
  as_root "${run[@]}" "$@" && return 0
  for p in "$@"; do as_root "${run[@]}" "$p" || warn "could not install system package: $p"; done
}

system_packages() {
  local pkgs=()
  case $pm in
    apt-get)
      as_root apt-get update || warn "apt-get update failed; using the existing package lists"
      pkgs=(ca-certificates curl tar xz-utils python3 python3-venv python3-pip
            libnss3 libnspr4 libgbm1 libdrm2 libxkbcommon0 libxcomposite1 libxdamage1 libxrandr2 libxfixes3
            libxss1 libxtst6 libx11-xcb1 libpango-1.0-0 libcairo2
            ffmpeg x11-utils wamerican tesseract-ocr pandoc poppler-utils file)
      local p  # Ubuntu 24.04 / Debian 13 renamed some libraries with a t64 suffix
      for p in libgtk-3-0 libasound2 libatk1.0-0 libatk-bridge2.0-0 libcups2; do
        if apt-cache show "${p}t64" >/dev/null 2>&1; then pkgs+=("${p}t64"); else pkgs+=("$p"); fi
      done ;;
    dnf)
      pkgs=(ca-certificates curl tar xz python3 python3-pip gtk3 nss nspr mesa-libgbm libdrm libxkbcommon
            libXcomposite libXdamage libXrandr libXScrnSaver libXtst alsa-lib at-spi2-atk cups-libs pango cairo
            ffmpeg-free xprop words tesseract pandoc poppler-utils file) ;;
    pacman)
      pkgs=(ca-certificates curl tar xz python python-pip gtk3 nss alsa-lib mesa libxss libxtst libxkbcommon
            at-spi2-core libcups ffmpeg xorg-xprop words tesseract tesseract-data-eng pandoc-cli poppler file) ;;
    zypper)
      pkgs=(ca-certificates curl tar xz python3 python3-pip libgtk-3-0 mozilla-nss libgbm1 libasound2
            libatk-bridge-2_0-0 libcups2 libXss1 libXtst6 libxkbcommon0 ffmpeg xprop words tesseract-ocr
            pandoc poppler-tools file) ;;
  esac
  pkg_install "${pkgs[@]}"
}

if ((system)) && [[ -n $pm ]] && { ((EUID == 0)) || have sudo; }; then
  say "Installing system packages with $pm (sudo may ask for your password)"
  system_packages || warn "some system packages were not installed"
else
  warn "system packages skipped; see Prerequisites in README.md"
fi
for c in curl tar xz; do have "$c" || die "'$c' is missing. Install it, then run this again."; done

# ---------- Node.js >= 22.12 (required by Electron) ----------
node_ok() {
  have node && have npm && node -e 'const [a,b]=process.versions.node.split(".").map(Number); process.exit(a>22||(a===22&&b>=12)?0:1)' 2>/dev/null
}
node_dir="$data/node"
[[ -x $node_dir/bin/node ]] && PATH="$node_dir/bin:$PATH"
if ! node_ok; then
  say "Node.js 22.12+ not found; downloading a private copy to $node_dir"
  tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
  base=https://nodejs.org/dist/latest-v22.x
  retry curl -fsSL "$base/SHASUMS256.txt" -o "$tmp/SHASUMS256.txt" || die "cannot reach nodejs.org"
  file=$(awk -v a="linux-$node_arch.tar.xz" 'index($2, a) {print $2; exit}' "$tmp/SHASUMS256.txt")
  [[ -n $file ]] || die "no Node.js build listed for linux-$node_arch"
  retry curl -fL --progress-bar "$base/$file" -o "$tmp/$file" || die "Node.js download failed"
  (cd "$tmp" && grep " $file\$" SHASUMS256.txt | sha256sum -c - >/dev/null) || die "Node.js checksum mismatch"
  mkdir -p "$node_dir"
  tar -xJf "$tmp/$file" -C "$node_dir" --strip-components=1
  PATH="$node_dir/bin:$PATH"
  hash -r
  node_ok || die "the downloaded Node.js does not run on this system (it needs glibc 2.28 or newer)"
fi
export PATH
echo "Node $(node -v), npm $(npm -v)"

# ---------- Python ----------
# The voice and vision libraries lag behind new Python releases, so prefer 3.10 to 3.14.
py_ok() { "$1" -c 'import sys; sys.exit(not (3, 10) <= sys.version_info[:2] <= (3, 14))' 2>/dev/null; }
find_python() {
  local c
  for c in python3 python3.13 python3.12 python3.14 python3.11 python3.10; do
    have "$c" && py_ok "$c" && { echo "$c"; return 0; }
  done
  return 1
}
py=$(find_python || true)
if [[ -z $py ]] && ((system)) && [[ -n $pm ]]; then
  for c in python3.13 python3.12 python313; do
    say "No supported Python found; trying to install $c"
    pkg_install "$c" || true
    py=$(find_python || true)
    [[ -n $py ]] && break
  done
fi
if [[ -z $py ]]; then
  python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2>/dev/null || die "Python 3.10 or newer is required."
  py=python3
  warn "this Python is newer than 3.14; voice and vision packages may not install (install python3.13)"
fi
venv="$root/.venv"
# Rebuild a missing or broken environment, or one on an unsupported Python when a supported one exists.
if ! "$venv/bin/python" -m pip --version >/dev/null 2>&1 || { ! py_ok "$venv/bin/python" && py_ok "$py"; }; then
  say "Creating the Python environment in .venv with $("$py" -V)"
  rm -rf "$venv"
  "$py" -m venv "$venv" || die "could not create a virtual environment (Debian/Ubuntu: sudo apt install python3-venv)"
fi
say "Installing Python packages"
"$venv/bin/python" -m pip install --quiet --upgrade pip || warn "pip could not be upgraded"
retry "$venv/bin/python" -m pip install -r "$root/requirements.txt" || die "core Python packages failed to install"
if ((minimal == 0)); then
  for set in voice vision; do
    "$venv/bin/python" -m pip install -r "$root/requirements-$set.txt" ||
      warn "the $set packages failed to install; Aurora runs without $set"
  done
fi

# ---------- npm ----------
npm_deps() {  # $1 = directory
  local flags=(--include=dev --ignore-scripts=false --no-audit --no-fund)
  (cd "$1" && npm ci "${flags[@]}") && return 0
  warn "npm ci failed in ${1##*/}; retrying with a clean npm install"
  rm -rf "$1/node_modules"
  (cd "$1" && retry npm install "${flags[@]}" --no-save)
}
say "Installing interface packages"
npm_deps "$root/frontend" || die "npm install failed in frontend/ (see Troubleshooting in README.md)"
say "Installing Electron"
unset ELECTRON_SKIP_BINARY_DOWNLOAD
npm_deps "$root/electron" || die "npm install failed in electron/ (see Troubleshooting in README.md)"
# Electron's program is a separate download that npm does not always fetch.
electron_pkg="$root/electron/node_modules/electron"
electron_bin="$electron_pkg/dist/electron"
if ! (cd "$electron_pkg" && retry node install.js) || [[ ! -x $electron_bin ]]; then
  die "Electron could not be downloaded from GitHub. Behind a proxy or block? Set ELECTRON_MIRROR (see README.md)."
fi
missing=$(ldd "$electron_bin" 2>/dev/null | awk '/not found/ {print $1}' | tr '\n' ' ')
[[ -z $missing ]] || die "Electron is missing system libraries: $missing"

say "Building the interface"
(cd "$root/frontend" && npm run build) || die "the interface did not build"

# ---------- local configuration ----------
mkdir -p "$conf" "$data/models"
if [[ ! -e $conf/env ]]; then
  cp "$root/env.example" "$conf/env"
  chmod 600 "$conf/env"
fi
"$venv/bin/python" -c 'import fastapi, uvicorn, websockets, httpx' || die "the Python environment is broken"

if ((service)); then
  say "Enabling start at login"
  "$root/electron/systemd/install.sh" --no-install || warn "the systemd service was not set up; start with ./run.sh"
fi

say "Aurora is installed"
if ((${#warnings[@]})); then
  echo "Finished with warnings:"
  printf '  - %s\n' "${warnings[@]}"
fi
echo "Start it:   ./run.sh"
echo "Then open Settings and point it at your model server."
echo "Local configuration: $conf/env"
