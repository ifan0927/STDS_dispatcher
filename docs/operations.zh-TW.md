# 舊版 Q：安裝與操作

[English](operations.md) · 繁體中文

> 這是舊版的說明，只供查閱。正式的 STDS 已改用流程 2.1，請看[派工流程 2.1](flow.zh-TW.md)。兩版不可同時派工，不要照這份文件啟用舊版。
>
> 以這份繁體中文版為準。修改時，請在同一個 PR 更新英文版。

這個套件安裝在執行 agent 的主機，使用 Python 3.12 標準函式庫、Git、GitHub CLI、Paseo 與 systemd。每分鐘讀一次 GitHub，從已核准的單中選一張，啟動或續接 coordinator。所有工作共用同一份 checkout。

coordinator 的行為規則在 [STDS PR #121](https://github.com/ifan0927/STDS/pull/121)。這裡只包含實作主機的派工程式，不包含規劃端的輪詢器。

## 第一次安裝

先確認沒有舊版 dispatcher、手動 coordinator 或其他程序正在使用 checkout。以原本執行 Paseo 的使用者操作。使用者必須能透過 systemd 使用者管理器執行服務，登出後要繼續運作時需已啟用 linger。預覽需要現有 STDS 開發環境及 Docker。

請核對 GitHub CLI 和 Git 的認證均使用機器帳號。程式驗證 gh 帳號與 origin 讀寫網址。Git 的憑證助手由主機管理，沿用既有的 gh auth setup-git。不要把任何 token 複製到設定檔或命令列。

解壓後在套件目錄執行以下命令。

```bash
bash install.sh
export PATH="$HOME/.local/bin:$PATH"
Q doctor
Q status
Q probe 97
loginctl show-user "$USER" -p Linger
```

安裝先跑離線測試，再安裝到使用者家目錄並重載 unit 定義。首次安裝預設暫停，timer 尚未啟動。重裝保留設定及狀態。doctor 和 probe 僅讀取資訊，不建立分支、不改 label、不發訊息。暫停期間或尚未貼 ready 時，probe 會如實列出原因。probe 不保證輪到該單，正式取單時會再查一次。

| 檔案 | 用途 |
|---|---|
| ~/.local/bin/Q | 派工程式入口。開場訊息會把絕對路徑交給 coordinator |
| ~/.local/share/stds-dispatcher/ | 程式本體，放在 STDS 之外 |
| ~/.config/stds-dispatcher/config.toml | 執行檔絕對路徑、模型、模式、篩選單號、逾時 |
| ~/.config/stds-dispatcher/environment | 安裝時的 PATH，供 systemd 及預覽的子程序使用 |
| ~/.local/state/stds-dispatcher/state.json | 狀態、保存 SHA、未答提問與待辦操作。目錄權限 0700，檔案 0600 |
| ~/.config/systemd/user/stds-dispatcher.* | 每分鐘輪詢的使用者服務與 timer |

### 只試一張單

在 config.toml 將原本的 `allowlist = []` 改為例如 `allowlist = [97]`。空陣列代表不限制單號。只限制新取單，掛起的 run 仍會續做。這項限制不會核准 issue，仍需由擁有者或規劃端以擁有者帳號加上 ready，並滿足所有相依。若要一起跑 #97 與 #99，須將兩張都納入允許清單，且兩張都要個別核准。

確認試跑範圍之後，下列命令會啟動真實派工，之後可能推工作分支、改派工 label、張貼問題、啟動及續接 agent、將符合條件的草稿 PR 轉為可審閱。

```bash
Q unpause
systemctl --user enable --now stds-dispatcher.timer
systemctl --user list-timers stds-dispatcher.timer
journalctl --user -u stds-dispatcher.service -n 30 --no-pager
```

想立刻跑一輪可用 `Q tick`。每次執行都會取得同一把鎖。新分支從快轉後的 dev 建立，名稱為 `issue/<單號>-<run 前 8 碼>`。第一次推送用預期遠端不存在的空租約，若同名遠端分支已存在就拒絕，無法覆寫它。核對 SHA 後才啟動新 coordinator。

### 通知擁有者

label 變更不會產生 GitHub 通知，所以進入 needs-owner、in-review 或 failed 時，程式會把 issue 指派給擁有者，離開時取消。從審閱變成失敗會重新指派，再通知一次。needs-planning 由規劃端通知，不指派。指派失敗不影響派工，下一輪會重試。

擁有者在 GitHub 手機 app 開啟 Assigned 推播即可，指派給自己的 issue 就是待辦清單。

### 暫停、維護與救援

- `Q pause` 停止取新單和續派。當前工作繼續，輪詢仍接收回報、更新 CI、Review、狀態和決議。完全停止輪詢可用 `systemctl --user disable --now stds-dispatcher.timer`，這不會終止目前的 agent。升級前先停止 timer、等當輪結束，再重跑安裝。
- `Q status` 顯示 checkout 占用者、ready 清單、待答 ticket、等待條件、預覽與 failed 原因。ready 清單僅顯示 label，未篩除不符合條件的單。halt 是異常關閉或合併造成的停派。orphaned 表示有派工 label 卻無本機紀錄，先查狀態備份與現場。
- `Q adopt <run>` 適用於已知 PR 經 Update branch 改變 SHA。核對 PR、分支、session 和現場，只允許快轉。重新等 CI 或新的草稿 Review，不代替本人放行。
- `Q drop <run>` 由維護者放棄管理，保留分支及 PR。仍有寫入者、髒目錄或占用者有未保存進度時會拒絕。處理完再重新貼 ready，舊事件不得重用。若現有 PR 仍連結該單，派工程式不重開。
- `failed + blocking` 需先由人確認現場並妥善保存。程式不自動清理、stash、還原或刪除。不要砍掉 state.json 解鎖。
- 其他人使用的 OS 身分與機器帳號若跟派工程式相同，本機指令無法提供身分隔離。請保留原有分支保護及本人合併流程。

## 走查、審核和預覽

測試先行和原型走查都用 GitHub 的草稿 PR Review。請選 Comment，送出純文字 `/tests-ok` 或 `/prototype-ok`。一般 issue 留言不能放行。Request changes 會退回修改。等人工關卡期間，一般有文字的 Review Comment 也按規格視為退回，建議使用 Request changes 和明確的 review thread。首次交付保持草稿，由程式核對三個 job 後轉正式。最後仍由擁有者 Approve 並合併至 dev，PR 要有有效的關單連結，例如獨立一行 `Closes #97`。

- `Q preview <run>` 只預覽等待擁有者走查的原型。正在做別張單時先排隊，空閒後優先啟動。立即啟動時命令會等本機 4200 回應。已排隊時，稍後用 Q status 查看 preview.status 是否為 ready。
- `Q preview stop` 取消排隊或停止預覽。發出對應 Review 或超過兩小時也會停。systemd 使用獨立的程序群組，先停前後端再執行 make dev-down，無法確認停止或工作目錄髒掉就保留現場。
- 在能以 SSH 連到主機的電腦上可用 `ssh -N -L 4200:localhost:4200 <host>`，再開啟 http://localhost:4200 。不需要開放公開連接埠。預覽執行該分支的 Makefile 及本機 migration，請只使用專用開發環境。

## Coordinator 指令

只對當前占用者接受回報。成功是已受理，coordinator 必須結束當回合，等下一輪檢查所有寫入者都停止才會交還 checkout。每個 run 對應一個 coordinator，原 session 遺失或不唯一時不會自動重建。

```bash
Q ask --file question.json
Q checkpoint "$RUN" tests "$PR"
Q checkpoint "$RUN" prototype "$PR"
Q pr "$RUN" "$PR"
Q fail "$RUN" --file reason.txt
```

ask 和 fail 也可從 stdin 讀取。以下 JSON 是格式示意，單號、run 與 SHA 必須換成該次實際值。只有去敏後的問題會公開貼到 GitHub。工具能攔截部分常見憑證，無法判斷所有客戶資料。

```json
{
  "issue": 100,
  "run": "aa11bb22cc33dd44",
  "revision": "1234567890123456789012345678901234567890",
  "kind": "decision",
  "question": "超出範圍的輸入要如何處理？",
  "evidence": "目前驗收條件沒有這個案例。",
  "impact": "影響輸入驗證與測試。",
  "suggested": "先拒絕該輸入。"
}
```

kind 可為 decision、split 或 blocked。每個文字欄位最多 1600 字。規劃端回覆格式依第 7 節，每則問題有不同 ticket。每張單同時只有一個未答問題。無效回覆只對同一留言 ID 說明一次。規劃端必須自行落實擁有者授權。

## 維護及測試

```bash
python3 -B -m unittest -q
python3 -B -m unittest -v test_git_flow test_dispatcher
```

完整測試所需為 Python 3.12、Git 與可用的本機 loopback，不需要登入。真實 Git 測試只推到暫存目錄內自己建立的 bare repo。測試不會執行專案程式、啟動真實 agent 或呼叫線上 GitHub。詳見 [驗收與限制](../VERIFICATION.md)。
