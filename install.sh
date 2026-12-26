#!/usr/bin/env bash
# Installer for aivory v2 (rootless, never runs sudo).
#
#   ./install.sh [--bindir DIR]
#
# Creates/updates .venv inside this directory, installs `aivory` in editable
# mode, symlinks the command into ~/.local/bin (or DIR), and reminds you to
# run `aivory init`.
set -euo pipefail

av=$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)
bindir="$HOME/.local/bin"

while [ "$#" -gt 0 ]; do
  case "$1" in
    --bindir)  bindir=${2:?--bindir needs a directory}; shift 2 ;;
    -h|--help) sed -n '2,/^set -euo/p' "$0" | sed '$d; s/^# \{0,1\}//'; exit 0 ;;
    *) echo "install.sh: unknown option $1" >&2; exit 1 ;;
  esac
done

bold=$'\e[1m'; green=$'\e[32m'; yellow=$'\e[33m'; red=$'\e[31m'; off=$'\e[0m'
[ -t 1 ] || { bold=; green=; yellow=; red=; off=; }
step() { printf '\n%s== %s%s\n' "$bold" "$1" "$off"; }
info() { printf '   %s\n' "$*"; }
ok()   { printf '   %sok%s %s\n' "$green" "$off" "$*"; }
warn() { printf '   %s!!%s %s\n' "$yellow" "$off" "$*"; }
die()  { printf '\n%sinstall.sh: %s%s\n' "$red" "$*" "$off" >&2; exit 1; }

[ "$(id -u)" -ne 0 ] || die "run the installer as yourself, not as root"

step "1/4  Prerequisites"
command -v python3 >/dev/null || die "python3 is not installed"
python3 -c 'import sys, venv; sys.exit(0 if sys.version_info >= (3, 11) else 1)' ||
  die "Python >= 3.11 with venv module is required"
ok "python3 $(python3 -c 'import platform; print(platform.python_version())')"

if command -v podman >/dev/null; then
  ok "podman $(podman --version | awk '{print $NF}')"
  if PODMAN_COMPOSE_WARNING_LOGS=false podman compose version >/dev/null 2>&1; then
    ok "compose provider: $(PODMAN_COMPOSE_WARNING_LOGS=false podman compose version 2>&1 | tail -n 1)"
  else
    warn "podman compose provider missing: install podman-compose (or docker-compose v2) before running 'aivory build'"
  fi
else
  warn "podman is not installed: install podman and podman-compose before running 'aivory build'"
fi

step "2/4  Python virtual environment"
cd "$av"
if [ ! -x "$av/.venv/bin/python" ]; then
  python3 -m venv "$av/.venv"
  ok "created $av/.venv"
else
  ok "reusing $av/.venv"
fi

step "3/4  Installing aivory"
"$av/.venv/bin/pip" install -e "$av"
ok "aivory installed in editable mode"

step "4/4  Linking command"
mkdir -p "$bindir"
ln -sf "$av/.venv/bin/aivory" "$bindir/aivory"
ok "$bindir/aivory -> $av/.venv/bin/aivory"
case ":$PATH:" in
  *":$bindir:"*) launcher="aivory" ;;
  *) warn "$bindir is not in your PATH (add: export PATH=\"$bindir:\$PATH\")"; launcher="$bindir/aivory" ;;
esac

printf '\n%sInstallation complete.%s\n' "$bold$green" "$off"
info "Next steps:"
info "  ${bold}${launcher} init${off}     # launch the TUI wizard (autosaves JSON draft if interrupted)"
info "  ${bold}${launcher} build${off}    # build the minimal profile image"
info "  ${bold}${launcher} doctor${off}        # run the security self-test inside the container"
info "  ${bold}${launcher} strata setup${off}  # optional: configure local Strata inference (AMD GPU)"
