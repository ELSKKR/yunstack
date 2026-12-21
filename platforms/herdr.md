# 平台：herdr（`runtime.platform: herdr`）

herdr 用 `hc` 指令開 terminal 跑 AI CLI，每個 agent 一個 terminal，可跨機器。`tools/platform_ctl.py` 把 7 個平台動作轉成 `hc` 指令；加 `--dry-run` 只印不跑。

## 7 個動作

| 動作 | 實際指令 |
|---|---|
| spawn | `hc run --bg --outlive-parent --name --cwd -- <引擎指令>`（固定要求最後單獨印完成標記） |
| wait_any | `hc wait --children any`（背景） |
| wait_done | 輪詢 `hc ls --all --json` 與 `hc read <位址>`，確認目標出現真正完成標記且已結束或閒置完成（不用 `hc wait --output`） |
| read | `hc read <位址> --lines N` |
| send | `hc send <位址> <文字>` |
| broadcast | 對 sessions（`.yunstack/state/runtime.json`）每個子 session `hc send` |
| archive | `hc label archived=1`，再 `hc kill` |
| rotate | 起新主（同 spawn），`takeover` 確認 |

- **spawn**：崗位的引擎、模型、強度讀 `.yunstack/roles.yaml`，啟動指令樣板讀 `engines/<引擎>.yaml`。terminal 名稱預設是「崗位-規格資料夾」，例 `implementer-001-login`。spawn 成功後 platform_ctl.py 自己把名稱（位址）、帳號、角色、開始時間、分支、規格（`--spec`，沒給就照分支名對）登記進 `.yunstack/state/runtime.json` 的 `sessions`（不進版控）並印「已登記」。專案沒有 state.json 或讀不了時拒絕派工、不開分頁，訊息附要先跑的 `state_ctl.py init` 指令或要修的檔案路徑（`--dry-run` 只印一行「正式執行會拒絕」）。同時派好幾個也不會互相蓋掉登記（寫入有跨行程鎖）；分頁開了但一直輪不到寫入時印「沒登記 ...」與要補的內容，要手動補寫，不用重派。
- **broadcast**：模式先由 set-mode 寫進 state.json，再呼叫 broadcast 通知。
- **rotate**：新主執行 `takeover`（不給位址）在自己的分頁加標籤 `takeover=1`，接著直接往下做；舊主在背景跑 `takeover <新主位址> --timeout 900`（每 5 秒看一次標籤），結束碼 0 才退出。確認接管後，`hc get` 的 `parent` 等於舊主自己的 `HC_TERMINAL_ID` 就照設定封存舊主（同 archive；`hc kill` 會結束舊主的分頁，所以先印完訊息）。不靠畫面上的字：工作途中印的字可能被收成摘要（2026-12-16 實測）。
- **accept**（輔助）：要封存的照 archive 做；保留的不碰分頁。`--dry-run` 也先用 `hc ls` 查出分頁代號，印的位址、拒絕原因和正式執行相同。兩種都記下結束時間並從 sessions 移除。對已經停掉的分頁重做，`hc` 照樣回成功；分頁已被刪掉時 `hc` 回 3，改用 `state_ctl.py drop-session`。
- **capabilities**（輔助，不算 7 個動作）：`platform_ctl.py capabilities` 回報本平台支援全部 8 項能力（`helpers`、`auto_register_sessions`、`auto_rotate`、`multi_account`、`multi_engine`、`worktree_hooks`、`auth_triage`、`remote_machines`），包含在隔離 worktree 掛獨立 session 的讀檔前 hook（`blackbox-test`）與多帳號派工。
- **exec**（輔助，不算 7 個動作）：在本機或別台跑一個指令，超過 600 秒自動改用 `hc run --bg`。

## 坑（都已寫進程式並有測試）

