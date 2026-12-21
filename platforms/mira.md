# 平台：mira（`runtime.platform: mira`）

Mira 是桌面 App，每個幫手是側欄裡的一個對話。`tools/platform_ctl.py` 用 `mirasim ui-cli` 操作它；加 `--dry-run` 只印不跑。

## 7 個動作

| 動作 | 實際做法 |
|---|---|
| spawn | `prompt --cwd --agent --model --effort --timeout 15000` 開新對話，過了 15 秒就讓它在背景跑 |
| wait_any | 輪詢 sessions（`.yunstack/state/runtime.json`）裡每個對話的狀態，有任一個新結算就回（背景） |
| wait_done | 輪詢指定對話，結算且最後回覆有單獨一行完成標記才算完成 |
| read | 讀最後一輪的回覆（`history`）；還在跑就讀目前文字（`watch`） |
| send | 先確認對話存在，再 `send --session` |
| broadcast | 對 sessions（`.yunstack/state/runtime.json`）每個沒封存的對話 send |
| archive | 還在跑就先 `stop`，再 `session archive`；不刪 |
| rotate | 開新對話當新主，`takeover` 確認 |

- **spawn**：引擎、模型、強度讀 `.yunstack/roles.yaml`。claude 的模型別名直接傳；antigravity 的短名組成完整名（例 `neon` 變 `gemini-4-neon`），強度另用 `--effort` 傳。開成功後把名稱和 Mira 位址（`mira_address`）登記進 `.yunstack/state/runtime.json` 的 `sessions`（不進版控）。專案沒有 state.json 或讀不了時拒絕派工、不開對話，同 herdr。
- **位址**：登記名稱（例 `implementer-001-login`）或 Mira 位址（例 `claude:<編號>`）都可以用。
- **wait_any**：每個對話的每一輪只叫醒一次（`.yunstack/state/runtime.json` 的 `mira_seen` 記住看過哪一輪），所以做完但還沒封存的幫手不會一直叫醒主 session。
- **rotate**：新主執行 `takeover`（不給位址），把自己的 `MIRASIM_SESSION_KEY` 寫進 `.yunstack/state/runtime.json` 的 `coordinator`；舊主在背景跑 `takeover <新主位址> --timeout 900`，結束碼 0 才退出，逾時或新主中斷都是非 0。確認接管後，新主的 `spawnedFrom` 等於舊主自己的 `MIRASIM_SESSION_KEY` 就照設定封存舊主；這時不先 `stop`，因為停掉自己這一輪會讓指令在封存前就中斷。
- **accept**（輔助）：要封存的照 archive 做；保留的不碰對話。兩種都記下結束時間並從 sessions 移除。已經封存的當成功。
- **能力**：不支援跨機器（`--on` 直接報錯，要跨機器請用 herdr）、不支援 `accounts.local.yaml` 的多帳號設定（換帳號由 Mira 自己做），也不會有認證阻塞通知；其他能力都支援。

## 前提

- 要在 Mira 對話裡執行：Mira 會給每個對話設 `MIRASIM_HOST_PORT`。沒有它時，CLI 會另開一個只活一次指令的伺服器，對話會跟著消失，所以程式直接拒絕。在一般終端機要用時，自己把它設成 Mira 的埠號。
- 找 CLI 的順序：環境變數 `MIRASIM_CLI`、PATH、家目錄下的 `.mirasim/bin/`。
- `python tools/doctor.py` 會檢查 CLI、Mira 有沒有回應、引擎有沒有裝，並唯讀比對 Mira 各 claude 帳號的壓縮門檻（`mira-compact`）與 yunstack 外掛有沒有啟用（`mira-plugin`）；只讀帳號的 `settings.json`，不改任何設定。

## 帳號

帳號一律交給 Mira 的「自動」挑；程式不切帳號，也不讀帳號資料。`.yunstack/accounts.local.yaml` 在這個平台不生效。

`setAccount` 實測（2026-12-17，claude 兩個帳號，測完已還原成自動）：

| 問題 | 結果 |
|---|---|
| 切換後新開的對話用哪個帳號 | 用切換當下的帳號 |
| 正在跑的那一輪會不會受影響 | 不會，照原帳號跑完 |
| 已開的對話之後再傳話用哪個帳號 | 改用最新的設定；帳號不綁在對話上 |
| 兩個帳號的對話能不能同時跑 | 能；但設定是全域的，「切換、開對話」要一個一個做 |

所以「照崗位固定帳號」做不到只設一次：每次傳話前都要再切，而且切換會影響使用者在 Mira 裡的其他對話。另外，自動模式下對話撞到額度上限後再繼續，會換到別的帳號，位址不變。

