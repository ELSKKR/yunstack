---
name: dispatch
description: 主 session 平常待的地方：照規格先後派工、等回報、巡檢全部子 session、把要問人的題目改成白話，直到里程碑全部交付再停下給實測指令。開工交接後、或使用者問「做好了沒」時使用。
---

# dispatch

`<yunstack>` 指 yunstack 所在資料夾；在 yunstack repo 裡就是 `.`。`<平台>` 指 `python <yunstack>/tools/platform_ctl.py`，動作怎麼對應見 `platforms/<runtime.platform>.md`。

## 何時用

- handoff 交接後，新的主 session 平常待在這裡。
- 使用者問「這個做好了沒」。

## 前提

- 指令：`python <yunstack>/tools/workflow_config.py --check-complete` 通過才派工；不過就把缺的項目列給人，叫 setup 補，不派，避免設定不全時派出跑不通的工作。
- 指令：`python <yunstack>/tools/state_ctl.py validate` 通過。

## 目標

照規格先後派工，把 agent 的問題轉成白話問人，直到這個里程碑的規格全部交付。

## 完成條件

- 每份規格都已進入 ship。
- 里程碑全部交付後停下，給人 3～5 分鐘能跑完的實測指令（AGENTS.md 的里程碑停頓），並提示跑 retro。

## 做事時要守的

- **派什麼**：只派 `python <yunstack>/tools/state_ctl.py dispatchable` 列在「可派」的規格。被推定鎖住的，等推定確認後才派，避免在未確認前提上白做工。
- **怎麼派**：
  - 開下一份規格前，`.yunstack/state.json` 有 `todos`（審查留下的待辦）就先列給使用者，問要不要併進這份規格一起修；併進來的在規格寫明，修掉後從 `todos` 刪掉。
  - 還沒有 `spec.md` 的規格，先派 `spec_writer` 崗位另開 session 走 write-spec：`<平台> spawn --role spec_writer --task <任務單>`；若平台回報「沒開幫手，請主 session 自己做」，主 session 自己走 write-spec。它回報的拷問題目照下面「子 session 的題目」改寫成白話再問人；收下寫好的規格、`--stage pre` 通過後用 `<平台> accept <位址>` 回報。
  - 若平台回報「沒開幫手，請主 session 自己做」（或 `<平台> capabilities --check helpers` 回報不支援）：不開幫手，主 session 照先後一次做一份，自己照 implement Skill 做完再走 ship；下面的 wait_done、wait_any、read、send、accept 都跳過，`sessions` 不用寫。
  - 派實作前跑 `python <yunstack>/tools/check_spec.py <規格> --stage pre`；列出還沒問過的「Claude 加」時，把那些條目原文列成清單用選項框問使用者，題目寫「現在是發現問題最便宜的時候；實作後才改，要多一輪實作和審查」。同意的改標「Claude 加，使用者同意 <當天日期>」，不同意的從規格刪掉（編號不補），再跑一次 `--stage pre` 通過才派。
  - 派工用 `<平台> spawn --role implementer --task <任務單> --worktree <資料夾> [--spec <規格>] [--done-marker "<標記>"]`，規格狀態改 `active`。工作資料夾開在專案裡的 `.claude/worktrees/<規格編號>`，linked worktree 直接用 `git worktree add .claude/worktrees/<規格編號> -b feat/<規格>` 開。隔離工作區建立時，Claude 維持 linked worktree，Antigravity（`agy`）改用獨立完整複本（`sandbox_worktree.py create <名> --engine antigravity`），讓 `agy` 能自行 `git commit`。派工登記看 `spawn` 回報：印「已登記」就不必動 `sessions`（沒給 `--spec` 會照分支名對規格）；會自動登記的平台在沒有可讀的 state.json 時 spawn 會拒絕、不開 session，照訊息先跑 `state_ctl.py init` 或修檔；印「沒登記」就手動寫進 `.yunstack/state/runtime.json` 的 `sessions`（子 session 的登記放這裡、不進版控，state.json 只放慢慢變的資料）；印「沒開幫手，請主 session 自己做」則改由主 session 自己做。
  - 原型或美術換階段（例：v2→v3、版面→美術）：下一階段開新 session 派，不沿用上一輪的 session；任務單與附件不放上一輪的截圖或截圖路徑，要沿用的結論寫成文字，避免舊版視覺細節干擾下一階段。
  - 派工時寫一行「派了誰、用哪個模型、為什麼」，讓使用者與複盤看得出分工依據。
  - 任務單不重貼專案規則檔已有的共用規則，避免和規則檔漂移並省脈絡。