| 坑 | 程式怎麼處理 |
|---|---|
| 父 session 結束，子的被一起關 | 每個 `hc run` 都加 `--outlive-parent` |
| 前景 wait 叫不醒主 session | `wait_any` 沒加 `--bg` 直接拒絕 |
| `hc exec` 最多 600 秒 | `exec` 超過就改用 `hc run --bg` |
| Git Bash 把 `/c` 改成 `C:/` | 偵測到就拒絕，提示設環境變數 |
| 刪了就看不到子 session 對話 | archive 只停機加標籤，不 `hc rm` |
| 無頭機器開不了視窗 | `--needs display` 沒給 `--on` 就提醒 |
| agy 每個新資料夾都問要不要信任 | spawn 前把工作資料夾加進 agy 信任清單，是 worktree 時連主 repo 也加；`--on` 別台只提醒 |
| agy 在 linked worktree 沙盒無法 `git commit` | Antigravity（`agy`）改用獨立完整複本（`sandbox_worktree.py create <名> --engine antigravity` 或 `--mode clone`），讓 `agy` 自行 `git commit`（`.git/index.lock` 一時被占用以 `tools/git_cmd.py commit` 有限次數重試；寫 `.git` 出現 `Permission denied` 時，只對那一條 git 指令改用 agy 執行指令工具的 `BypassSandbox: true` 跳出沙盒重跑（agy 沙盒把 `.git` 設成唯讀，單純重試無效）。`hc`（herdr）與 `gh`（GitHub CLI）在沙盒內被拒絕存取時也照此辦理；只限 `git`、`hc`、`gh` 三種指令，其他指令仍留在沙盒內（使用者 2026-12-15 同意）），完工後以 `sandbox_worktree.py fetch` 帶回變更並 `remove` 清除；Claude 維持 linked worktree。若仍傳入 linked worktree，`spawn` 會印提醒並退回由主 session 在主機代為 commit |
| 等待子 session 完成被其他子 session、`idle` 或任務原文回顯誤觸發 | `spawn` 固定要求最後單獨印一行完成標記（`--done-marker`），等待用 `wait_done <位址> --marker "<標記>"` 雙重確認畫面尾端出現真正完成標記且目標 session 已結束或閒置完成（不使用僅限一般程式的 `hc wait --output`），遇真實認證阻塞、異常中止、讀畫面失敗或逾時立即非 0 回報 |
| 遠端 `--on <機器>` session 傳入純名稱時 `hc` 找不到 | `read`、`send`、`broadcast`、`archive`、`takeover` 先查 `hc ls --all --json`（失敗時退回 `.yunstack/state/runtime.json` 的 sessions）把名稱解析成 `<機器>/<位址>` 再執行 |
| 跨 Windows 使用者（`--on`）的 agy 沙盒跑 Python 出現 `-1073741502`（`STATUS_DLL_INIT_FAILED`） | 查無不降安全隔離的可靠解法：派駐於該類遠端 Windows 使用者帳號的實作任務改好檔案與測試後照實回報（不要繞過沙盒），由主 session 在主機該工作區檢視變更、代跑測試（含 TDD 紅／綠燈驗證、`run_checks.py`、`check_spec.py --collect` 與 `--stage post`）並代為 commit；審查任務改以靜態讀檔判讀並列出待驗證指令，由主 session 在主機代跑重現或驗證確認 |
| `hc wait` 或 `herdr` 主動推送通知誤報子 session 為 `blocked (auth)` | `wait_any` 與 `triage_auth <位址>` 會讀畫面並分辨真實認證／授權阻塞、仍在工作中（誤報：續等）或已完成待收件（誤報：直接收件）；真實阻塞或畫面無法判讀一律立即回報、不吞掉 |
| 派工時指定不合法 session 名稱導致遠端權限或信任清單殘留半完成變更 | `spawn` 在挑選帳號、寫入信任清單或開遠端權限之前即驗證 `--name`（1–32 個小寫英數、`-`、`_`，小寫英數開頭），不合法立即中止 |

- 實測紀錄：`hc exec --timeout 601` 回 `timeout must be more than 0 and at most 600 s`；Git Bash 不設 `MSYS_NO_PATHCONV=1` 時，`cmd /c echo hi` 的 `/c` 被改寫，cmd 開成互動模式而不是印 hi。
- 子 session 換了帳號時，用 Claude 內建傳訊找不到主 session（推測：內建傳訊只看得到同帳號）；所以 spawn 的 prompt 要它把回報印在畫面最後、不要用內建傳訊，主 session 用 read 讀。
- agy 在沒信任過的資料夾啟動會先問「是否信任這個資料夾」，加 `--dangerously-skip-permissions` 也一樣，信任上層資料夾也不算；spawn 先加進清單後 agy 就不再問。工作資料夾是 git worktree 時，agy 讀主 repo 的 `.git`（例如跑 diff）也會停在權限詢問，所以主 repo 一起加。清單位置寫在 `engines/antigravity.yaml` 的 `trust_file`；檔案不存在或壞掉時不動它，照樣開分頁，要人按同意。封存後不從清單移除。
- 從 Git Bash 呼叫 `platform_ctl.py` 時，指令前面加 `MSYS_NO_PATHCONV=1`；程式自己呼叫 `hc` 時已經帶上。
- 未驗證：主 session 換手後，舊主派的子 session 不是新主的子 terminal，新主的 `hc wait --children any` 可能等不到它們。新主要照 sessions（交接檔或 `.yunstack/state/runtime.json`）逐個巡檢。

## 加新平台

見 [README.md](README.md) 的「加新平台」。

## 多帳號

選帳號放 `extras/multi-account/`（同時支援 Claude Code 與 Antigravity 雙帳號，含遠端前置補齊），只在有 `.yunstack/accounts.local.yaml` 時於 `spawn` 掛入；主核心不讀帳號資料。

- **操作遠端帳號前必先查環境**：動手前先查 `herdr` 已註冊機器（`python tools/doctor.py --level 2` 或 `python tools/platform_ctl.py machines`）與多帳號設定（`.yunstack/accounts.local.yaml`），不建議手動 `runas` 切換本機帳號。
