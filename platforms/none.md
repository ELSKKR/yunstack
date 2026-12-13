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

- `tools/platform_ctl.py` 在這個平台只接受 rotate、takeover、exec；其他動作結束碼 2，訊息說「不派工，主 session 自己做」。
- **rotate**：同 subagent，新對話第一句貼 `platform_ctl.py rotate` 印出的那句；使用者轉告「已接管」後才停。
- **exec**：直接在本機跑。

## 坑

| 坑 | 處理 |
|---|---|
| 同時只能做一份規格 | 照 `state_ctl.py dispatchable` 的先後一份做完再做下一份 |
| 上下文越做越長 | 每份規格 ship 完照 `runtime.auto_handoff` 換手 |

## 加新平台

見 [README.md](README.md) 的「加新平台」。
