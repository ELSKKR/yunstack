---
name: ship
description: 一份規格做完後，依序跑審查、產生完成告知 HTML、照合併門檻合併或列進「等你測」。主 session 收到 implement 回報做完時使用。
---

# ship

`<yunstack>` 指 yunstack 所在資料夾；在 yunstack repo 裡就是 `.`。`<規格>` 指這次的 `specs/<編號-名稱>`。`<平台>` 指 `python <yunstack>/tools/platform_ctl.py`。

## 何時用

- implement 回報一份規格做完（附 commit hash；若為 Antigravity 於獨立完整複本自行 commit，先用 `sandbox_worktree.py fetch` 帶回分支；若於 linked worktree 沙盒交件而未 commit，主 session 先於主機在該 worktree 檢視變更、補跑必要檢查並代為 commit 後進入本流程）。

## 目標

一份規格依序經過：審查 → 結果驗收 → 完成告知 → 合併門檻；審查與結果驗收跑哪幾個看 `review.acceptance`。

## 完成條件

1. 指令：`python <yunstack>/tools/check_spec.py <規格> --stage post` 通過。疊分支時加 `--base <下層分支>`。自己再跑一次，不只看回報，避免只憑口頭摘要遺漏缺項；第 3 步處理完 `review.md` 後再跑一次（處理欄空白的 `important` 會被擋）。也在專案根目錄跑 `python <yunstack>/tools/run_checks.py`：每回合的 Stop hook 不跑 `verification.slow_checks`，ship 這裡全部跑，確保慢速檢查在合併前全過。
2. 先跑 `python <yunstack>/tools/change_scope.py <base>`（`base` 同 review Skill 第 1 步），不論驗收方式一定跑，才能偵測敏感檔與實際改動範圍。照它印的 `acceptance:` 跑審查與結果驗收，不直接看 `review.acceptance`：設定是 `result` 但改動含可讀的程式碼或設定檔時，它印 `both`。有「不過」就退回 implement，附原文；原本的實作 session 進 ship 時已回報驗收通過（見 dispatch），所以退回一律由 dispatch 另開新的實作 session。
   - `code`：只跑 review Skill。
   - `result`：不跑 review，只跑 blackbox-test Skill。
   - `both`：先跑 review，過了才跑 blackbox-test（結果驗收要開沙盒，比較貴）。
   Spec 軸看這次實際派了誰（review 回報的崗位清單），不看設定，確保以實際執行為準：
   - 派了 `reviewer_spec`：它對每個 FR／NFR 編號都給了「過」；「待人工驗收」照列、不算不過。
   - 沒派 `reviewer_spec`（該等級設 0，或沒跑 review）：`情境：` 條件一律列進「等你測」。
   - 跑了 blackbox-test 時，`情境：` 條件改看 `<規格>/acceptance.md` 的過／不過，不再因沒有 spec 崗位而列進「等你測」。
   改動命中下方合併門檻要等人測的項目時，叫 review 時要它對 review_plan 加 `--high-risk`。
   派 blackbox-test 前看第 1 步 `check_spec` 印的 `[WARN]`：說 `testing.sandbox_level` 點不了畫面的，先改等級或把那幾條標「待人工驗收」再派，避免白跑沒有畫面能力的黑盒驗收。
3. 審查結果照等級處理，寫在 `<規格>/review.md` 的處理欄：
   - `important`：必修（處理欄寫「已修 <commit>」），或寫一句理由關掉（「關掉：<理由>」）；還有沒處理的就退回 implement，附這些列並寫是哪一類問題，每條都要求「為這個修正補異常輸入測試（壞檔、舊名、缺底這類）」與根因掃描（用到同一個判斷的每個呼叫處，修了或為什麼不用修，寫法見 review Skill 第 8 步），避免只修表面症狀。
   - `nit`：不退回，只列進完成告知。
   - `pre-existing`：改動前就有，記錄、不擋。
   - 停損（由 review_plan 判斷，照它印的 `kind` 走，不停下等人）：修正輪還在收斂（這輪 `important` 比上一輪少、沒有一條是上一輪修正帶出的）就再排修正輪；沒在收斂、上次完整審查後修正輪已 4 次，或完整審查到 `review.max_rounds` 還有沒處理的 `important`，就排收斂輪（先根因掃描整份改動，再派新開的審查員看整份改動；每份規格只有一次）。結果驗收退回後修好再送，也重跑第 2 步，review 照修正輪審。
   - 分流（收斂輪之後，`kind` 是「分流」）：剩下的 `important` 有任一條是 `reviewer_security` 報的、類別「安全」、或位置在 `review.sensitive_paths` 的檔案上，review_plan 印「停下等使用者」、結束碼 1：一定停下問使用者要修還是關掉（「關掉：<理由>（使用者定 <日期>）」），不自動放行。其餘印「可以合併」：處理欄寫「轉待辦：<一句話>」，完成告知列成已知限制，照樣往下合併；合併後在主幹把每條記進 `.yunstack/state.json` 的 `todos`（`text`、`from_spec`、`finding`）。改動碰到敏感檔但剩下那條不在敏感檔上，照樣轉待辦，合併仍走下方「等你測」。
