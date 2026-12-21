# 平台：subagent（`runtime.platform: subagent`）

單一 Claude Code 對話，用 Agent 工具派子代理。Agent 工具只有對話裡的 AI 能叫，外部程式叫不到，所以 `tools/platform_ctl.py` 在這個平台不執行任何指令，每個動作都印出「主 session 該怎麼做」，主 session 照做。

## 7 個動作

| 動作 | 主 session 該做的 |
|---|---|
| spawn | Agent 工具派，背景跑 |
| wait_any | 不用等，完成會通知 |
| read | 讀子代理的最終回傳 |
| send | 重派新子代理，附這段話 |
| broadcast | 只寫 state.json |
| archive | 從 sessions 移除 |
| rotate | 請使用者開新對話 |

- **spawn**：model 與 effort 讀 `.yunstack/roles.yaml` 的崗位；prompt 先指定工作資料夾，再叫它讀任務單。輸出會印「沒登記請手動寫進 `.yunstack/state/runtime.json` 的 `sessions`」，主 session 照此手動寫入。
- **send**：子代理跑完就結束，收不到後續訊息，只能重派。
- **rotate／takeover**：統一回報「無法起新主，請使用者轉告」；新對話第一句貼 `platform_ctl.py rotate` 印出的那句，新對話單獨印一行「已接管」、使用者轉告後，舊對話才停止派工。
- **accept**：沒有對話可封存，只把登記從 `sessions` 移除，結束碼 0。**takeover** 也封存不了舊主的對話，說明後結束碼 0。
- **wait_done／triage_auth／machines**：子代理跑完會自動通知，不用輪詢；不會產生認證阻塞通知，也不支援遠端機器清單（皆回報 `[INFO]` 與結束碼 0，加 `--json` 回合法 JSON）。
- **capabilities**：支援 `helpers`；不支援 `auto_register_sessions`、`auto_rotate`、`multi_account`、`multi_engine`、`worktree_hooks`、`auth_triage`、`remote_machines`。

## 坑

| 坑 | 處理 |
|---|---|
| 只能派 claude 引擎 | 崗位設 antigravity 時 spawn 拒絕（`multi_engine` 為不支援） |
| 子代理收不到訊息 | send、broadcast 改成重派或寫狀態檔 |
| 起不了新主 session | rotate 與 takeover 統一回報「無法起新主，請使用者轉告」，交給使用者開新對話 |
| 沒有子 session 位址、不會自動登記 | spawn 印「沒登記請手動寫」，由主 session 手動補進 `sessions`，`address` 填子代理的名稱或代號 |
| 無法在隔離 worktree 掛獨立 session 的讀檔前 hook | `capabilities --check worktree_hooks` 回報不支援，`blackbox-test` 改用交回後逐字稿檢查 |
| 不支援多帳號派工 | `capabilities --check multi_account` 回報不支援，多帳號選配只在支援多帳號的平台有效 |

## 加新平台

見 [README.md](README.md) 的「加新平台」。
