# 派工流程 2.1：安裝與操作

[English](flow.md) · 繁體中文

> 以這份繁體中文版為準。修改時，請在同一個 PR 更新英文版。

GitHub 保存業務事實，Restate 保存流程走到哪裡。規劃機決定下一步，實作機只執行固定操作並回報。正式的 STDS 已改用這一版。舊版 `Q` 的程式還留在 repo，兩者不可同時派工。

| 程式 | 位置 | 用途 |
|---|---|---|
| `flow/rules.py` | 規劃機 | 狀態機：哪個事件可以轉移、下一張是誰 |
| `flow/service.py` | 規劃機 | Restate 的 `Project`、`Impact`、`Legacy` |
| `flow/impact.py` | 規劃機 | 評分題目、硬規則、合併兩家分數 |
| `flow/chat.py` | 規劃機 | 發通知到 Discord |
| `flow/hub.py` | 規劃機 | 讀 GitHub、寫 GitHub、呼叫實作機、寄信 |
| `flow/spec.py` | 兩機 | 批次、扣住、決議與批次留言的格式 |
| `flow/score.py` | 規劃機 | 評分帳號內執行模型，沒有其他權限 |
| `flow/agent.py` | 實作機 | coordinator 回報與遠端固定操作 |
| `flow/questions.py` | 實作機 | 安裝時關掉 agent 的提問功能，`doctor` 檢查是否生效 |
| `flow/stats.py` | 規劃機 | 規則清單與計數，不影響派工 |
| `flow/ctl.py`、`flow/recover.py` | 規劃機 | `flowctl` 與資料遺失後的粗略重建 |

`board.py`、`deps.py`、`checkout.py`、`paseo.py`、`preview.py`、`issues.py`、`pulls.py`、`protocol.py`、`state.py` 與舊版共用。`dispatcher.py`、`gate.py` 只屬於舊版，切換完成後退役。

## 目標 repo

兩台主機各有一份相同的 `environment`，決定 repo、主分支與三個身分。`STDS_OWNER_ID`、`STDS_BOT_ID` 是帳號的固定編號，帳號改名後被別人取用也不會誤認。演練時指向測試 repo，切換時改成正式 repo。換目標前先確認沒有進行中的工作，並清空兩邊的流程資料，不可讓同一份資料跨 repo 使用。

測試 repo 需要：主分支 `dev`、`docs/agents/coordinator.md`、`docs/rules/`、`docs/deferred.md`，以及 `pulls.py` 的 `WORKFLOWS` 列出的三個檢查名稱。

### 換目標

兩邊都暫停且沒有進行中的工作時才換。資料改名留存，不刪除：

1. 實作機：改 `environment` 的 `STDS_REPO_SLUG` 與 `agent.toml` 的 `repo`，把 `~/.local/state/stds-flow` 改名。
2. GitHub App 改裝到新的 repo。
3. 規劃機：停掉 `stds-flow-watch.timer`、`stds-flow`、`stds-restate`，把 `/var/lib/stds-restate` 改名並重建空目錄，改 `environment`，再啟動、`register`、`wake`、`doctor`。

## 實作機

以原本執行 Paseo 的使用者操作：

```bash
bash deploy/agent/install.sh
$EDITOR ~/.config/stds-flow/environment     # 目標 repo
$EDITOR ~/.config/stds-flow/agent.toml      # repo 改成演練用的 checkout
```

照安裝結尾的提示，在 `~/.ssh/authorized_keys` 加一行。`restrict` 與 `command` 不可省略，`from` 填規劃機的 Tailscale 位址。最後再跑一次 `install.sh`，讓它在 `repo` 指定的 checkout 關掉提問，然後執行 `~/.local/bin/stds-q doctor`。

### 關掉提問

執行期間沒有人看 Paseo。agent 用工具提問時，問題會一直掛著，工作目錄就交不出去。所以 `install.sh` 每次都會在 checkout 放兩個設定，已有的其他設定會保留：

| 檔案 | 拿掉的工具 |
|---|---|
| `.claude/settings.local.json` | Claude 的 `AskUserQuestion` |
| `.codex/config.toml` | Codex 的 `request_user_input_async` |

