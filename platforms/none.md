# 平台：none（`runtime.platform: none`）

不派工：主 session 不開幫手，自己照先後一份一份做（派工屬可關閉的零件）。

## 7 個動作

| 動作 | 主 session 該做的 |
|---|---|
| spawn | 不派，自己照 implement 做 |
| wait_any | 不用等 |
| read | 沒有幫手可讀 |
| send | 沒有幫手可傳話 |
| broadcast | 只寫 state.json |
| archive | 沒有幫手可封存 |
| rotate | 請使用者開新對話 |

- `tools/platform_ctl.py` 在這個平台只接受 `accept`、`rotate`、`takeover`、`exec`、`capabilities`；其他幫手動作（含 `spawn`、`wait_any`、`wait_done`、`read`、`send`、`broadcast`、`archive`、`triage_auth`、`machines`）結束碼 2，統一回報「沒開幫手，請主 session 自己做」。主 session 照先後一次做一份，自己走 `write-spec`、`implement`、`review` 與 `ship`，跳過等待／讀／傳訊／封存，且 `sessions` 不用寫。
- **rotate／takeover**：同 subagent，統一回報「無法起新主，請使用者轉告」；新對話第一句貼 `platform_ctl.py rotate` 印出的那句，新對話單獨印一行「已接管」、使用者轉告後才停。
- **accept**：沒有子 session，說明後結束碼 0。**takeover** 封存不了舊主的對話，同樣說明後結束碼 0。
- **capabilities**：全部幫手與派工相關能力（含 `helpers`、`multi_account`、`worktree_hooks`、`auto_rotate`）皆回報不支援，並附退路說明。
- **exec**：直接在本機跑。

## 坑

| 坑 | 處理 |
|---|---|
| 同時只能做一份規格 | 照 `state_ctl.py dispatchable` 的先後一份做完再做下一份 |
| 上下文越做越長 | 每份規格 ship 完照 `runtime.auto_handoff` 換手 |
| 不派工，不支援多帳號與獨立工作區 hook | `capabilities` 明確回報不支援（多帳號選配只在支援多帳號的平台有效） |

## 加新平台

見 [README.md](README.md) 的「加新平台」。
