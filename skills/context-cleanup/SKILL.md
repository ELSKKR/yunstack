---
name: context-cleanup
description: 規則瘦身：依規則檔大小盤點與零開啟清單，把規則分成改寫成程式、保留、刪除或合併三類，刪除前先列清單請人確認。使用者覺得規則太多、複盤提出規則檔太肥時使用。
---

# context-cleanup

`<yunstack>` 指 yunstack 所在資料夾；在 yunstack repo 裡就是 `.`。

## 何時用

- 人覺得規則太多、打 `/context-cleanup`。
- retro 的改善候選有「規則檔太肥」或「沒作用的規則」。

## 目標

規則檔變少變短，行為不變：能機器判斷的交給程式，沒作用的刪掉或併進別條。

## 完成條件

1. 有兩份輸入，原樣附在提案裡：
   - 大小盤點：`python <yunstack>/tools/lint_context.py --inventory`；專案自己的規則檔用 `--files` 加進來。
   - 零開啟清單：`python <yunstack>/tools/context_usage.py --also <每個 worktree> --config-dir <每個帳號的設定資料夾>`。
2. 每份規則檔、每條規則分進 3 類，每條寫為什麼，方便人審查取捨：
   - **改寫成程式**：機器判斷得出對錯；寫明改成哪個檢查。
   - **保留**：還在影響行為，也沒辦法寫成程式。
   - **刪除或合併**：零開啟、和別條重複，或已被程式擋住；寫明併進哪一條。
3. 刪除或合併的清單人已確認才動手，避免誤刪仍在發揮作用的約束。
4. 改完後指令：`python <yunstack>/tools/lint_context.py` FAIL 0；改寫成程式的，該專案的測試全過。

## 限制

- 零開啟只代表逐字稿裡沒看到，不等於沒用。例：setup 每個專案只跑一次，掃的期間可能剛好沒跑到。判斷前先讀過那份檔。
- 一次只提案，不邊列邊刪。
- 照 rule-maintenance：改 yunstack 的 Skill 或零件要列段落等人同意，避免自行弱化流程紀律；加新檢查時，評估能刪或合併哪一條，防止規則集只增不減。

## 零件

在專案根目錄執行 `python <yunstack>/tools/workflow_config.py --modules`，印出的是開關開著的零件（路徑相對於 `<yunstack>`）。本 Skill 用到 rule-maintenance；沒印出來的不讀。
