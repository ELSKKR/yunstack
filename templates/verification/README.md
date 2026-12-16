# 驗證接線範本

讓採用 yunstack 的專案接上 Stop hook 與 Safety hook。`<yunstack>` 換成 yunstack 所在資料夾的絕對路徑（bootstrap 腳本會自動填入）。

1. `.yunstack/workflow.yaml` 的 `verification.checks` 填入這個專案的測試指令，例如 `python -m unittest discover -s tests`。
2. 把 `claude-settings.json` 的 `hooks` 段合併進專案的 `.claude/settings.json`：`Stop` 讓 Claude 每次結束回合就跑一次 checks；`PreToolUse` 讓 `hooks/safety_guard.py` 在每個 Bash／PowerShell 指令執行前，依 `safety_hooks.rules` 與目前模式（default／sleep／limit）擋下或跳確認框問人：直推 main、危險刪除、發布和其他對外動作。`Stop` 的 `timeout` 要 ≥ `verification.check_timeout_seconds` × checks 條數，否則 checks 還沒跑完 hook 就被停掉；範本的 600 秒夠 2 條預設上限的 checks，條數多就跟著調，doctor 的 `stop-hook-timeout` 會查。
3. 執行 `python <yunstack>/tools/protect_sync.py --project .`：把 `safety_hooks.protected_paths` 寫成 `.claude/settings.json` 的 `permissions.deny`（`rules.protected_paths` 為 ask 時寫進 `permissions.ask`，off 時不寫），每條路徑產生 `Edit(/<路徑>)` 與 `Edit(/<路徑>/**)`，Claude 內建的 Edit、Write、NotebookEdit 工具就改不到。它只增刪自己加的規則（記在 `.yunstack/state/protect_rules.json`），手寫的不動；`protected_paths` 改過就再跑一次。範本裡的 `protect_watch.py` 在每個 Bash／PowerShell 指令前後比對受保護檔的雜湊，指令裡的腳本（`python -c`、heredoc）改到就回報給 Claude，請使用者自己確認，不自動還原。
4. 執行 `python <yunstack>/tools/doctor.py --project .`，`verification-checks`、`stop-hook`、`stop-hook-timeout`、`safety-hook`、`protected-deny`、`protect-watch` 都是 OK 就接好了。

5. Antigravity（`agy`）的接線：bootstrap 把 `agy-hooks.json` 合併進專案的 `.agents/hooks.json`（`<yunstack>` 自動換成絕對路徑；已有 hook 跑 `agy_adapter.py` 就不重複加，既有的其他 hook 保留）；手動接就照這份範本：`hooks/agy_adapter.py` 把 agy 的 `PreToolUse` 轉給 `safety_guard.py`，並只准 `git`、`hc`、`gh` 用 `BypassSandbox` 跳出沙盒；`Stop` 轉給 `stop_checks.py`，紅燈時要 agy 繼續修。agy 的 hook 自己出錯時會放行，所以轉接程式出錯一律回「擋下」。

開關都在 `verification` 段：`stop_hook: false` 關掉 Stop hook。Safety hook 的開關在 `safety_hooks` 段。

## `safety_guard` 管線防呆已知限制

`hooks/safety_guard.py` 會攔截會吞掉結束碼的常見測試／檢查管線寫法（如標準管線接 `tail`/`head`、`Select-Object`、`|&`、子殼層 `( ... )` 與 Bash 群組 `{ ...; }`），並放行已啟用 `set -o pipefail` 或顯式檢查 `PIPESTATUS`／`$LASTEXITCODE` 的安全寫法。

- **已知限制**：不涵蓋少見或高度動態的殼層語法，包含 Bash 程序替換（`>(...)`／`<(...)`）、PowerShell 腳本區塊（`{ }`）接管線截斷（如 `& { ... } | Select-Object`）以及深層巢狀動態組裝語法。
- **邊界原則**：`safety_guard.py` 定位為零相依的輕量事前防呆，不再為少見殼層語法持續追加自寫完整殼層剖析器（避免維護複雜度失控與誤擋安全指令）；最終品質把關仍由完整測試套件、CI 與審查負責。
