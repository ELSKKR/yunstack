---
name: review
description: 審查目前分支相對主幹的改動：照 review_plan 派 standards、bugs、security、spec 崗位平行審，再由 verifier 一次確認全部發現，結果寫進規格的 review.md。ship、里程碑收尾、commit 或開 PR 前使用。
---

# review

`<yunstack>` 指 yunstack 所在資料夾；在 yunstack repo 裡就是 `.`。`<規格>` 指 ship 給的 `specs/<編號-名稱>`；沒給就只回報、不寫檔。流程參考開源 code-review 指令，出處見同資料夾 `NOTICE.md`。

1. 比對基準 `base` 是 `verification.review_rules_ref`（沒寫時是 `git.main_branch`）；第 2 步的工具自己讀，不用傳。疊分支（這個分支開在另一個還沒合併的功能分支上）時，第 2 步在 `review_plan.py` 後面加下層分支名稱當 `base`，`check_spec.py` 也加 `--base <下層分支>`，下層分支的檔案才不會算進這份改動。要不要審由 ship 照 `review.acceptance` 決定，本 Skill 被叫到就審。
2. 派誰：執行 `python <yunstack>/tools/review_plan.py --spec <規格> --write-tasks --json`（沒有 `<規格>` 時不加 `--spec`）；ship 說命中高風險時加 `--high-risk`。照印出的崗位、個數與等級派，不自己增減、不在清單外加派（不想派某崗位就在 `review.levels` 設 0），避免審查寬鬆或重複派工。
   - 結束碼不是 0 就停下、不派任何審查者，把印出的原文交回 ship：`check_spec` 沒過或「根因掃描沒寫」的退回 implement；「停下等使用者」的交 ship 問使用者。
   - `kind` 是「收斂輪」：照 `note` 先做涵蓋整份改動的根因掃描寫進 review.md，再派清單上的審查者，每個都新開 session，不沿用之前任何一輪的審查 session。
   - `kind` 是「分流」：不派審查者，把 `note` 與 `todos` 原文交回 ship。
   - `kind` 是「修正輪」且 `reviewers` 是空的（沒改到程式碼）：不派審查者，回報 `note` 原文，第 8 步不寫新一輪。
3. 每個審查者的任務單由第 2 步寫好（清單的 `task`，並同時把本輪差異打包成 `diff_file`、主幹 `REVIEW.md` 匯出成 `review_rules_file`，審查崗位直接讀檔不需執行 `git`，避免受限環境呼叫 git 失敗）：規格與標題、規則來源、改動範圍、該崗位要看的與要附的重現、回報規則，以及 `review.static_analysis` 每個工具這次 PR 的掃描結果（照 `<yunstack>/analyzers/<名稱>.yaml`；抓不到時寫明哪個工具、為什麼）。主 session 不手寫、不改任務單。
4. 回報規則裡的類別是固定詞表：正確性、邊界條件、異常處理、根因、舊鍵相容、參數驗證、測試、測試改弱、安全、效能、違反規則、規格不過、規格寫了做法、證據；詞表外的 `check_spec --stage post` 會擋，retro 靠它跨規格計數。
5. 平行派第 2 步的 standards、bugs、security、spec 崗位，引擎與模型照 `.yunstack/roles.yaml`，用 `python <yunstack>/tools/platform_ctl.py spawn --role <崗位> --index <N> --task <清單的 task> --worktree <工作資料夾> --name <不重複名稱>` 派（第 N 個模型；派的比列的多就重複用最後一個）。任務單不存在或是空的，`spawn` 不開 session、結束碼不是 0，避免派出空任務浪費額度；若平台回報「沒開幫手，請主 session 自己做」，由主 session 依清單逐崗位自審。若審查者因受限環境無法執行驗證指令（平台專屬限制見 `platforms/<runtime.platform>.md`），審查者改以靜態讀檔判讀並列出待驗證指令，由主 session 在主機代跑測試確認。
6. 確認：只在第 2 步清單有 `reviewer_verifier` 時派，清單沒有就不派。完整審查：第 5 步有任何發現時派一次；修正輪與收斂輪：只在有發現沒附重現時派（清單上標「只在有發現沒附重現時派」）。派前把各崗位回報原文貼在它任務單的「待確認的發現」一節下面，它逐條確認是不是真的（例：說變數沒定義，就去看是不是真的沒定義；說違反規則，就看那條規則是否管得到這個檔案）。確認不了的刪掉；沒有發現就不派。
7. 修正輪（`kind` 是「修正輪」；審查或結果驗收退回 implement 後再送審都算）：只派清單上的 1 個 `reviewer_bugs`；第 2 步寫的任務單已寫明改動範圍只看 `git diff <since>..HEAD`（`since` 是清單印的上一輪 commit）加上未 commit 的改動，並寫出重點「這次修正新碰到哪些輸入、檔案、呼叫處？每一個異常時會怎樣？」（清單的 `focus`），並附上一輪已報清單（`<規格>/review.md`），要它不重報、也看上一輪的 `important` 有沒有修好。修正輪與收斂輪的任務單都要審查員對每條發現寫明是不是上一輪修正帶出的（是就在說明欄開頭寫 `修正帶出：`），寫 review.md 時照抄；review_plan 靠它與每輪 `important` 條數看修正有沒有在收斂，沒在收斂就排收斂輪，不再逐條補例外，避免修一處冒一處。
8. 寫進 `<規格>/review.md`，全檔只有一張表，欄位「輪次｜崗位｜等級｜類別｜位置｜說明｜處理」：
   - 第 6 步留下的發現每條一列，加在表格末尾，處理欄留空；前幾輪的列不刪不改。沒附該崗位重現的發現（複查員補了重現的除外）剔除，不寫進表，避免未驗證的猜測干擾實作者。
   - 表格上方每輪一個標題 `## 第 N 輪（<HEAD commit>）`（N 用第 2 步印的 `round`），給下一輪找範圍；標題下一行寫 `審查等級：<第 2 步印出的等級>`，修正輪寫 `審查等級：<等級>（修正輪）`，收斂輪寫 `審查等級：<等級>（收斂輪）`（完成告知的「風險」讀這行；review_plan 讀「修正輪」「收斂輪」判斷輪次）。新一輪的標題加在最上面。
   - 這輪的發現都寫完後（沒有 `<規格>` 時是主 session 收下全部發現後），對這輪派的每個審查者與 verifier 各執行一次 `python <yunstack>/tools/platform_ctl.py accept <位址>` 回報驗收通過；沒寫完不回報，還可能要回頭問。
   - 根因掃描：某輪有 `important` 標「已修」、或這輪是收斂輪，就在該輪標題底下寫 `### 根因掃描（第 N 輪）`，用到同一個判斷的每個呼叫處一行：`- <檔案:行號或函式>：已修 <commit>` 或 `- <呼叫處>：不用修：<理由>`。只認這個寫法，寫在別處或自由文字都當沒寫，review_plan 不排下一輪、`check_spec --stage post` 也擋。
9. 回報：第一行寫「發現 N 條（important a、nit b、pre-existing c）」；接著是等級、派了哪些崗位各用哪個模型（有沒有派 `reviewer_spec`，ship 要看）、verifier 刪了幾條；再列各條發現。敏感檔由 ship 自己查，不用轉交。

## 零件

在專案根目錄執行 `python <yunstack>/tools/workflow_config.py --modules`，印出的是開關開著的零件（路徑相對於 `<yunstack>`）。本 Skill 用到 proof、test-integrity、tdd，交給對應的審查崗位讀；沒印出來的不讀。
