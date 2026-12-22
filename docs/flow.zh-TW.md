# 派工流程 2.1：安裝與操作

GitHub 保存業務事實，Restate 保存流程走到哪裡。規劃機決定下一步，實作機只執行固定操作並回報。舊版 `Q` 在切換前保持原樣，兩者不可同時派工。

| 程式 | 位置 | 用途 |
|---|---|---|
| `flow/rules.py` | 規劃機 | 狀態機：哪個事件可以轉移、下一張是誰 |
| `flow/service.py` | 規劃機 | Restate 的 `Project`、`Impact`、`Legacy` |
| `flow/impact.py` | 規劃機 | 評分題目、硬規則、合併兩家分數 |
| `flow/hub.py` | 規劃機 | 讀 GitHub、寫 GitHub、呼叫實作機、寄信 |
| `flow/spec.py` | 兩機 | 批次、扣住、決議與批次留言的格式 |
| `flow/score.py` | 規劃機 | 評分帳號內執行模型，沒有其他權限 |
| `flow/agent.py` | 實作機 | coordinator 回報與遠端固定操作 |
| `flow/stats.py` | 規劃機 | 規則清單與計數，不影響派工 |
| `flow/ctl.py`、`flow/recover.py` | 規劃機 | `flowctl` 與資料遺失後的粗略重建 |

`board.py`、`deps.py`、`checkout.py`、`paseo.py`、`preview.py`、`issues.py`、`pulls.py`、`protocol.py`、`state.py` 與舊版共用。`dispatcher.py`、`gate.py` 只屬於舊版，切換完成後退役。

## 目標 repo

兩台主機各有一份相同的 `environment`，決定 repo、主分支與三個身分。演練時指向測試 repo，切換時改成正式 repo。換目標前先確認沒有進行中的工作，並清空兩邊的流程資料，不可讓同一份資料跨 repo 使用。

測試 repo 需要：主分支 `dev`、`docs/agents/coordinator.md`、`docs/rules/`、`docs/deferred.md`，以及 `pulls.py` 的 `WORKFLOWS` 列出的三個檢查名稱。

## 實作機

以原本執行 Paseo 的使用者操作：

```bash
bash deploy/agent/install.sh
$EDITOR ~/.config/stds-flow/environment     # 目標 repo
$EDITOR ~/.config/stds-flow/agent.toml      # repo 改成演練用的 checkout
```

照安裝結尾的提示，在 `~/.ssh/authorized_keys` 加一行。`restrict` 與 `command` 不可省略，`from` 填規劃機的 Tailscale 位址。最後執行 `~/.local/bin/stds-q doctor`。

## 規劃機

先裝好 Node.js、age、rclone 與 Python 3.12，再以 root 執行 `bash deploy/planner/install.sh`。安裝後的狀態是暫停。

1. **GitHub App**：Issues 讀寫，Pull requests、Actions、Contents 唯讀，不設 webhook，只安裝到目標 repo。私鑰放 `/etc/stds-flow/secrets/app-key.pem`，App ID 填入 `control.toml`。App 名稱要和 `environment` 的 `STDS_APP` 相同。
2. **寄信**：密碼放 `/etc/stds-flow/secrets/smtp-password`，其餘填入 `control.toml`。
3. **SSH**：公鑰由安裝程式印出。第一次連線請用另一個管道核對實作機的 host key，再寫入 `/var/lib/stds-ctl/.ssh/known_hosts`。程式不接受未知的 host key。
4. **評分帳號**：分別執行 `sudo -u score-c -i /opt/stds-flow/models/bin/claude` 與 `sudo -u score-x -i /opt/stds-flow/models/bin/codex login` 登入。模型可在 `/etc/stds-score/claude.env`、`codex.env` 以 `SCORE_MODEL=` 指定。
5. **舊系統**：把 `stds_old` 唯讀放到 `/srv/stds_old`，只給 `score-c` 讀取。沒有就刪掉 `control.toml` 的 `legacy`。結果只出現在信件，不進 GitHub，也不影響分數。
6. **備份**：`/etc/stds-flow/backup.env` 填 `BACKUP_RECIPIENT`（age 公鑰）與 `BACKUP_REMOTE`（rclone 目標），再啟用 `stds-flow-backup.timer`。解密金鑰不要放在這台主機。
7. 所有密鑰檔案設為 `0600`，擁有者 `stds-ctl`。密鑰與密碼都不要貼到對話或 issue。

```bash
sudo systemctl restart stds-flow
sudo flowctl register
sudo flowctl doctor
sudo systemctl enable --now stds-flow-watch.timer stds-flow-backup.timer
```

### 權限測試

下列每一項都應該失敗，否則不要切換：

