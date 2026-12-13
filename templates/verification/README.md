# 驗證接線範本

讓採用 yunstack 的專案接上 Stop hook 與 Safety hook。`<yunstack>` 換成 yunstack 所在資料夾的絕對路徑（bootstrap 腳本會自動填入）。

1. `.yunstack/workflow.yaml` 的 `verification.checks` 填入這個專案的測試指令，例如 `python -m unittest discover -s tests`。
2. 把 `claude-settings.json` 的 `hooks` 段合併進專案的 `.claude/settings.json`：`Stop` 讓 Claude 每次結束回合就跑一次 checks；`PreToolUse` 讓 `hooks/safety_guard.py` 在每個 Bash／PowerShell 指令執行前，依 `safety_hooks.rules` 與目前模式（default／sleep／limit）擋下或跳確認框問人：直推 main、危險刪除、發布和其他對外動作。`Stop` 的 `timeout` 要 ≥ `verification.check_timeout_seconds` × checks 條數，否則 checks 還沒跑完 hook 就被停掉；範本的 600 秒夠 2 條預設上限的 checks，條數多就跟著調，doctor 的 `stop-hook-timeout` 會查。
3. 執行 `python <yunstack>/tools/protect_sync.py --project .`：把 `safety_hooks.protected_paths` 寫成 `.claude/settings.json` 的 `permissions.deny`（`rules.protected_paths` 為 ask 時寫進 `permissions.ask`，off 時不寫），每條路徑產生 `Edit(/<路徑>)` 與 `Edit(/<路徑>/**)`，Claude 內建的 Edit、Write、NotebookEdit 工具就改不到。它只增刪自己加的規則（記在 `.yunstack/state/protect_rules.json`），手寫的不動；`protected_paths` 改過就再跑一次。範本裡的 `protect_watch.py` 在每個 Bash／PowerShell 指令前後比對受保護檔的雜湊，指令裡的腳本（`python -c`、heredoc）改到就回報給 Claude，請使用者自己確認，不自動還原。
4. 執行 `python <yunstack>/tools/doctor.py --project .`，`verification-checks`、`stop-hook`、`stop-hook-timeout`、`safety-hook`、`protected-deny`、`protect-watch` 都是 OK 就接好了。

開關都在 `verification` 段：`stop_hook: false` 關掉 Stop hook。Safety hook 的開關在 `safety_hooks` 段。
