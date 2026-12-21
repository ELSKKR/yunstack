---
name: blackbox-test
description: 結果驗收：另派一個崗位，不看程式碼，只照規格的「情境：」條件實際操作，自己拍證據給過或不過。ship 在 review.acceptance 是 result 或 both 時呼叫。
---

# blackbox-test

`<yunstack>` 指 yunstack 所在資料夾；在 yunstack repo 裡就是 `.`。`<規格>` 指這次的 `specs/<編號-名稱>`。

## 何時用

- ship 呼叫：`review.acceptance` 是 `result`；或是 `both`，且兩軸審查都過了。
- 總驗收（Success Auditor）是另一個 Skill，不在這裡。

## 目標

換一個 agent 照規格重做一遍，抓出 implementer 截錯頁、挑好看的輸入、漏一步這類 Spec 軸看不出的問題。結果寫成 `<規格>/acceptance.md`，交回 ship。

## 完成條件

1. 驗收在一個新的 worktree 跑，停在要驗收的 commit（例：`templates/sandboxes/worktree/sandbox_worktree.py create accept-<編號> --blackbox-spec <規格>`）；看不到 implementer 沒 commit 的東西，也會在建立隔離工作區時直接移除 `review.blackbox.hidden_files`，讓缺少讀檔前 hook 的引擎讀不到實作者證據。
2. 派 `.yunstack/roles.yaml` 的 `blackbox_tester` 崗位，經平台層 `platform_ctl.py spawn --role blackbox_tester`，工作資料夾是第 1 條的 worktree。任務單只給：
   - `<規格>/spec.md` 的目標與 `情境：` 條件；
   - 怎麼啟動（專案 README 或 `verification.checks`）；
   - `testing.sandbox_level`。
   - 不給 diff、`review.blackbox.hidden_files` 列的檔（預設 `proof.md`）、implementer 的回報。
3. 「不看程式碼」照引擎落實：
   - `claude`：派工前先查 `python <yunstack>/tools/platform_ctl.py capabilities --check worktree_hooks`；若平台回報支援，於 worktree 的 `.claude/settings.local.json` 掛 `hooks/blackbox_guard.py --spec <規格>`（範例 `hooks/blackbox-hooks.json.example`），讀白名單外的檔前就擋下；若平台回報不支援，改用下一條（平台細節見 `platforms/<runtime.platform>.md`）。
   - 其他引擎、或沒掛上 hook：交回後由主 session 讀它的逐字稿（agent 每一步的紀錄），找讀過白名單外檔案的動作；有就這次作廢重跑。掃描程式尚未實作；Antigravity 逐字稿位置：資訊不足。查到該引擎有同類的動作前攔截機制，就改接那個。
4. `<規格>/acceptance.md`：格式照零件 proof，一條 `情境：` 條件一段、標題寫 spec.md 上那條的 FR／NFR 編號，每段給「過」「不過」「待人工驗收」，附自己拍的截圖或輸出。
5. 依 `testing.sandbox_level`：L1 跑指令看輸出；L2 再加無頭瀏覽器截圖；L0、L3 沒有能自動操作的情境，全部標「待人工驗收」。
6. 交回 ship：有「不過」，或和 `proof.md` 對不上（一個說過、一個說不過），算不過，退回 implement，兩份證據一起附上；「待人工驗收」列進「等你測」，由人實測確認。主 session 收下 `acceptance.md`（第 3 條的逐字稿檢查也做完）後，用 `python <yunstack>/tools/platform_ctl.py accept <位址>` 回報這個 blackbox_tester 驗收通過；不管結果是過或不過都算收下，作廢重跑的也一樣。

## 限制

- 可讀檔白名單（避免驗收者先看程式碼產生偏見）：`<規格>/`（不含 `review.blackbox.hidden_files`）、`review.blackbox.read_allow` 列的檔（預設根目錄 README、`.yunstack/workflow.yaml`）；只寫 `<規格>/`。
- 不改程式，不修 bug；只驗、只報。
- 不重跑 `指令：` 條件：ship 第 1 步的 `check_spec.py --stage post` 已經跑過。

## 零件

在專案根目錄執行 `python <yunstack>/tools/workflow_config.py --modules`，印出的是開關開著的零件（路徑相對於 `<yunstack>`）。本 Skill 用到 proof；沒印出來的不讀。