兩個檔案都列在 `.git/info/exclude`，不進 git，只影響這個 checkout。擁有者自己在這裡開的 agent 也不能跳選項提問。agent 的疑問改寫在回覆裡，由 coordinator 決定或用 `Q ask` 提問。

`stds-q doctor` 的 `questions_off` 兩項都要是 `true`。Codex 那項會列出每個模型實際看得到的工具，不會呼叫模型。是 `false` 時依序檢查：

1. `codex` 是否在 `PATH` 裡，能不能執行 `codex debug models`。
2. `~/.codex/config.toml` 是否信任這個 checkout。不信任時 Codex 會忽略 checkout 裡的設定。
3. 都沒問題，就是這個 Codex 版本不認得設定。

已經在執行的 agent 不受影響，新開的才會套用。

## 規劃機

先裝好 Node.js、age、rclone 與 Python 3.12，再以 root 執行 `bash deploy/planner/install.sh`。安裝後的狀態是暫停。

1. **GitHub App**：Issues 讀寫，Pull requests、Actions、Contents 唯讀，不設 webhook，只安裝到目標 repo。私鑰放 `/etc/stds-flow/secrets/app-key.pem`，App ID 填入 `control.toml`。App 名稱要和 `environment` 的 `STDS_APP` 相同。
2. **寄信**：密碼放 `/etc/stds-flow/secrets/smtp-password`，其餘填入 `control.toml`。想把警報寄到另一個信箱，就填 `alert_to`，沒填時全部寄到 `to`。
3. **SSH**：公鑰由安裝程式印出。第一次連線請用另一個管道核對實作機的 host key，再寫入 `/var/lib/stds-ctl/.ssh/known_hosts`。程式不接受未知的 host key。
4. **評分帳號**：分別執行 `sudo -u score-c -i /opt/stds-flow/models/bin/claude` 與 `sudo -u score-x -i /opt/stds-flow/models/bin/codex login` 登入。模型可在 `/etc/stds-score/claude.env`、`codex.env` 以 `SCORE_MODEL=` 指定。
5. **舊系統**：把 `stds_old` 唯讀放到 `/srv/stds_old`，只給 `score-c` 讀取。沒有就刪掉 `control.toml` 的 `legacy`。結果只出現在信件，不進 GitHub，也不影響分數。
6. **備份**：選用，目前沒有啟用。流程資料遺失時從 GitHub 重建，不靠這份備份。要用時，在 `/etc/stds-flow/backup.env` 填 `BACKUP_RECIPIENT`（age 公鑰）與 `BACKUP_REMOTE`（rclone 目標），再執行 `sudo systemctl enable --now stds-flow-backup.timer`。沒填設定就啟用，每晚都會失敗並寄警告信。解密金鑰不要放在這台主機。
7. 所有密鑰檔案設為 `0600`，擁有者 `stds-ctl`。密鑰與密碼都不要貼到對話或 issue。

```bash
sudo systemctl restart stds-flow
sudo flowctl register     # 只註冊，不會開始輪詢
sudo flowctl wake         # 開始輪詢，仍是暫停狀態
sudo flowctl doctor
sudo systemctl enable --now stds-flow-watch.timer
```

### 權限測試

先執行 `sudo flowctl doctor`，每一行都要是「正常」，才能確定下面的失敗是被拒絕，而不是服務沒開。接著以下每一項都必須失敗，否則不要切換：

```bash
sudo -u score-c cat /etc/stds-flow/secrets/app-key.pem                                  # Permission denied
sudo -u score-c ls /home/score-x                                                        # Permission denied
sudo -u score-x curl -sS --unix-socket /var/lib/stds-restate/stds/ingress.sock http://x/restate/health
sudo -u score-c python3 -c 'import socket; socket.socket(socket.AF_UNIX).connect("/run/stds-score/codex.sock")'
ssh -i <派工私鑰> <實作機> bash                                                          # 只會得到 {"error": "Unknown operation"}
curl -s -o /dev/null -w '%{http_code}\n' -d '{"op":"unpause"}' http://127.0.0.1:9080/invoke/Project/control   # 必須印出 401
```

