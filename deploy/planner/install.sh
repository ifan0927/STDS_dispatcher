#!/bin/bash
# Planning host. Run as root from a checkout. Repeating it upgrades the code and keeps settings and data.
# Starts nothing that dispatches: a new flow is paused.
set -euo pipefail
cd "$(dirname "$0")/../.."
[[ $(id -u) == 0 ]] || { echo 'Run as root' >&2; exit 1; }
for tool in python3 npm openssl ssh age rclone; do command -v "$tool" >/dev/null || { echo "Missing: $tool" >&2; exit 1; }; done
python3 -c 'import sys; assert sys.version_info >= (3, 12)'
# Read all of the status. grep -q would stop early, break the pipe and look like a flow that is not paused.
if systemctl is-active --quiet stds-flow && ! flowctl status --json | grep '"paused": true' >/dev/null; then
  echo 'Run flowctl pause first.' >&2; exit 1
fi

account() { id "$1" >/dev/null 2>&1 || useradd --system --create-home --home-dir "$2" --shell "$3" "$1"; }
account restate /var/lib/stds-restate-home /usr/sbin/nologin
account stds-ctl /var/lib/stds-ctl /usr/sbin/nologin
account score-c /home/score-c /bin/bash
account score-x /home/score-x /bin/bash
usermod -aG restate stds-ctl
chmod 700 /home/score-c /home/score-x /var/lib/stds-ctl
for u in stds-ctl score-c score-x restate; do
  if id -nG "$u" | tr ' ' '\n' | grep -Exq 'sudo|docker|adm|wheel'; then echo "$u must not be in a privileged group" >&2; exit 1; fi
done

install -d -m 755 /opt/stds-flow /opt/stds-flow/app /opt/stds-flow/app/flow /opt/stds-flow/app/deploy/planner
install -m 644 board.py deps.py github.py issues.py protocol.py pulls.py target.py /opt/stds-flow/app/
install -m 644 flow/*.py /opt/stds-flow/app/flow/
install -m 755 deploy/planner/*.sh /opt/stds-flow/app/deploy/planner/
[[ -d /opt/stds-flow/venv ]] || python3 -m venv /opt/stds-flow/venv
/opt/stds-flow/venv/bin/pip install -q -r requirements-flow.txt
npm install --silent --global --prefix /opt/stds-flow/restate @restatedev/restate-server@1.8.2 @restatedev/restate@1.8.2
npm install --silent --global --prefix /opt/stds-flow/models @anthropic-ai/claude-code@2.1.355 @openai/codex@0.179.0

install -d -m 750 -g restate /etc/stds-restate
if [[ ! -e /etc/stds-restate/identity.pem ]]; then
  (umask 077; openssl genpkey -algorithm ed25519 -outform pem -out /etc/stds-restate/identity.pem)
fi
chown restate:restate /etc/stds-restate/identity.pem; chmod 400 /etc/stds-restate/identity.pem
install -m 640 -g restate deploy/planner/restate.toml /etc/stds-restate/
install -d -m 750 -g stds-ctl /etc/stds-flow
install -d -m 700 -o stds-ctl -g stds-ctl /etc/stds-flow/secrets
[[ -e /etc/stds-flow/control.toml ]] || install -m 640 -g stds-ctl deploy/planner/control.toml.example /etc/stds-flow/control.toml
[[ -e /etc/stds-flow/environment ]] || install -m 640 -g stds-ctl deploy/environment.example /etc/stds-flow/environment
[[ -e /etc/stds-flow/backup.env ]] || install -m 600 /dev/null /etc/stds-flow/backup.env
if [[ ! -e /etc/stds-flow/secrets/dispatch-key ]]; then
  runuser -u stds-ctl -- ssh-keygen -q -t ed25519 -N '' -C stds-dispatch -f /etc/stds-flow/secrets/dispatch-key
fi
install -m 755 deploy/planner/flowctl /usr/local/bin/flowctl
install -m 644 deploy/planner/*.service deploy/planner/*.socket deploy/planner/*.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable -q stds-restate stds-flow stds-score-claude.socket stds-score-codex.socket stds-score-legacy.socket
systemctl restart stds-score-claude.socket stds-score-codex.socket stds-score-legacy.socket stds-restate
for _ in $(seq 30); do
  kid=$(journalctl -u stds-restate --since -5min -o cat | grep -oE 'publickeyv1_[A-Za-z0-9]+' | tail -1) && [[ $kid ]] && break
  sleep 1
done
sed -i "s/^restate_identity = .*/restate_identity = \"$kid\"/" /etc/stds-flow/control.toml
echo "Installed. The dispatch public key for the implementation host:"
cat /etc/stds-flow/secrets/dispatch-key.pub
echo "Next: docs/flow.zh-TW.md, section 規劃機."
