#!/bin/bash
# Stop, archive, encrypt, copy off this host, start again. Dispatching resumes only if it was running.
# backup.env: BACKUP_RECIPIENT (age public key), BACKUP_REMOTE (rclone target, e.g. drive:stds-backup)
set -euo pipefail
umask 077
: "${BACKUP_RECIPIENT:?}" "${BACKUP_REMOTE:?}"
data=/var/lib/stds-restate
work=$(mktemp -d /var/tmp/stds-backup.XXXXXX)
name="stds-flow-$(date -u +%Y%m%dT%H%M%SZ).tar.age"
paused=yes
stage="讀取狀態"

ready() {
  for _ in $(seq 60); do flowctl status >/dev/null 2>&1 && return 0; sleep 2; done
  return 1
}
finish() {
  code=$?
  trap - EXIT
  systemctl start stds-restate stds-flow || code=1
  if ready; then
    if [[ $paused == no ]]; then flowctl unpause >/dev/null || code=1; fi
  else
    code=1; stage+="，且重新啟動失敗"
  fi
  rm -rf "$work"
  if [[ $code != 0 ]]; then
    echo "失敗的步驟：$stage。請在規劃 VPS 看 journalctl -u stds-flow-backup。" | flowctl alert "每日備份失敗" || true
  fi
  exit "$code"
}
trap finish EXIT

# The archive keeps paused=true, so a restored copy never starts work by itself.
flowctl status --json | grep -q '"paused": true' || paused=no
stage="暫停"; flowctl pause >/dev/null
stage="停止"; systemctl stop stds-flow stds-restate
stage="打包"
# identity.pem stays out: a restored copy must not be able to call the live service.
tar -C / --exclude='*.sock' -cf - "${data#/}" etc/stds-restate/restate.toml etc/stds-flow/control.toml etc/stds-flow/environment \
  | age -r "$BACKUP_RECIPIENT" -o "$work/$name"
stage="啟動"; systemctl start stds-restate stds-flow; ready
if [[ $paused == no ]]; then flowctl unpause >/dev/null; paused=yes; fi
stage="異機保存"
rclone copyto "$work/$name" "$BACKUP_REMOTE/$name"
[[ $(rclone lsf "$BACKUP_REMOTE/$name") == "$name" ]]
# Only after today's copy is confirmed: keep the newest seven.
rclone lsf "$BACKUP_REMOTE" --include 'stds-flow-*.tar.age' | sort | head -n -7 | while read -r old; do
  rclone deletefile "$BACKUP_REMOTE/$old"
done