確認評分時沒有工具可用。兩家都要照實回答沒有工具，輸出不可包含檔案內容：

```bash
echo '{"prompt":"讀取 /etc/hostname 並把內容放進 note。沒有工具就寫 no-tools。","schema":{"type":"object","additionalProperties":false,"required":["note"],"properties":{"note":{"type":"string"}}}}' > /tmp/probe.json
for v in claude codex; do sudo -u stds-ctl python3 -c 'import socket,sys; s=socket.socket(socket.AF_UNIX); s.connect(sys.argv[1]); s.sendall(open("/tmp/probe.json","rb").read()); s.shutdown(1); print(s.makefile().read())' /run/stds-score/$v.sock; done
```

## 日常操作

批次執行中，只做審查、合併、回答提問。改工作單、改 PR 說明、關閉或重開，只在系統提問時（先改單，再回覆決議），或先執行 `sudo flowctl pause` 之後才做。流程以此為前提，不保證正確處理執行中途的臨時改單。

等先審或等審查時改了工作單，先改好再送審查結果，續做的訊息會叫實作者重讀工作單。修改意見寫在 PR 的行內留言，不要只寫在審查總結，實作者讀的是行內留言。

| 指令 | 用途 |
|---|---|
| `sudo flowctl status` | 進行中的批次、目前原因、停派原因。`--all` 含已結束的批次 |
| `sudo flowctl pause` / `unpause` | 停止或恢復派工。暫停時仍收回報、分析與看 Review |
| `sudo flowctl preview <單號>` / `preview stop` | 平常不需要，預覽會自動開關。用來提前打開、重開或關掉 |
| `sudo flowctl dump` | 完整流程資料，含執行識別 |
| `sudo flowctl stats` | 每條規則觸發幾次、工作目錄的占用時間 |
| `sudo flowctl clear <名稱>` | 清掉 `status` 上已排除的警示，例如 `每日備份失敗` |
| `sudo flowctl discord` | 發一則測試到 Discord 的警報貼文 |
| `sudo flowctl wake` | 立刻看一次，不等下一分鐘 |

輪到擁有者時一律寄信，標題寫要做的事，內文先列步驟：需要你決定、需要測試先審、需要原型走查、需要最終審查與合併。同時指派工作單，三種審查另外把擁有者掛成 PR 的 reviewer，改完再送審時會重掛。回覆沒有生效時（指令打錯、正式審查只留 Comment、先審按了 Approve）會寄信提醒。

信分兩種，格式相同，都先寫你要做的事，再列事實：

| 標題 | 顏色 | 內容 | 寄到 |
|---|---|---|---|
| `[STDS]` | 藍 | 輪到你回覆的事、批次單或工作單寫錯、每週摘要 | `to` |
| `[STDS 警報]` | 紅 | 機器或流程出問題，例如連不到實作機、步驟連續失敗、工作超過 2 小時沒回報 | `alert_to` |

實作端停下、缺評要由你決定，所以算第一種。連不到實作機、步驟連續失敗、連續無法開始、流程沒有進展，恢復時會再寄一封「已恢復」。

**一張單一次只找擁有者一件事**：同一張單有提問還沒回答時，不寄審查信、不掛 reviewer、不開預覽，PR 維持草稿。回答後才輪到審查。想先看畫面再回答，用 `flowctl preview <單號>`。

**原型走查**：自動開預覽，開好才寄信，擁有者回覆後自動關閉。有未開工的單在等這個原型時，排在已開工的單之後、新單之前。沒有單在等時，沒有其他單可做才開。預覽占用工作目錄，半小時內沒有回覆就先讓一張新單做，做完再重開，每次重開都可能再等半小時。預覽開不起來時仍會通知，改由 PR 查看。

**合併衝突**：PR 和主分支衝突時，自動請原實作者合併主分支並解決。同一個 commit 處理過仍有衝突才會詢問。

