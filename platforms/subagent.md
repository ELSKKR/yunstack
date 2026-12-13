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

- **spawn**：model 與 effort 讀 `.yunstack/roles.yaml` 的崗位；prompt 先指定工作資料夾，再叫它讀任務單。
- **send**：子代理跑完就結束，收不到後續訊息，只能重派。
- **rotate**：新對話第一句貼 `platform_ctl.py rotate` 印出的那句；使用者轉告「已接管」後，舊對話才停止派工。

## 坑

| 坑 | 處理 |
|---|---|
| 只能派 claude 引擎 | 崗位設 antigravity 時 spawn 拒絕 |
| 子代理收不到訊息 | send、broadcast 改成重派或寫狀態檔 |
| 起不了新主 session | rotate 交給使用者開新對話 |
| 沒有子 session 位址 | sessions 的 address 填子代理的名稱或代號 |

## 加新平台

見 [README.md](README.md) 的「加新平台」。
