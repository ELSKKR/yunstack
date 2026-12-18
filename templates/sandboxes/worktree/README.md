# 沙盒：git worktree（每個 agent 一個資料夾）

同一個專案開好幾個資料夾，每個資料夾有自己的分支，共用同一份 git 紀錄。兩個 agent 同時改檔，各改各的，不會蓋掉對方。

- **適合的 `testing.sandbox_level`**：L1、L2 都建在它上面（L1 隔離整合、L2 無頭 UI）。L0 只跑單元測試，不用開；L3 是人測，也不用。
- **要先裝**：git（有 `git worktree` 指令的版本）、Python 3。只用標準函式庫。

## 用法

在專案根目錄執行（`<yunstack>` 換成 yunstack 所在資料夾；也可以把 `sandbox_worktree.py` 複製進專案）：

```text
python <yunstack>/templates/sandboxes/worktree/sandbox_worktree.py create alpha
path=<專案>/.claude/worktrees/alpha
branch=sandbox/alpha
port=53122
mode=worktree
```

- **位置**：一律建在專案裡的 `.claude/worktrees/<名稱>`（和 Claude Code 原生 worktree 同一個地方）。名稱只能一層，用英數字、點、底線、連字號，不能以點開頭、不能含 `..`，不合就直接失敗，不留資料夾與分支。`.claude/worktrees/` 還沒被 git 忽略時，會把它加進本機的 `.git/info/exclude`（不進版控），主專案的 `git status` 照樣乾淨；想讓每台電腦都忽略，就把 `.claude/worktrees/` 加進專案的 `.gitignore`。舊版建在專案上一層的工作資料夾不會被搬或刪，照樣可以 `fetch`、`remove`。
- **派工用的 linked worktree**：不用這支腳本，直接 `git worktree add .claude/worktrees/<規格編號> -b feat/<規格>`（腳本預設開 `sandbox/<名稱>` 分支，是給沙盒用的）。
- **引擎對應模式**：Claude 維持 `linked worktree`（預設 `--mode worktree`／`--engine claude`）；Antigravity（`agy`）改用獨立完整複本（`--mode clone` 或 `--engine antigravity`），讓 `agy` 在沙盒內自行執行 `git commit`（`.git/index.lock` 一時被占用可用 `python <yunstack>/tools/git_cmd.py commit -- -m "<訊息>"` 有限次數自動重試；寫 `.git` 出現 `Permission denied` 時，只對那一條 git 指令改用 agy 執行指令工具的 `BypassSandbox: true` 跳出沙盒重跑（agy 沙盒把 `.git` 設成唯讀，單純重試無效）。`hc`（herdr）與 `gh`（GitHub CLI）在沙盒內被拒絕存取時也照此辦理；只限 `git`、`hc`、`gh` 三種指令，其他指令仍留在沙盒內（使用者 2026-12-15 同意））。
- **帶回完整複本變更**：`python <yunstack>/templates/sandboxes/worktree/sandbox_worktree.py fetch <clone_path>`，把完整複本的分支提交帶回主專案。
- `path`：派工時交給 `--worktree`，例如 `python <yunstack>/tools/platform_ctl.py spawn --role implementer --task <任務單> --worktree <path>`。
- `branch`：這個資料夾的分支，從目前的 commit 開出來（可用 `--branch <分支名>` 自訂）。
- `port`：建立當下沒人用的埠。agent 要開本機伺服器時用它，兩個 agent 同時跑才不會搶同一個埠。只保證建立當下沒人用，不會替你保留。
- 改前截圖：`create before --base <動工前的 commit>`，在那個資料夾照同一步驟拍。
- 用完：`python <yunstack>/templates/sandboxes/worktree/sandbox_worktree.py remove <path>`。會先核對為本專案登記的 worktree 或受管完整複本（絕不刪除主專案或未受管外部目錄），清除 Windows 唯讀屬性後徹底刪除；資料夾與 git 登記都沒了才印「已移除」，殘留時結束碼 1 並明確說明原因。分支 `sandbox/<名稱>` 不會自動刪，合併或確定不要後再自己刪。

## 接進 `verification.checks`

不用改。`run_checks.py` 在哪個資料夾執行就檢查哪個資料夾，所以每個 agent 在自己的 worktree 跑 verify，結果與 Stop hook 的狀態檔各自一份，互不影響。