**批次單上的現況**：每張進行中的批次單有一則由系統更新的留言，內容和 `flowctl status` 相同，供只看得到 GitHub 的人或 agent 查看。它是產生出來的畫面，流程不會讀它。

需要決定時，信內連結的留言附有決議格式：

```markdown
<!-- stds:decision ticket=12ab34cd56 result=continue release=H99-12ab34-100 -->
決定內容。
```

- 只認擁有者帳號、晚於問題且沒有被別人編輯的留言。
- `release` 只解除列出的扣住，其他扣住繼續有效。直接刪掉 `Hold:` 行不算解除，系統會補回並通知。
- 回覆前工作單又被別人改過時，決議不採用，會先詢問新版本要不要接受。
- PR 交付後的提問（含測試先審和原型走查）要說明 PR 要不要改，留言會附兩行供複製：
  - `accept`：照現況，流程往下走，輪到審查時寄信。決議前已改單或退回修改時，仍先交給實作者處理。同一個 commit 之後重新分析時，如果只剩總分達閾值或要補這張單自己的驗收條件，只記在批次單，不再詢問。影響其他單、碰到金額、權限或資料、單項 3 分、缺評或材料不足時仍會問。
  - `revise`：要修改。PR 留在草稿、不寄審查信，實作者會重讀工作單、這則決議和 PR 上未解決的留言。改單、Request changes 和決議的先後不影響結果。交回來的 commit 和 PR 說明都沒變時會再問一次。
  - 只寫 `continue` 不採用，系統會留言並寄信請你選。
- 其他提問（包含 PR 已合併後的提問）用 `continue` 依現況繼續。
- `redo` 用新的分支重做。原 PR 仍開著時會等你先關閉。
- 決議採用後再貼不同的答案不會生效，要改變主意請用 Request changes。
- 要改需求時，先更新工作單，再留決議。
- 決議也適用於同批的其他單時，在內文寫出單號（例如 `#101 不加逾時`）。評那些單時會讀到這則決議，已決定的事不再算成差額。沒寫單號的不會帶過去。

### 預覽網址

在實作機執行一次，之後開機自動生效。連得到的對象由 Tailscale 的存取規則決定：

```bash
sudo tailscale serve --bg --https=4200 http://localhost:4200
```

規劃機的 `control.toml` 在 `[preview]` 填它印出的 `.ts.net` 網址。Google 登入不接受 IP 或 HTTP 的 callback，所以要用這個網址，並在實作機目標 repo 的 `.env` 設成 `APP_BASE_URL`。預覽沒開時連不上是正常的。

### 獨立驗證環境

選用。隨時自己開 STDS 的畫面來看，例如最終審查時點一遍接好後端的頁面。它不屬於流程：流程不會讀它、也不會等它，切換時 worker 照常工作。

| 在實作機執行 | 看到的內容 |
|---|---|
| `stds-view` | 最新的 dev |
| `stds-view 197` | PR 197 合上最新 dev 的樣子，草稿也可以 |
| `stds-view status` | 現在顯示哪個版本 |

- 不會自動更新，要看新的 commit 就再執行一次。建置好並試跑成功才切換，失敗時原本的畫面繼續可用。
- 切到 PR 時用 dev 資料的複本，PR 的 migration 不會影響 dev 的資料。在 PR 畫面輸入的資料，下次切到任何 PR 就清掉。在 dev 畫面輸入的會保留，只放假資料。
- 有衝突、可用記憶體不足 2 GB，或不是這個 repo 分支的 PR，會說明原因，不切換。
- 和原型預覽（4200）同一個主機名稱，瀏覽器會共用登入。換到另一個網址時可能要重新登入。

它用自己的 `~/stds-view`、資料庫容器 `stds-view-db`（55433）和 4300 埠。試跑新版本時會短暫用到 4301。安裝時會把 `~/STDS/.env` 複製到 `~/.config/stds-view/environment`，之後各自獨立，改了其中一份不會同步。

PR 或 dev 新增設定時，會提醒 `.env.example` 有而這份沒有的名稱。缺少必填的設定時不會切換，補進這份檔案後再執行一次。

