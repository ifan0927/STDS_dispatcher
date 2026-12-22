#!/bin/bash
# Open a decrypted backup in isolation and list what it holds. It cannot reach the network or the live service.
# usage: restore-check.sh BACKUP.tar   (decrypt first, on a machine that holds the age key)
set -euo pipefail
umask 077
archive=$(realpath "$1")
root=$(mktemp -d /var/tmp/stds-restore.XXXXXX)
trap 'rm -rf "$root"' EXIT
tar -C "$root" -xf "$archive"
sed -e "s#^base-dir.*#base-dir = \"$root/var/lib/stds-restate\"#" -e '/^request-identity/d' \
  "$root/etc/stds-restate/restate.toml" > "$root/restate.toml"
cat > "$root/look.sh" <<IN
/opt/stds-flow/restate/bin/restate-server --no-logo -c "$root/restate.toml" > "$root/log" 2>&1 &
sock="$root/var/lib/stds-restate/stds/admin.sock"
for _ in \$(seq 60); do curl -sf --unix-socket "\$sock" http://x/health >/dev/null && break; sleep 1; done
sleep 3
curl -sf --unix-socket "\$sock" http://x/query -H 'accept: application/json' -H 'content-type: application/json' \
  -d '{"query":"select key, value_utf8 from state where service_name = '"'"'Project'"'"' order by key"}'
kill %1; wait
IN
systemd-run --quiet --pipe --wait --collect -p PrivateNetwork=yes -p RuntimeMaxSec=180 bash "$root/look.sh"
