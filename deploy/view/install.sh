#!/bin/bash
# The owner's place to look at STDS, on the implementation host. Run as the Paseo user.
# Usage: bash deploy/view/install.sh https://<host>.ts.net:4300
# Separate from the flow: it changes nothing of the flow and reads the worker's checkout only for its .env.
set -euo pipefail
umask 077
cd "$(dirname "$0")"
[[ $(id -u) != 0 ]] || { echo 'Run as the Paseo user' >&2; exit 1; }
base="${1:-}"
[[ "$base" =~ ^https://[a-z0-9.-]+\.ts\.net:4300$ ]] || { echo 'Give the address: https://<host>.ts.net:4300' >&2; exit 1; }
for tool in git docker systemctl curl flock; do command -v "$tool" >/dev/null || { echo "Missing: $tool" >&2; exit 1; }; done
repo="${STDS_REPO:-$HOME/STDS}"; src="$HOME/stds-view"; cfg="$HOME/.config/stds-view"
[[ -e "$cfg/environment" || -r "$repo/.env" ]] || { echo "Missing: $repo/.env" >&2; exit 1; }
[[ -d "$src/.git" ]] || git clone -q --branch dev "$(git -C "$repo" remote get-url origin)" "$src"
mkdir -p "$cfg" "$HOME/.local/bin" "$HOME/.config/systemd/user"
old="$cfg/environment"; [[ -e "$old" ]] || old="$repo/.env"
{ grep -v '^APP_BASE_URL=' "$old" || true; echo "APP_BASE_URL=$base"; } > "$cfg/environment.new"
mv "$cfg/environment.new" "$cfg/environment"
install -m 700 stds-view "$HOME/.local/bin/stds-view"
install -m 600 stds-view.service "$HOME/.config/systemd/user/stds-view.service"
systemctl --user daemon-reload
systemctl --user enable -q stds-view.service
echo 'Installed. Next: stds-view'