## 實測過的行為（2026-12-17）

| 問題 | 結論 | 實測 |
|---|---|---|
| 逾時後對話會不會續跑 | 支援 | `--timeout 5000` 派一個要跑 25 秒的工作，回 `settled: false`，之後讀得到完整回覆 |
| 對話能不能封存自己（2026-12-20） | 支援 | 前景與背景指令都能封存自己那個對話；背景指令做完的通知再叫醒它一輪，仍維持已封存 |
| 指定 antigravity 的 neon／hydrogen | 支援 | `gemini-4-neon` 配 high、`gemini-4-hydrogen` 配 medium 都正常回覆，對話紀錄的模型與強度相符；新資料夾沒有問信任；2026-12-21 加測 `gemini-helium` 配 low 正常回覆 |
| 子對話做完會不會自動回報 | 支援 | 指令先逾時離開的，第一輪結束時開它的對話會收到通知；通知只說結束，不含內容，要自己 read |

## 坑

| 坑 | 程式怎麼處理 |
|---|---|
| 模型名打錯或額度用完，CLI 結束碼仍是 0，錯誤只寫在 `error` 和 `incomplete` | 兩個欄位都檢查，有就當失敗 |
| 對不存在的對話 `send`，會默默在家目錄另開新對話 | 傳話前先查對話存在，不存在就報錯 |
| 對不存在的對話 `archive`、`history`、`watch`，都回成功 | 同上；封存後再查一次確認 |
| 一輪結束不等於做完（可能只是停下來等背景工作） | `wait_done` 要看到完成標記；沒看到就報錯，不當成完工 |
| 訊息以 `--` 開頭，分開寫的 `--text` 會被當成旗標拒收 | 一律寫成 `--text=<文字>` |
| 同名的幫手還沒封存就再派一次，舊的會從 sessions 消失 | 拒絕派工，要先 archive 或換 `--name` |
| 第一輪就失敗時，對話已經開了但沒登記 | 錯誤訊息附 Mira 位址，可直接用位址 read 或 archive |
| 對話停下來等人按允許或回答問題 | `wait_done`、`wait_any`、`read` 都以非 0 回報，請到 Mira 回答 |
| 背景 `wait_done` 和 Mira 的「做完沒回覆」通知（`completed_without_reply`）各來一次 | 是同一件完成，不是兩個子 session 做完；以 `wait_done` 的結果為準（它驗過完成標記），Mira 那則只代表一輪結束，收到後不用另外處理 |

## hook 與設定

- 專案層 hook 照常運作：在 Mira 對話裡實際被 `hooks/safety_guard.py` 擋下過。
- 使用者層設定只隔離一半：claude 的每個帳號有自己的設定資料夾（家目錄的 `.mirasim/agent-accounts/` 下），裡面的 `settings.json` 是各帳號自己一份，`hooks`、`skills`、`plugins` 則連回 `~/.claude/`。所以只寫在 `~/.claude/settings.json` 的 hook 接線不保證生效，規則要接在專案層；反過來，在 Mira 對話裡改使用者層的 skills 或 hooks，會改到真正的 `~/.claude/`。

## 已知限制

- `runtime.autocompact_tokens` 傳不進去：開對話的指令沒有這個旗標，壓縮照 Mira 自己的設定。改 `workflow.yaml` 的壓縮門檻不會影響 Mira，要到 Mira 各 claude 帳號自己的設定改；健檢的 `mira-compact` 會比對兩邊。
- Mira 沒有指令或 API 能寫入帳號設定，所以壓縮門檻、使用者層設定同步、照崗位固定帳號都不由程式套用，只能在 Mira 裡手動改。
- 換手後，舊主派的幫手做完只會通知舊主。新主要靠 `wait_any` 或照 sessions（交接檔或 `.yunstack/state/runtime.json`）巡檢。
- 對還在跑的幫手 send，訊息會排隊；這時馬上 `wait_done`，可能先看到前一輪的完成標記。補派工作時用不同的 `--marker`。
- antigravity 在 linked worktree 裡能不能自己 commit：未驗證，建議照樣用獨立完整複本。
- 手機推播分不出「一輪做完」和「等人回答」：手機 App 只有任務提醒與背景通知兩個開關，也不會因為電腦正在用就不推；本機的 chat 指令只給本人視窗用，不能拿來改走聊天訊息推播。主 session 不需要人時就不要結束這一輪；人在電腦前時可以先關掉任務提醒。