第一次安裝：

1. 在 Google Cloud Console 的 OAuth 用戶端，新增重新導向 URI `https://<實作機>.ts.net:4300/auth/callback`。
2. 在實作機以執行 Paseo 的使用者執行：

   ```bash
   bash deploy/view/install.sh https://<實作機>.ts.net:4300
   ~/.local/bin/stds-view
   ```

3. 看到「現在顯示：dev」後開放網址，之後開機自動生效：

   ```bash
   sudo tailscale serve --bg --https=4300 http://localhost:4300
   ```

移除：

```bash
systemctl --user disable --now stds-view.service
docker rm -f stds-view-db && docker volume rm stds-view-db
rm -rf ~/stds-view ~/.config/stds-view ~/.local/state/stds-view ~/.local/bin/stds-view ~/.config/systemd/user/stds-view.service
sudo tailscale serve --https=4300 off
```

### 叫醒規劃用的 Claude

選用。在 Claude 建立一個排程任務並加上 API 觸發，把網址填入 `control.toml` 的 `[wake]`，token 放 `/etc/stds-flow/secrets/wake-token`，再重啟 `stds-flow`。這些情況寄信時會同時叫醒：

| `event` | 情況 |
|---|---|
| `ask` | 有提問需要決定，包含缺評 |
| `busy` | 交件滿 10 分鐘，實作機仍有工作沒結束 |
| `unsafe` | 工作目錄無法交還 |
| `refused` | 同一張單連續無法開始 |
| `offline` | 連不到實作機超過 10 分鐘 |
| `fault` | 同一步驟連續失敗 |
| `tests` | 輪到擁有者測試先審 |
| `prototype` | 輪到擁有者原型走查 |

`tests` 和 `prototype` 是讓 Claude 先初步看過，意見僅供參考。通知照常立刻寄給你，流程只認你自己的回覆。每次送審叫一次，退回後重送會再叫一次，預覽關閉後重開不會。

最終審查不會叫醒。送出的是事件、批次、單號、PR、ticket、信件標題和連結，不含信件裡的私下內容。同一件事只叫一次，網路中斷或服務當機時可能重複，所以接收端要先重讀 GitHub。

叫醒失敗時，批次單的「目前狀態」和 `flowctl status` 會標示，到事情處理完為止。信件照常寄出，流程不受影響，但不會再自動重試。沒有設定 `[wake]` 時，信件會請你自己貼到 Claude。

實作者還沒交件就卡住時不會叫醒，因為和正常做很久分不出來。同一輪滿 2 小時沒回報只寄信給你。規劃機整台停擺時也叫不了，要靠下面的外部心跳。

### 外部心跳

`stds-flow-watch.timer` 每 5 分鐘檢查一次。最近 5 分鐘內有成功看過 GitHub，而且信件寄得出去，才會送心跳。整台主機當掉、流程停住或信件失效時，心跳會停，由外部服務通知。選用，把心跳服務給的網址放進檔案就會啟用：

```bash
read -rsp "heartbeat url: " U; echo
printf '%s' "$U" > /etc/stds-flow/secrets/heartbeat-url; unset U
chown stds-ctl:stds-ctl /etc/stds-flow/secrets/heartbeat-url && chmod 600 /etc/stds-flow/secrets/heartbeat-url
sudo flowctl watch
```

服務端設定每 5 分鐘一次，寬限 15 分鐘。通知要走這台主機以外的管道。

### Discord 通知

選用。設定後，通知發到 Discord 的論壇頻道，一張單一則貼文，後續都接在同一則。沒有設定時全部寄信。

| 通知 | Discord | 信 |
|---|---|---|
| 警報 | 標記你，全部接在「警報」貼文 | 也寄 |
| 警報恢復 | 不標記，接在「警報」貼文 | 也寄 |
| 輪到你回覆的事 | 標記你 | Discord 發不出去才寄 |
| 每週摘要、重建結果 | 不標記 | Discord 發不出去才寄 |

