#!/bin/bash
# Stop, archive, encrypt, copy off this host, start again.
# backup.env: BACKUP_RECIPIENT (age public key), BACKUP_REMOTE (rclone target, e.g. drive:stds-backup)
# Dispatching resumes only when it was certainly running before and this job paused it.
set -euo pipefail
umask 077
data=/var/lib/stds-restate
stage="檢查設定"
work=
ours=no      # yes only after a confirmed "running" and our own successful pause
stopped=no

ready() {
  for _ in $(seq "${BACKUP_WAIT:-60}"); do flowctl status >/dev/null 2>&1 && return 0; sleep "${BACKUP_SLEEP:-2}"; done
  return 1
}
finish() {
  code=$?
  trap - EXIT
  if [[ $stopped == yes ]]; then
    systemctl start stds-restate stds-flow || code=1
    ready || { code=1; stage+="，且重新啟動失敗"; }
  fi
  if [[ $ours == yes ]]; then
    flowctl unpause >/dev/null || { code=1; stage+="，且無法恢復派工"; }
  fi
  [[ -z $work ]] || rm -rf "$work"
  if [[ $code != 0 ]]; then
    echo "失敗的步驟：$stage。請在規劃 VPS 看 journalctl -u stds-flow-backup。" | flowctl alert "每日備份失敗" || true
  else
    flowctl clear "每日備份失敗" >/dev/null || true
  fi
  exit "$code"
}
trap finish EXIT

[[ -n ${BACKUP_RECIPIENT:-} && -n ${BACKUP_REMOTE:-} ]]
stage="讀取狀態"
before=$(flowctl status --json | python3 -c 'import json,sys; print({True: "paused", False: "running"}[json.load(sys.stdin)["paused"]])')
work=$(mktemp -d "${TMPDIR:-/var/tmp}/stds-backup.XXXXXX")
name="stds-flow-$(date -u +%Y%m%dT%H%M%SZ).tar.age"
stage="暫停"
flowctl pause >/dev/null
[[ $before != running ]] || ours=yes
stage="停止"; stopped=yes
systemctl stop stds-flow stds-restate
stage="打包"
# identity.pem stays out: an opened copy must not be able to call the live service.
tar -C / --exclude='*.sock' -cf - "${data#/}" etc/stds-restate/restate.toml etc/stds-flow/control.toml etc/stds-flow/environment \
  | age -r "$BACKUP_RECIPIENT" -o "$work/$name"
stage="啟動"
systemctl start stds-restate stds-flow
ready
stopped=no
if [[ $ours == yes ]]; then stage="恢復派工"; flowctl unpause >/dev/null; ours=no; fi
stage="異機保存"
rclone copyto "$work/$name" "$BACKUP_REMOTE/$name"
[[ $(rclone lsf "$BACKUP_REMOTE/$name") == "$name" ]]
# Only after today's copy is confirmed: keep the newest seven.
stage="清理舊檔"
rclone lsf "$BACKUP_REMOTE" --include 'stds-flow-*.tar.age' | sort | head -n -7 | while read -r old; do
  rclone deletefile "$BACKUP_REMOTE/$old"
done
