# 零件：ci-gate（CI 與品質門檻）

- **何時適用**：設定 CI、合併、直推主幹、處理品質門檻時。`cicd.tier` 是 `off` 時整份不適用，不讀。
- **開關**：`modules.ci-gate`。

## 設定 CI

- 既有 workflow 的觸發條件逐條讀，不沿用沒讀過的，避免重複觸發或漏掉必要分支。
- 每套測試只跑一遍。
- 缺 token 時 CI 要失敗，不可跳過（`cicd.quality_gate.fail_on_missing_token`）。

## 合併與主幹

- CI 與品質門檻都綠才合併，避免把壞掉的變更帶進主幹。
- 直接 push 主幹後，等主幹的 CI 跑完一次；沒有 PR 時，CI 失敗不會叫醒 session。
- 品質門檻沒過、或主幹出現新問題，由 AI 自己修或標記，不回報人，避免把機械性修補推給使用者處理。

## 靜態分析小修例外

- `cicd.quality_gate.allow_small_fix_without_spec` 開著時，靜態分析的小修可以不寫規格。
- 只改寫法、不改對外行為、每處約 10 行內。
- commit 開頭寫 `fix(<工具>):`，並列出規則編號。