4. 完成報告看 `review.completion_report`（沒寫算 true）：三樣是白話總覽、`report.html`、使用者回 OK 時記下的 commit。
   - true：先請「完成告知總覽」崗位（`<平台> spawn --role notifier_summary --task <任務單> --worktree <資料夾>`）寫 `<規格>/overview.md`：用改前、改後對照，白話、簡潔；主 session 讀過、收下後用 `<平台> accept <位址>` 回報。再跑 `python <yunstack>/tools/report.py <規格>`，預設存成 `<規格>/report.html`；要放別處加 `--out <檔案>`。「怎麼測、風險、怎麼還原」三區由它從 `proof.md`、`review.md` 產生，不另外寫。
   - false：三樣都不做：不派 `notifier_summary`、不產 `report.html`、不記 OK 時的 commit，也不因為缺它們擋合併。
5. 照下方合併門檻決定：已合併，或列進「等你測」並附完成告知路徑。
   - 使用者測完回 OK 時，執行 `python <yunstack>/tools/state_ctl.py approve <規格> <當下 commit>` 記下核准。
   - 合併前一律執行 `python <yunstack>/tools/state_ctl.py ready <規格> <要合併的 commit>`：它照下方合併門檻判斷要不要等使用者測（要等就要有核准、且核准的就是這個 commit）、完成報告開著時檢查總覽與 `report.html`、`git.remote_mode` 是 `pr-workflow` 時查 PR 的 CI 與品質門檻全過，並比對 `review.md` 最後一輪之後有沒有還沒審的程式；缺任一樣就結束碼 1、列出缺哪樣，不准合併。它也印出 `decisions.md` 的 `assume` 條目（合併前看過）與換手提醒。規格已在主幹直接結束碼 0；`upstream-fork` 一律結束碼 1，上游 PR 由對方合併。
   - `git.remote_mode` 是 `pr-workflow` 時：送審前先跑 `python <yunstack>/tools/state_ctl.py open-pr <規格>` 開 PR，等 CI 與品質門檻跑完再送審；合併用 `python <yunstack>/tools/state_ctl.py merge <規格> <要合併的 commit>`，它先跑上面的 `ready`，過了才用 `gh` 合併（草稿先轉正式）。不用等使用者測的，全綠就由主 session 合併，不等使用者 OK；`merge`、`merge-pr` 每次合併成功都在輸出最後印換手提醒與 `state_ctl.py handoff` 指令。不屬於規格的分支（例：修複盤問題）改用 `python <yunstack>/tools/state_ctl.py merge-pr <commit> --review <審查紀錄檔>`，不直接跑 `gh pr merge`，避免沒審過就合併。檢查列出沒審的程式時就補審；只有使用者看過清單仍同意，才加 `--user-ok`。
   - 合併後（完成報告開著時）執行 `python <yunstack>/tools/report.py <規格> --merge-commit <合併那筆>` 重新產生完成告知，「怎麼還原」才有 `git revert -m 1` 指令。

## 合併門檻

依 `review.human_merge_gate`，下列改動要等人測過才合併；其餘 CI 與品質門檻都綠就合併，事後列在完成告知。沒有遠端的專案同樣適用（本機合併）。

不論下表哪個值，下列情況一律列進「等你測」，不自動合併：
- 規格有「待人工驗收」的條件（待人工驗收代表尚未驗證通過）；「合併後驗證」是合併後由主 session 在主幹自驗，不列進「等你測」。
- 第 2 步 `change_scope.py` 的 `sensitive:` 行不是「（無）」（CI 設定檔、安裝程式等高風險敏感檔，改壞影響整條開發管線）；不論驗收方式。

| 值 | 要等人測的 |
|---|---|
| `ui-and-risk` | 畫面操作變、花真錢、動使用者資料、啟動或安裝方式變、有真機未驗證項目 |
| `all-prs` | 全部 |
| `release-only` | 只有發布給別人用的那一個 |
| `upstream-pr` | 只有要送給上游原作者的 PR，送出前等人看 |

## 限制

- 不重做 implement 的工作，避免主 session 耗費大量脈絡；只有介面約定改了，才讀 diff 逐條對照。
- CI 與品質門檻都綠才合併，避免把失敗的改動帶進主幹。
- security 崗位還有沒處理的 `important` 時不合併，不論合併門檻，避免安全風險進入主幹。
- 用 merge commit 合併，讓完成告知的還原指令成立。
- 疊在一起的 PR，下層要你測時，上層也一起等，避免下層修改後連帶影響上層驗證。

## 零件

在專案根目錄執行 `python <yunstack>/tools/workflow_config.py --modules`，印出的是開關開著的零件（路徑相對於 `<yunstack>`）。本 Skill 用到 proof、git-pr、ci-gate（blackbox-test 自己讀它的零件）；沒印出來的不讀。git-pr 在 `git.remote_mode` 是 `local-only` 時不適用，ci-gate 在 `cicd.tier` 是 `off` 時不適用。
