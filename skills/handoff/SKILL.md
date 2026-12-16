---
name: handoff
description: 主 session 換手與安全暫停：把進行中的狀態寫進 state.json 並產生 HANDOFF.md，起新主接手。開工完成、每份規格 ship 完、額度到門檻要等、使用者說「我要關機了」時使用。
---

# handoff

`<yunstack>` 指 yunstack 所在資料夾；在 yunstack repo 裡就是 `.`。`<平台>` 指 `python <yunstack>/tools/platform_ctl.py`。

## 何時用

- start-project 開工完成後換手，讓後續派工在乾淨脈絡開始。
- 每份規格 ship 完（已合併或列進「等你測」）且 `runtime.auto_handoff` 是 `true`；不看上下文用量。`false` 時 dispatch 只提醒，人說換才用；但同一主 session 連續交付達 2 份規格後，`state_ctl.py` 會強制提醒換手（`handoff` 執行後計數歸零重新起算）。
- 額度到門檻要等。
- 使用者說「我要關機了」。

只有主 session 會換手：做事的 Claude session 派工時已加 `--autocompact`，到 `runtime.autocompact_tokens` 自動壓縮；Gemini（agy）不換手；審查、顧問、完成告知總覽、複盤掃描、實驗每次都是新的，上下文爆掉要縮輸入。

## 目標

下一棒只讀狀態檔與交接檔就能接著做，不用讀舊對話。

## 完成條件

1. `.yunstack/state.json` 已更新：里程碑基準、模式與排程叫醒時間（額度要等時一定要填，避免 App 關掉後排程失效）、sleep 時的合約（set-mode）、規格相依與推定、進行中子 session 的位址與分支、已改成白話的待問清單、下一棒第一步。
2. 指令：`python <yunstack>/tools/state_ctl.py handoff` 通過，產生 `HANDOFF.md`（會先驗證狀態檔，並自動查開啟中 PR 的 CI 結果寫進去）；有 `[FAIL]` 時先處理，或寫進下一棒第一步。
3. 指令：`<平台> rotate` 起新主；新主先巡檢全部子 session 確認現場狀態，再回「已接管」。
4. 新主回「已接管」後舊主才退出，避免交接失敗時無人接手：herdr 用 `<平台> takeover <新主位址>` 結束碼 0；subagent、none 由使用者轉告。
5. 只是要等（額度、關機），不換人時，做完第 1、2 點就停。

## 限制

- 交接檔不貼長對話；狀態檔每段文字 300 字內，`state_ctl.py` 會擋。
- 人標「臨時」的決定只當下有效，不寫進交接檔：在 state.json 的 `decisions` 標 `temporary: true`，產生交接檔時會略過，避免一次性決定被下一棒誤當長期規則。
- 所有子 session 都要活過父 session，舊主退出時才不會被一起關掉；`platform_ctl.py` 已處理。
- `state.json` 與 `HANDOFF.md` 由主 session 在主幹 commit：換手後新主一定讀得到，也留得下歷史；功能分支不准帶工作流文件（清單是 `git.workflow_docs`，`check_spec.py --stage post` 會擋；空清單 `[]` 時不擋），避免多個分支修改同一份文件產生合併衝突。

## 零件

在專案根目錄執行 `python <yunstack>/tools/workflow_config.py --modules`，印出的是開關開著的零件（路徑相對於 `<yunstack>`）。本 Skill 用到 decision-rules；沒印出來的不讀。
