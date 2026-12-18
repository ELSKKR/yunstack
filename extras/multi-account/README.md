# 多帳號選配（extras/multi-account）

派子 session 前，從多個 Claude Code 或 Antigravity（`agy`）帳號裡選一個來跑，並用那個帳號啟動。

## 免責聲明（先讀）

- **這是選配**。yunstack 主核心不依賴它：沒有 `.yunstack/accounts.local.yaml` 時，`tools/platform_ctl.py` 的 spawn 行為完全不變。
- 用多個訂閱帳號輪流跑 Claude Code 或 Antigravity，**可能違反對應服務的服務條款（Terms of Service，使用規定）或使用政策**。要不要用由你決定；因此造成的停權或其他後果，**風險由使用者自負**。使用前請自己讀過並遵守你所用服務的條款。
- 它**不讀、不抽取、不傳送任何 OAuth token（登入憑證）**。Claude 用量只讀狀態列寫入器留下的檔案；Antigravity 用量直接呼叫官方 `agy usage`（遠端透過 `hc exec --on <機器> -- agy usage`）。

## 它做的三件事

| 部分 | 檔案 | 做什麼 |
|---|---|---|
| 選帳號 | `multi_account.py pick` | 依讀數選帳號 |
| 啟動 | `launch.ps1`、`launch.sh` | 換設定資料夾後啟動 |
| 狀態列寫入器 | `multi_account.py statusline` | 把用量寫成讀數檔 |

選帳號的規則：
- 5 小時用量沒到門檻的帳號中，選**週用量進度最慢**的。週用量進度 = 週用量 % − 這一週已過去的時間 %；同分時照設定檔順序。
- 某帳號沒有讀數或讀數壞了：顯示「未計入」。只有在沒有任何「有讀數且可用」的帳號時才派它，派出後狀態列就會寫下它的讀數。
- 週用量到 `week_threshold`（選填，沒寫是 100）就當週額度已滿、不派它，要留緩衝就設低一點。
- 全部帳號到門檻（或週用量已滿）：回「停派」，列出每個帳號的原因與刷新時間（讀不到就寫讀不到），以及最早刷新時間。`spawn` 會失敗、不派；主 session 把最早刷新時間寫進 state.json 的 `mode.wake_at`，刷新後自動接著派，不等使用者。
- 讀數的時間窗已過重置時間：那個窗口的舊百分比當成 0。

啟動做兩件事：
- 設定 `CLAUDE_CONFIG_DIR`（Claude Code 的設定資料夾環境變數）指向該帳號的資料夾；預設帳號則清掉這個變數。
- 清掉父 session 留下的變數：`CLAUDECODE`、`CLAUDE_CODE_CHILD_SESSION`、`CLAUDE_CODE_SESSION_ID`、`CLAUDE_CODE_MESSAGING_SOCKET`、`CLAUDE_CODE_MESSAGING_TOKEN`。不清掉的話，新 session 會被當成子 session。

## 不做的事

- 不做額度看板；你現有的看板照用。
- 不讀登入憑證，不向任何網站查用量。
- 只管設定檔裡有列的 `claude`（`accounts:`）與 `antigravity`（`antigravity:`）引擎；未列出該引擎段或呼叫者明確指定 `--on <機器>` 時不覆蓋原本的派工目標。
- `rotate`（起新主 session）不經過選帳號。
- 已經在跑的 session 不換帳號；只在派新 session 時選一次。

## Antigravity 雙帳號與遠端前置補齊

在 `.yunstack/accounts.local.yaml` 加上 `antigravity:` 段即可啟用 Antigravity 自動選帳號（見 `accounts.example.yaml`）：

- **額度解析與挑選**：本機呼叫 `agy usage`、遠端呼叫 `hc exec --on <機器> -- agy usage`，解析 tab 分隔四欄中的 Gemini 額度；先對齊該崗位模型所屬群組，對不上時取剩餘最低的 Gemini 群組。5 小時剩餘低於 10%（可設定 `five_hour_min_remaining`）不派，其餘挑週進度最慢，同分照設定檔順序；重置時間空白時，剩餘 100% 視為週進度最慢，非 100%（且未耗盡）走未計入規則。全部不可派時停派（非 0 結束碼）並輸出各帳號原因、重置時間與最早重置時間供寫入 `mode.wake_at`。
- **遠端前置補齊**：派工至遠端帳號前自動檢查並只針對該次派工工作資料夾補齊三項前置（已具備不重複寫入，任一失敗即中止派工並回報失敗項目）：
  1. 該使用者的工作資料夾寫入權限（linked worktree 時主 repo 的 `.git` 另補讀取權限，不授權任何上層資料夾）。
  2. 該使用者的 `git config --global --add safe.directory`（linked worktree 時含主 repo）。
  3. 該使用者的 Antigravity 信任清單（`~/.gemini/antigravity-cli/settings.json` 的 `trustedWorkspaces`，透過 `hc file read`／`write` 寫入）。