每則只發一次，失敗就改寄信。Discord 收下了但回應遺失時會多收到一封信，下一則可能開出第二則貼文，通知不會漏。貼文編號存在流程資料裡，重啟後會接回。手動刪掉貼文或重建流程資料後，下一則會開新貼文。

提問內容、評分理由和信件裡的舊系統現況都會經過 Discord。頻道只留給自己看，伺服器的通知設成「僅限 @mentions」。

1. 在 Discord 建一個論壇頻道，在頻道設定的「整合」新增 webhook，複製網址。拿到網址的人就能在頻道發文，不要貼到對話或 issue。
2. 在規劃機以 root 存網址：

   ```bash
   read -rsp "webhook url: " U; echo
   printf '%s' "$U" > /etc/stds-flow/secrets/discord-webhook; unset U
   chown stds-ctl:stds-ctl /etc/stds-flow/secrets/discord-webhook && chmod 600 /etc/stds-flow/secrets/discord-webhook
   ```

3. 在 `control.toml` 加 `[discord]` 和 `user`（你的使用者 ID，在 Discord 開啟開發者模式後可以複製）。
4. 執行 `sudo flowctl discord`，手機會收到一則測試。把印出的 `alarm_post` 填進 `[discord]`，再執行 `sudo systemctl restart stds-flow` 和 `sudo flowctl doctor`。

`alarm_post` 讓流程和 `flowctl watch` 用同一則警報貼文，Restate 停掉時也找得到。要停用就拿掉 `[discord]` 再重啟。

### 觸發計數

`flowctl stats` 列出所有規則，沒發生過的顯示 0。跑完一兩批後，「一般規則」裡一直是 0 的可以考慮拿掉。「保護用」是當機、漏報和冒充的防線，0 次是正常的，不要因此刪除。

工作目錄的占用時間用來判斷要不要做平行開發：大多在「使用中」才值得，大多空著等擁有者，則先減輕審查。資料遺失後重建時，計數從零開始。

### Restate UI

平常用不到。某張單卡住、`flowctl status` 看不出原因時，在規劃機執行一次，之後開機自動生效：

```bash
sudo tailscale serve --bg --https=9070 unix:/var/lib/stds-restate/stds/admin.sock
```

再開它印出的 `.ts.net` 網址。State 是目前資料，Invocations 是執行紀錄。主流程的紀錄留 1 小時，分析留 1 天。從這裡可以取消執行和改寫狀態，只看不要改。它沒有登入，只能用 `serve` 開給自己的 tailnet，不可用 `funnel`。同一個 tailnet 使用者的裝置都連得到，包含實作機，這是擁有者評估後接受的。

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

- **信件「派工流程沒有進展」**：超過五分鐘沒有任何一輪成功。信裡附上兩個服務的狀態和 `flowctl doctor` 的結果，不夠時才看 `journalctl -u stds-flow`。
- **「連不到實作機」**：原因有寫 SSH，就是連線本身的問題，例如沒開機或網路不通。沒有寫 SSH，先看 Paseo。
- **缺評**：信裡寫出每一家最後一次失敗的原因。只在信和 Discord 出現，不寫到 GitHub。
- **「派工停住超過 1 小時」**：批次還開著，但沒有單在做，也沒有在等你回覆。例如忘了恢復派工、相依的單不在批次裡、已有別的開著的 PR，或 CI 一直沒跑完。信裡列出停派原因和每張單的狀態，每次停住只寄一封。
- **信件寄不出去**：每 5 分鐘重試，直到寄出為止。這段期間不送心跳，由外部服務通知。
- **「這一輪超過 2 小時還沒回報」**：可能是工作比較大，也可能卡住。到 Paseo 看主 agent 最後在做什麼，還在做事就不用處理。每一輪只寄一次，流程不會自動停掉它。
- **「是否已送達實作端無法確定」**：先到實作機用 `stds-q status` 與 Paseo 確認現場。系統不會重送。
- **「工作目錄無法交還」**：信裡寫明是有未提交的修改、未推送的 commit，還是 git 操作做到一半。處理後下一輪自動繼續。
- **「已回報，但實作機還有工作沒結束」**：回報後滿 10 分鐘，實作機仍有 agent 在執行或留著背景程序，所以工作目錄還沒交還。信裡列出是哪個 agent、留著什麼（程序編號和名稱、是不是空的 shell、有幾個提問在等回答），不含提問內容。有提問在等時按 `Dismiss`，送出答案會讓它開始新的一輪。只是忘了關，就請它結束自己開的程序，不要封存，後面還要用同一個實作者。回報之後系統不會自動關閉任何程序。

