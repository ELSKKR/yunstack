---
name: implement
description: 照一份規格 spec.md 做完，收齊每條完成條件的證據，驗證後 commit 並回報。被主 session 派去做一份規格的 agent 使用。
---

# implement

`<yunstack>` 指 yunstack 所在資料夾；在 yunstack repo 裡就是 `.`。`<規格>` 指這次的 `specs/<編號-名稱>`。

## 何時用

- 主 session 派你做一份規格。

## 目標

照 `<規格>/spec.md` 做完：每條 FR／NFR 交證據，每條 CON 都守住；證據檔格式見零件 proof。

## 完成條件

照這個順序做；收完證據才驗證，Stop hook 就不會在收證據後又重擋：
1. 證據收齊：指令條件用 `python <yunstack>/tools/check_spec.py <規格> --collect` 收；情境條件自己補進 `<規格>/proof.md`（截圖、前後對照，或「待人工驗收」）。
2. verify Skill 全綠。
3. 指令：`python <yunstack>/tools/check_spec.py <規格> --stage post` 通過。
4. commit（可復原，不問人）。若引擎為 Antigravity（`agy`）且於 linked worktree 沙盒中無法執行 `git`，或於遠端 Windows 使用者帳號沙盒中執行 Python 出現 `-1073741502` 失敗，改好檔案與測試後照實回報，由主 session 在主機該 worktree 代跑測試、收證並代為 commit（不要繞過沙盒）。

回報附：
- 第 3 步輸出的末段。
- commit hash（若為 Antigravity 於 linked worktree 沙盒無法 commit，改附修改檔案清單，由主 session 在主機代為 commit）。
- 決策紀錄路徑 `<規格>/decisions.md`。

## 限制

- 動手前先讀 `.yunstack/constitution.md`，守住專案硬性邊界。
- 不直接問人；decision-rules 第 1、2 列的題目交給主 session 改寫成白話再問，維持單一溝通窗口。
- 不把工作流文件混進功能分支，避免多分支修改共用文件造成衝突：`git.workflow_docs` 列的檔與資料夾（`python <yunstack>/tools/workflow_config.py --show` 看），加上別份規格的資料夾；這個設定是空清單 `[]` 時整條不適用。要改就回報主 session；第 3 步會擋。
- 不換手：Claude 派工時已加 `--autocompact`，上下文到 `runtime.autocompact_tokens` 會自動壓縮；Gemini（agy）也不換手。

## 零件

在專案根目錄執行 `python <yunstack>/tools/workflow_config.py --modules`，印出的是開關開著的零件（路徑相對於 `<yunstack>`）。本 Skill 用到：
- decision-rules、proof、test-integrity（各 preset 預設開）。
- tdd、advisor、experiment-rules、git-pr、ci-gate（看開關）。

沒印出來的不讀。git-pr 在 `git.remote_mode` 是 `local-only` 時不適用，ci-gate 在 `cicd.tier` 是 `off` 時不適用，零件開頭有寫。
