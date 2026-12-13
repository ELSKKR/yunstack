---
name: retro
description: 里程碑複盤：算這個里程碑花了多少 token、統計 6 類決策、核對品質證據與 sleep 推定、找環境改善候選，寫成 5 節報告並回報 3 個最重要的發現。里程碑全部交付、dispatch 提示跑複盤、或使用者說「複盤」「retro」時使用。
---

# retro

`<yunstack>` 指 yunstack 所在資料夾；在 yunstack repo 裡就是 `.`。`<平台>` 指 `python <yunstack>/tools/platform_ctl.py`。

## 何時用

- 規格合併後，若 `retro.auto_run` 開著（`state_ctl ready`／`merge` 會提醒），自動派 `retro_writer` 執行；關著時不自動跑。
- 里程碑全部交付、人實測過之後；dispatch 收尾時會提示。
- 人打 `/retro` 或說「複盤」。

## 目標

由主機端先執行 `python <yunstack>/tools/retro_filter.py <規格> --pack` 收集沙盒或跨帳號讀不到的統計與紀錄並產生資料包與任務單，再經 `<平台> spawn --role retro_writer --task <任務單> --worktree .` 派寫複盤報告崗位產出 5 節報告（若工作區唯讀寫檔被拒，改由 `retro_writer` 印在畫面由主 session 寫入 `docs/retro/spec<編號>_retro<第幾次>.md`）。範圍是這個里程碑的全部 session，含子代理、其他 worktree 與其他帳號，讓花費與品質統計涵蓋實際全貌。

## 前提

- 完成告知「要你回答」區塊、state.json 的 `questions` 還有沒答的題目時，先請人答完、把答案寫回該規格的 `decisions.md`，再往下，避免複盤資料缺漏。

## 完成條件

1. 報告寫進專案的 `docs/retro/spec<編號>_retro<第幾次>.md`：編號是剛合併的規格（例 `spec001_retro1.md`），第幾次是這份規格的第幾份 retro（同編號已有幾份就加 1）；不用日期當檔名，方便依規格追蹤。不屬於任何規格的工作寫進當時那一份，不另開檔。依序 5 節：
   - **花費**：
     - 指令：`python <yunstack>/tools/cost.py report --also <每個 worktree> --config-dir <每個帳號的設定資料夾>` 結束碼 0。
     - 起點讀 state.json 的用量基準；基準是手寫、沒有時間時，用 `--since <里程碑起點>`。
     - 開工時有估算就加 `--estimate <token 數>`，差 `experiment.stop_factor` 倍以上的差距照抄進報告。
     - 讀不到用量的引擎照工具輸出寫「未計入」，不憑空估算。
   - **決策分流**：
     - 指令：`python <yunstack>/tools/retro_filter.py specs/<剛合併的規格>` 結束碼 0；只看這份規格，別份的 `assume` 不佔名額。
     - 寫 6 類各幾條（auto 只計數）。
     - 從要人看的清單判斷：停下來問的題目裡哪些其實不必停，AI 自己決定的裡哪些其實該問。
   - **品質證據**：每份規格的 `情境：` 結果、TDD 紅燈證據有沒有缺、審查被退回幾次與原因。
     - 指令：`python <yunstack>/tools/retro_filter.py specs/ --promote` 結束碼 0：它數各規格 `review.md` 同一類別出現在幾份規格，達 `context_hygiene.promote_min_repeats` 的列出類別、規格與位置；照抄進環境改善候選的「審查規則」類，提議寫進 `REVIEW.md` 或 `AGENTS.md`。
   - **sleep 推定核對**：有跑 sleep 才寫。推定幾條、事後確認錯幾條、因此返工多少。
   - **環境改善候選**：依嚴重度排序，每條標 7 類之一：
     - 找檔案：要找很久的資訊，該加索引。
     - 自動檢查：錯誤能被 lint、測試或 `check_spec.py` 抓到。
     - 審查規則：審查漏掉的錯。
     - 規則檔太肥：該搬家或改寫成程式的規則。
     - 工具成本：特別貴的工具呼叫。
     - 沒作用的規則：寫了但不影響行為；參考 `python <yunstack>/tools/context_usage.py` 的零開啟清單。
     - 缺資訊：agent 拿不到的關鍵資訊。
2. 每條改善候選照 rule-maintenance 判斷放哪層、能否寫成程式、能刪或合併哪一條舊的。
3. 報告讀回確認後，回報檔案路徑與 3 個最重要的發現。

## 限制

- 不讀全部逐字稿，避免把大量雜訊拉進主 session 脈絡：
  - 主 session 只讀工具輸出與 `decisions.md`。
  - 有出錯的 session 才派 `<平台> spawn --role retro_scanner --task <任務單> --worktree .` 去掃，只回摘要；任務單列 session id 與要找的錯。
  - 出錯指：審查被退回、`check_spec.py` 沒過、人標「我會改」。
  - session id 用 `python <yunstack>/tools/transcripts.py` 列出的檔名。
- 報告只提案，不直接改規則；要改 yunstack 的 Skill 或零件，照 rule-maintenance 列段落等人同意，避免自行修改工作流紀律。
- 想刪規則時，交給 context-cleanup。

## 零件

在專案根目錄執行 `python <yunstack>/tools/workflow_config.py --modules`，印出的是開關開著的零件（路徑相對於 `<yunstack>`）。本 Skill 用到 rule-maintenance、decision-rules；沒印出來的不讀。