```bash
sudo -u score-c cat /etc/stds-flow/secrets/app-key.pem
sudo -u score-c ls /home/score-x
sudo -u score-x curl --unix-socket /var/lib/stds-restate/stds/ingress.sock http://x/restate/health
sudo -u score-x curl -d '{"op":"unpause"}' http://127.0.0.1:9080/invoke/Project/control
sudo -u score-c python3 -c 'import socket; socket.socket(socket.AF_UNIX).connect("/run/stds-score/codex.sock")'
ssh -i <派工私鑰> <實作機> bash
```

## 日常操作

| 指令 | 用途 |
|---|---|
| `sudo flowctl status` | 八種狀態、目前原因、停派原因 |
| `sudo flowctl pause` / `unpause` | 停止或恢復派工。暫停時仍收回報、分析與看 Review |
| `sudo flowctl preview <單號>` / `preview stop` | 走查原型。通道與舊版相同，使用實作機的 4200 |
| `sudo flowctl dump` | 完整流程資料，含執行識別 |
| `sudo flowctl stats` | 每條規則觸發幾次、工作目錄的占用時間 |
| `sudo flowctl wake` | 立刻看一次，不等下一分鐘 |

需要決定時，工作單會指派給擁有者並寄信。信內連結的留言附有決議格式：

```markdown
<!-- stds:decision ticket=12ab34cd56 result=continue release=H99-12ab34-100 -->
決定內容。
```

- 只認擁有者帳號、晚於問題且沒有被別人編輯的留言。
- `release` 只解除列出的扣住，其他扣住繼續有效。
- `continue` 依現況繼續，`redo` 用新的分支重做。原 PR 仍開著時不會重做，請先關閉。
- 要改需求時，先更新工作單，再留決議。

### 觸發計數

`flowctl stats` 列出所有規則，沒發生過的顯示 0。跑完一兩批後，「一般規則」裡一直是 0 的可以考慮拿掉。「保護用」是當機、漏報和冒充的防線，0 次是正常的，不要因此刪除。

工作目錄的占用時間用來判斷要不要做平行開發：大多在「使用中」才值得，大多「空著，等 Ifan」則先減輕審查。資料遺失後重建時，計數從零開始。

### Restate UI

平常用不到。某張單卡住、`flowctl status` 看不出原因時，從自己的電腦開通道：

```bash
ssh -N -L 9070:/var/lib/stds-restate/stds/admin.sock <可用 root 登入的規劃機>
```

再開 http://localhost:9070 。State 是目前資料，Invocations 是執行紀錄。主流程的紀錄留 1 小時，分析留 1 天。從這裡可以取消執行和改寫狀態，只看不要改，也不要轉到對外的連接埠。用完關掉通道。

### 批次單

標題自訂，內文如下。先開齊工作單，最後才開批次單。

```markdown
<!-- stds:batch v=2 count=3 -->
1. #98
2. #100
3. #127
```

### 評分設定

未達閾值也沒碰到硬規則時直接放行，列進每週一的摘要信。系統不會自動改寫工作單，只增減 `Hold:` 行。

目標 repo 的 `.github/stds-dispatch.toml`，每次分析都重新讀取。沒有這個檔案時使用 `flow/impact.py` 的預設值，欄位寫錯時停下來通知。

```toml
threshold = 4
```

## 出錯時

- **信件「派工流程停住」**：輪詢超過五分鐘沒有完成。看 `journalctl -u stds-flow` 與 `flowctl status`。
- **「是否已送達實作端無法確定」**：先到實作機用 `stds-q status` 與 Paseo 確認現場。系統不會重送。
- **「工作目錄無法交還」**：有未提交或未推送的內容。處理後下一輪自動繼續。
- **升級**：先 `flowctl pause`，重跑安裝程式，`systemctl restart stds-flow`，再執行 `flowctl register`。

### 還原備份

備份不含簽章金鑰，內容一律是暫停狀態。先在保有 age 金鑰的電腦解密，再用 `deploy/planner/restore-check.sh <檔案.tar>` 隔離檢視，它沒有網路，也無法呼叫正式服務。

確定要還原：停止 `stds-flow` 與 `stds-restate`，把現有 `/var/lib/stds-restate` 改名保留，放回備份內容並恢復擁有者 `restate`，啟動後保持暫停。核對 `flowctl status` 與 GitHub 後才恢復派工。備份之後新增的扣住寫在 GitHub，仍然有效。

### 沒有可用備份

停止服務，把資料目錄改名保留，啟動空的 Restate，執行 `flowctl register` 後執行 `flowctl rebuild`。它依批次、工作單、PR 與實作機的紀錄重建大致階段。所有進行中的工作會變成問題等擁有者確認，不會自動續做，也不會解除任何扣住。

## 測試

```bash
pip install -r requirements-flow.txt
RESTATE_SERVER=/path/to/restate-server python3 -B -m unittest -q
```

`test_flow_restate.py` 啟動真的 Restate 1.8.2，GitHub、Paseo、模型與信件為模擬。沒有 `restate-server` 時會略過，因此確認結果時要看是否有 skipped。
