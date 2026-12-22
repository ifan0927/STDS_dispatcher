#!/bin/bash
# User-local staged installation. Never starts agents or writes to GitHub.
set -euo pipefail
umask 077
cd -- "$(dirname -- "$0")"
if [[ "$(id -u)" == 0 ]]; then echo 'Run as the unprivileged Paseo user.' >&2; exit 1; fi
dest="$HOME/.local/share/stds-dispatcher"
cfg="$HOME/.config/stds-dispatcher"
units="$HOME/.config/systemd/user"
py=$(command -v python3)
"$py" -c 'import sys; assert sys.version_info >= (3,12)'
repo="${STDS_REPO:-$HOME/STDS}"
for tool in git gh paseo systemctl systemd-run make; do command -v "$tool" >/dev/null; done
mkdir -p "$dest" "$cfg" "$units" "$HOME/.local/bin"
if [[ -e "$HOME/.local/bin/Q" ]] && ! grep -q 'stds-dispatcher/gate.py' "$HOME/.local/bin/Q"; then
  echo "An unrelated Q already exists. Preserving it." >&2; exit 1
fi
if systemctl --user is-active --quiet stds-dispatcher.timer || systemctl --user is-active --quiet stds-dispatcher.service; then
  echo "Stop the dispatcher timer and let this tick finish before upgrading." >&2; exit 1
fi
"$py" -B -m unittest -q test_checkout test_cli test_deps test_dispatcher test_git_flow test_issues \
  test_paseo test_preview test_protocol test_pulls test_transport
for mod in board checkout deps dispatcher gate github issues paseo preview protocol pulls state target; do
  install -m 600 "$mod.py" "$dest/"
done
printf '#!/bin/bash\nexec %q -B %q "$@"\n' "$py" "$dest/gate.py" > "$HOME/.local/bin/Q"
chmod 700 "$HOME/.local/bin/Q"
if [[ ! -e "$cfg/config.toml" ]]; then
  "$py" - "$cfg/config.toml" "$repo" <<'PY'
import json,os,shutil,sys
with open(sys.argv[1],"x") as out:
    print("repo =",json.dumps(os.path.abspath(sys.argv[2])),file=out)
    for exe in ["gh","git","paseo","make","systemctl","systemd-run"]:
        print(exe.replace("-","_"),"=",json.dumps(shutil.which(exe)),file=out)
    print('provider = "claude/claude-opus-5-5"\nthinking = "high"\nmode = "bypassPermissions"',file=out)
    print("allowlist = []\nci_timeout = 1800\npreview_timeout = 180\nidle_grace = 60",file=out)
PY
fi
if [[ ! -e "$cfg/environment" ]]; then
  printf 'PATH="%s"\n' "$PATH" > "$cfg/environment"
fi
install -m 600 systemd/stds-dispatcher.* "$units/"
systemctl --user daemon-reload
printf 'Installed. Existing config and state retained. Timer not started. Run %s/.local/bin/Q doctor\n' "$HOME"