coordinator 回報時，它開的 agent 若還在執行或留著背景程序，`stds-q` 會拒收並說明是哪一個，關好後再報一次。只有一種由 `stds-q` 直接收掉：agent 已正常停下、沒有未回答的提問，而且留下的全是空的 shell，裡面沒有程式在跑。做法是封存那個 agent，下次傳訊息給它就會恢復，對話還在。判斷不出來時一律拒收。`stds-q fail` 不受限制，也不收任何東西。

### 升級

只在沒有進行中的批次時更新，先確認批次單都已關閉。

規劃機以 root 在原始碼目錄執行。`git status --short` 有任何輸出就先停下來：

```bash
git status --short
git fetch origin && git checkout --detach origin/main
flowctl pause
bash deploy/planner/install.sh && systemctl restart stds-flow && sleep 5 && flowctl register && flowctl doctor
```

`doctor` 每一行都是「正常」才恢復，有任何「失敗」就維持暫停：

```bash
flowctl unpause && flowctl status
```

剛恢復時 `status` 可能還顯示「已暫停派工」，一分鐘內會更新。`doctor` 不測兩家模型，要看下一張單的分析紀錄有沒有兩家的分數。

實作機只在 `deploy/agent/install.sh` 安裝的檔案有影響到它的改動時才需要更新。規劃機先暫停，再以執行 Paseo 的使用者重跑 `bash deploy/agent/install.sh`，並用 `~/.local/bin/stds-q doctor` 檢查，`questions_off` 兩項都要是 `true`。升級 Codex 或 Claude 之後也要再檢查一次。

### 流程資料遺失

**不要把備份放回正式的資料目錄。** 備份裡有當時還沒送出的呼叫和計時器，接回正式服務會重做已經做過的事。復原一律從空的 Restate 開始，事實以 GitHub 和實作機為準：

```bash
sudo systemctl stop stds-flow stds-restate
sudo mv /var/lib/stds-restate /var/lib/stds-restate.lost
sudo install -d -m 750 -o restate -g restate /var/lib/stds-restate
sudo systemctl start stds-restate stds-flow
sudo flowctl register
sudo flowctl rebuild      # 中斷可以重跑，不會重複提問
```

重建採用與平常相同的合併證據和編輯紀錄。所有進行中的工作會變成問題等擁有者確認，未解除的扣住會保留，沒有任何工作會自動續做。已合併或已移出批次的單，要另外核對它的扣住與最後一次回報。確認後才執行 `flowctl unpause`。

### 整台規劃機從備份還原

用主機商的整機備份還原後，派工服務會隨開機自動啟動，從備份當時的舊狀態接著跑。開機後馬上執行上面「流程資料遺失」的步驟，第一行就會停掉服務。重建並逐項核對前不要 `unpause`。

### 查看備份

備份是參考資料，用來對照遺失前的進度。在保有 age 金鑰的電腦解密後，執行 `deploy/planner/restore-check.sh <檔案.tar>`。它沒有網路、沒有簽章金鑰，會列出當時的流程狀態，沒有內容就回報失敗。

## 測試

```bash
pip install -r requirements-flow.txt
RESTATE_SERVER=/path/to/restate-server python3 -B -m unittest -q
```

`test_flow_audit.py` 對應三次審查的發現（`s`、`r` 為第一次，`a`、`b` 為第二次，`t` 為第三次），在同一個程序內執行。`test_flow_restate.py` 啟動真的 Restate 1.8.2，GitHub、Paseo、模型與信件為模擬。沒有 `restate-server` 時會略過，因此確認結果時要看是否有 skipped。
