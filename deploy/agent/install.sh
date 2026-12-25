#!/bin/bash
# Implementation host. Run as the unprivileged Paseo user. Does not touch the old Q or its timer.
set -euo pipefail
umask 077
cd "$(dirname "$0")/../.."
[[ $(id -u) != 0 ]] || { echo 'Run as the Paseo user' >&2; exit 1; }
for tool in git gh paseo systemctl systemd-run make python3; do command -v "$tool" >/dev/null || { echo "Missing: $tool" >&2; exit 1; }; done
py=$(command -v python3)
"$py" -c 'import sys; assert sys.version_info >= (3, 12)'
repo="${STDS_REPO:-$HOME/STDS}"
dest="$HOME/.local/share/stds-flow"; cfg="$HOME/.config/stds-flow"; bin="$HOME/.local/bin"
mkdir -p "$dest/flow" "$cfg" "$bin"
install -m 600 board.py checkout.py deps.py github.py issues.py paseo.py preview.py protocol.py pulls.py state.py target.py "$dest/"
install -m 600 flow/__init__.py flow/agent.py flow/questions.py flow/spec.py "$dest/flow/"
[[ -e "$cfg/environment" ]] || install -m 600 deploy/environment.example "$cfg/environment"
if [[ ! -e "$cfg/agent.toml" ]]; then
  "$py" - "$cfg/agent.toml" "$repo" <<'PY'
import json, os, shutil, sys
with open(sys.argv[1], "x") as out:
    print("repo =", json.dumps(os.path.abspath(sys.argv[2])), file=out)
    for exe in ["gh", "git", "paseo", "make", "systemctl", "systemd-run"]:
        print(exe.replace("-", "_"), "=", json.dumps(shutil.which(exe)), file=out)
    print('provider = "claude/claude-opus-5-5"\nthinking = "high"\nmode = "bypassPermissions"', file=out)
PY
fi
wrapper() {
  printf '#!/bin/bash\nset -a; . %q; set +a\nexport PATH=%q\nexec %q -B %q %s\n' "$cfg/environment" "$PATH" "$py" "$dest/flow/agent.py" "$2" > "$bin/$1"
  chmod 700 "$bin/$1"
}
wrapper stds-q '"$@"'
wrapper stds-remote remote
cat <<MSG
Installed. Add one line to ~/.ssh/authorized_keys, with the planning host's Tailscale address and public key:
from="100.x.y.z",restrict,command="$bin/stds-remote" ssh-ed25519 AAAA... stds-dispatch
Then: $bin/stds-q doctor
MSG
# Last, so that a checkout that is not there yet does not stop the rest. Run this script again afterwards.
"$py" -B "$dest/flow/questions.py" "$cfg/agent.toml"
