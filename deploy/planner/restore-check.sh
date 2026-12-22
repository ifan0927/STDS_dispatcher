#!/bin/bash
# Open a decrypted backup in isolation and print the flow state it holds, as JSON. For reading only:
# it has no network and no signing key, and its data directory must never be used by the live service.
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
set -euo pipefail
/opt/stds-flow/restate/bin/restate-server --no-logo -c "$root/restate.toml" > "$root/log" 2>&1 &
server=\$!
trap 'kill \$server 2>/dev/null || true; wait \$server 2>/dev/null || true' EXIT
sock="$root/var/lib/stds-restate/stds/admin.sock"
up=no
for _ in \$(seq 60); do
  if curl -sf --unix-socket "\$sock" http://x/health >/dev/null; then up=yes; break; fi
  kill -0 \$server || break
  sleep 1
done
[[ \$up == yes ]] || { echo '備份的 Restate 沒有啟動' >&2; exit 1; }
sleep 3
curl -sf --unix-socket "\$sock" http://x/query -H 'accept: application/json' -H 'content-type: application/json' \
  -d '{"query":"select key, value_utf8 from state where service_name = '"'"'Project'"'"' order by key"}' > "$root/rows.json"
python3 - "$root/rows.json" <<'PY'
import json, sys
rows = {r["key"]: json.loads(r["value_utf8"]) for r in json.load(open(sys.argv[1]))["rows"]}
if "project" not in rows:
    sys.exit("備份裡沒有流程資料")
print(json.dumps(rows, ensure_ascii=False, indent=2))
PY
IN
systemd-run --quiet --pipe --wait --collect -p PrivateNetwork=yes -p RuntimeMaxSec=180 bash "$root/look.sh"