- **等**：等待單一子 session 完成時優先用 `<平台> wait_done <位址> --marker "<完成標記>" --bg`（背景執行，依平台層統一回報確認目標印出完成標記且已結束或閒置完成，或依平台層指示直接等自動通知）；多子 session 通用等待用 `<平台> wait_any --bg`。收到平台層的認證阻塞通知（如 `blocked (auth)`）時，先跑 `<平台> triage_auth <位址>` 依統一結果處置（誤報仍在工作就續等、誤報已完成就直接收件、真實阻塞或無法判讀才人工介入；平台細節見 `platforms/<runtime.platform>.md`）。
- **被叫醒**：每次都照 `sessions`（`state_ctl.py handoff` 產生的交接檔或 `.yunstack/state/runtime.json`）巡檢全部子 session（`<平台> read <位址>`），不只看叫醒你的那個，避免漏掉其他同時卡住或完成的幫手。
- **子 session 的題目**：
  - decision-rules 第 1、2 列：改寫成白話再問人，先說這題在決定什麼、選錯會怎樣，再用 `<平台> send` 回答。
  - 人不在時寫進 state.json 的 `questions`，跳去派不依賴它的規格。
  - 第 3 列「跨規格的程式介面」由主 session 決定並寫明理由；影響 2 份以上規格時，是問顧問的建議時機，但不強制。
- **收尾**：implement 回報做完就走 ship；若實作者為 Antigravity（`agy`）在獨立完整複本（clone）完成並自行 `git commit`，先以 `sandbox_worktree.py fetch <複本路徑>` 帶回分支再銜接審查與 ship；若實作者在 linked worktree 或受限環境中無法自跑測試或 commit（平台專屬限制見 `platforms/<runtime.platform>.md`）而附待代跑清單回報，由主 session 於主機在該工作區檢視變更、代跑測試（含 TDD 紅／綠燈驗證、`run_checks.py`、`check_spec.py --collect` 與 `--stage post`）並代為 commit，取得 commit hash 後再銜接審查與 ship。審查任務若同樣因受限環境無法執行驗證指令，亦由主 session 在主機代跑重現或驗證指令。
- **回報驗收通過**：收下並檢查過 implement 的回報、要進 ship 時，執行 `<平台> accept <位址>`：程式照 `runtime.auto_archive`、`runtime.auto_archive_keep` 封存（內容仍可讀）或保留，並從 `sessions` 移除。其他崗位在主 session 收下產出後各回報一次，時機寫在派它的 Skill。還沒收下的不回報；結束碼不是 0 就照訊息排除後重跑同一個指令。封存後審查或使用者才退回的修正，照上面「怎麼派」另開新的實作 session，不叫回已封存的；任務單附規格、`review.md` 要修的列與原本的分支和工作資料夾。
- **換手**：看 `runtime.auto_handoff`。`true`：每份規格 ship 完（已合併或列進「等你測」）就交給 handoff 換主 session，不看上下文用量，讓每份規格都在乾淨脈絡裡協調。`false`：不自動換，人說換才交給 handoff；但每次 `state_ctl.py merge`／`merge-pr` 合併成功都會在輸出最後印一段換手提醒和 `state_ctl.py handoff` 指令（不因 `runtime.auto_handoff: false` 靜音），換手前再派工也會先警告，避免長對話累積過高快取讀成本。額度到門檻要等、人說要關機，不論開關都交給 handoff。
- **額度用完**：還有帳號沒到門檻就換帳號派；全部到門檻（`platform_ctl.py spawn` 開了多帳號選配時會回停派、結束碼 2）時停派，把最早的刷新時間寫進 state.json 的叫醒時間，刷新後自動接著派、並叫卡在額度訊息的子 session 繼續，不等人，讓夜間或長時間開發能自動續跑。

## 零件

在專案根目錄執行 `python <yunstack>/tools/workflow_config.py --modules`，印出的是開關開著的零件（路徑相對於 `<yunstack>`）。本 Skill 用到 decision-rules、advisor、experiment-rules；沒印出來的不讀。