- **跨 Windows 使用者沙盒限制**：若遠端 Windows 使用者帳號的 Antigravity 沙盒執行 Python 出現 `-1073741502`（`STATUS_DLL_INIT_FAILED`），實作與審查任務由主 session 在主機代跑測試、驗證與收證。

## 設定步驟

先看你有哪幾家的多個帳號，只做那幾家的步驟；多帳號只在 `runtime.platform` 是 herdr 時有效。

| 哪一家 | 要做的步驟 |
|---|---|
| Claude | 1、2、3 |
| Antigravity | 2、4 |

1. Claude：每個帳號各有一個設定資料夾，而且已經用 `CLAUDE_CONFIG_DIR=<資料夾> claude` 登入過一次。預設帳號用 Claude Code 原本的資料夾。原本在同一個資料夾登出再登入來換帳號的，要先替其他帳號各開一個資料夾並登入；共用一個資料夾時換不了帳號。
2. 把 `accounts.example.yaml` 複製成專案的 `.yunstack/accounts.local.yaml`，只留你有的那幾家（`accounts:` 是 Claude，`antigravity:` 是 Antigravity）。專案的 `.gitignore` 沒有 `*.local.yaml` 時先加上，避免把帳號設定 commit 進去。
3. Claude：在每個帳號資料夾的 `settings.json` 掛上狀態列寫入器，`--account` 寫該帳號的代號：

   ```json
   {"statusLine": {"type": "command", "command": "python <yunstack 資料夾>/extras/multi-account/multi_account.py statusline --account acc2"}}
   ```

   - 讀數寫到 `~/.yunstack/usage/<代號>.json`；設定檔的 `readings_dir` 改過的話，這裡也加 `--dir <同一個資料夾>`。
   - 一份設定只能有一個 `statusLine`。已經有別的狀態列時，二選一。
   - 專案的 `.claude/settings.json` 若也設了 `statusLine`，會蓋過帳號資料夾的設定。
4. Antigravity：本機帳號直接可用；其他帳號要在另一個系統使用者或另一台機器上登入，並先用 `hc machine add` 註冊成 herdr 機器，再把機器名稱填進 `on`。用量由 `agy usage` 讀，不用掛狀態列。

## 使用

```bash
# 看各帳號讀數與會選誰（結束碼 0：選到；1：停派；2：設定有誤）
python extras/multi-account/multi_account.py pick --config .yunstack/accounts.local.yaml

# 只印啟動會做什麼，不執行
powershell -NoProfile -ExecutionPolicy Bypass -File extras/multi-account/launch.ps1 -DryRun -ConfigDir ~/.claude-acc2 claude --model opus
bash extras/multi-account/launch.sh --dry-run --config-dir ~/.claude-acc2 -- claude --model opus

# 派工：有 .yunstack/accounts.local.yaml 就自動選帳號
python tools/platform_ctl.py --dry-run spawn --role implementer --task specs/001-a/task.md --worktree ../wt-001
```

## 讀數檔

狀態列寫入器從 Claude Code 傳給狀態列的 JSON 取 `rate_limits`，原樣存下：

```json
{"account": "acc2", "written_at": 1796851200,
 "rate_limits": {"five_hour": {"used_percentage": 12, "resets_at": 1796851200},
                 "seven_day": {"used_percentage": 63, "resets_at": 1796882400}}}
```

- 欄位名稱來源：本機實際觀察 Claude Code 2.1.340 的狀態列輸入。`resets_at` 是 Unix 秒數。
- 只存 `rate_limits`，不存對話路徑、工作資料夾等其他欄位。
- 輸入裡沒有 `rate_limits` 時不覆蓋舊讀數，狀態列顯示「未計入」。
- 寫入先寫暫存檔再換名，選帳號時不會讀到寫一半的檔。

## 已知限制

- 讀數只在該帳號的 session 更新狀態列時才更新。同帳號在別處（網頁、別台電腦）的用量，要等這台的狀態列下次更新才算進來。
- Windows 用 Windows PowerShell 5 啟動時，參數裡不能有半形雙引號（它會弄壞），啟動腳本會直接拒絕。yunstack 派工的提示詞沒有半形雙引號。
