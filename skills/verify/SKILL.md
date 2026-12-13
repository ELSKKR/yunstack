---
name: verify
description: 宣稱完成或 commit 前，照專案 .yunstack/workflow.yaml 的 verification.checks 跑全部檢查並讀結果。改了程式、測試或設定之後使用。
---

# verify

`<yunstack>` 指 yunstack 所在資料夾；在 yunstack repo 裡就是 `.`。

1. 在專案根目錄執行：`python <yunstack>/tools/run_checks.py`（依序跑 `verification.checks`，遇到第一個失敗就停；全綠時會記下目前檔案內容，緊接著 commit 就會標成已驗證）。
2. 讀結果：
   - 每行 `[PASS]`：回報這些行原文當證據。
   - `[FAIL] <指令>`：下面是那條檢查輸出的最後 20 行。unittest 先看 `FAIL:`／`ERROR:` 那行的測試名稱，再看 `AssertionError`。
   - property 測試失敗時找 `Falsifying example`，那是最小反例；修好後用 `@example(...)` 把它固定進測試。
   - `[WARN] verification.checks 是空的`：沒有檢查可跑，告訴使用者要在 `.yunstack/workflow.yaml` 填入測試指令，不可回報「驗證通過」。
3. 同一個失敗修了 `verification.max_failures` 輪還沒好，停下來回報給使用者。
4. 不准為了讓檢查通過而修改測試的預期值、刪測試或跳過測試；預期行為真的改了，要在回報中說明。
