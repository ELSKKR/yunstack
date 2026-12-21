---
name: run-experiment
description: 跑一次對照實驗：登記實驗單、在隔離分支跑完、只回 10 行內的結論與數據。使用者想比較兩個開關或零件、或主 session 核准做事的 agent 的實驗申請時使用；不會自動執行。
---

# run-experiment

`<yunstack>` 指 yunstack 所在資料夾；在 yunstack repo 裡就是 `.`。`<平台>` 指 `python <yunstack>/tools/platform_ctl.py`。`<實驗>` 指 `experiments/<編號-名稱>`。

## 何時用

- 使用者手動比較開關或零件。
- 主 session 核准做事的 agent 的實驗申請（decision-rules 第 4 列）。

不會自己觸發：每次要跑好幾次完整任務，花費高。

## 目標

用資料決定選哪個方案，不佔做事 session 的上下文。

## 完成條件

1. 實驗單已登記：`<實驗>/plan.md` 的欄位照零件 experiment-rules 寫齊，跑之前已在主幹 commit。
2. 估計額度太大時，人已同意跑。
3. 在隔離分支跑完，或碰到停止條件停下。
4. `<實驗>/results.md` 寫了每次的數據與判定。
5. 回報只有 10 行內的結論與數據，格式見 experiment-rules。

## 限制

- 不縮水：人說不跑就整個不跑；不做少題、少次、換便宜模型的版本。
- 實際用量超過估計的倍數（`experiment.stop_factor`，實驗單停止條件欄改寫過就照它）就停下回報。
- 跑的地方：
  - 每組一條 `exp/<編號-名稱>-<組名>` 分支，各用自己的 worktree；不合併進主幹。
  - 刪不刪這些分支，照 decision-rules 第 1 列問人。
- 派工：`<平台> spawn --role experimenter --task <任務單> --worktree <資料夾>`；主 session 收下那一次的數據、寫進 `results.md` 後，用 `<平台> accept <位址>` 回報驗收通過。
- 每一次都開新的 session，保持各組基準一致、不受先前對話污染，從同一個起始 commit 開始；除了要比的那個變因，模型與開關都相同。
- 嚴謹級的保留題，在其他題跑完、判定方法鎖定後才跑，只跑一次。
- 跑完照 `plan.md` 的判定門檻下結論，不事後改門檻。

## 零件

在專案根目錄執行 `python <yunstack>/tools/workflow_config.py --modules`，印出的是開關開著的零件（路徑相對於 `<yunstack>`）。本 Skill 用到 experiment-rules、decision-rules；沒印出來的不讀。
