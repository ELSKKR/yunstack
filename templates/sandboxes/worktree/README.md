# 沙盒：git worktree（每個 agent 一個資料夾）

同一個專案開好幾個資料夾，每個資料夾有自己的分支，共用同一份 git 紀錄。兩個 agent 同時改檔，各改各的，不會蓋掉對方。

- **適合的 `testing.sandbox_level`**：L1、L2 都建在它上面（L1 隔離整合、L2 無頭 UI）。L0 只跑單元測試，不用開；L3 是人測，也不用。
- **要先裝**：git（有 `git worktree` 指令的版本）、Python 3。只用標準函式庫。

## 用法

在專案根目錄執行（`<yunstack>` 換成 yunstack 所在資料夾；也可以把 `sandbox_worktree.py` 複製進專案）：

```text
python <yunstack>/templates/sandboxes/worktree/sandbox_worktree.py create alpha
path=<專案的上一層>/<專案名>-sandboxes/alpha
branch=sandbox/alpha
port=53122
```

- `path`：派工時交給 `--worktree`，例如 `python <yunstack>/tools/platform_ctl.py spawn --role implementer --task <任務單> --worktree <path>`。
- `branch`：這個資料夾的分支，從目前的 commit 開出來。
- `port`：建立當下沒人用的埠。agent 要開本機伺服器時用它，兩個 agent 同時跑才不會搶同一個埠。只保證建立當下沒人用，不會替你保留。
- 改前截圖：`create before --base <動工前的 commit>`，在那個資料夾照同一步驟拍。
- 用完：`python <yunstack>/templates/sandboxes/worktree/sandbox_worktree.py remove <path>`。它先拿掉唯讀屬性（雲端同步資料夾常設成唯讀），資料夾與 git 的 worktree 登記都沒了才印「已移除」；還有哪一樣在，就結束碼 1 並說出是哪一樣。分支 `sandbox/<名稱>` 不會自動刪，合併或確定不要後再自己刪。

## 接進 `verification.checks`

不用改。`run_checks.py` 在哪個資料夾執行就檢查哪個資料夾，所以每個 agent 在自己的 worktree 跑 verify，結果與 Stop hook 的狀態檔各自一份，互不影響。
