---
name: amend
description: 中途加需求或改需求：拷問問清楚要什麼與想看到的結果，判斷影響範圍（局部／跨規格／專案級），專案級先更新需求決定文件並合併，再把受影響的規格交給 write-spec。使用者在對話中說「順便加 X」「改成 Y」時，主 session 自動切入，不用打指令。
---

# amend

`<yunstack>` 指 yunstack 所在資料夾；在 yunstack repo 裡就是 `.`。

## 何時用

- 使用者在對話中提新需求或要改需求（例：「順便加 X」「改成 Y」）。主 session 自動切入，人不用打指令。

## 目標

把新需求問清楚、判斷它動到多大範圍，交給 write-spec 寫成規格；進行中的工作怎麼接，由主 session 自己決定並交代清楚。

## 完成條件

1. 需求與想要的結果已問清楚：拷問一次問一題，問到能寫出「要什麼、做完人會看到什麼」為止。
2. 影響範圍已分級，取符合的最大一級：

   | 級別 | 判準 |
   |---|---|
   | 局部 | 開新規格，或改還沒動工的規格 |
   | 跨規格 | 改到共用介面，或影響進行中的規格 |
   | 專案級 | 新增或推翻需求決定 |

3. 專案級：需求決定文件（路徑是 `workspace.decisions_doc`，`python <yunstack>/tools/workflow_config.py --show` 看）已更新並立刻合併，不放著，因為放著容易和其他分支撞號。
4. 受影響的規格都已交給 write-spec，`check_spec.py --stage pre` 通過；新加的條件接續 FR／NFR／CON 編號，舊編號不換號（`proof.md`、`review.md` 照編號對照）；新規格與改過的相依已寫進 `.yunstack/state.json`（新規格用 `state_ctl.py add-spec <編號> --depends-on <相依>`），指令：`python <yunstack>/tools/state_ctl.py validate` 通過。
5. 動到進行中的規格時，主 session 已決定每份要「暫停」「先合併再補」或「中止重做」，連同為什麼列進完成告知的「已自行決定」，方便使用者掌握改動脈絡。

## 限制

- 只問需求與想要的結果；實作細節不問人，避免用技術問題打擾使用者。進行中的規格怎麼接屬實作細節，不問。
- 拷問每題先用一句白話說「這題在決定什麼、選錯會怎樣」，再列選項，建議的放第一個。
- 新需求改到人看得到的結果（畫面、名稱、費用、功能取捨、範圍與時間）時，照 decision-rules 第 2 列讓人確認。
- 要暫停或中止進行中的子 session，用 `platform_ctl.py send` 通知它；中止的子 session 用 `platform_ctl.py archive` 封存不刪，保留紀錄供日後查證。

## 零件

在專案根目錄執行 `python <yunstack>/tools/workflow_config.py --modules`，印出的是開關開著的零件（路徑相對於 `<yunstack>`）。本 Skill 用到 decision-rules；沒印出來的不讀。
