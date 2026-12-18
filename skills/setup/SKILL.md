---
name: setup
description: 建立或補齊專案的 yunstack 設定（workflow.yaml、roles.yaml、constitution、AGENTS.md、Stop hook 接線），分兩段跑、每次只問還沒設的。開新專案時使用者打一次；start-project 最後一步會再叫一次。
---

# setup

`<yunstack>` 指 yunstack 所在資料夾；在 yunstack repo 裡就是 `.`。

## 何時用

- 開新專案或接手既有專案時，使用者打一次。
- start-project 最後一步自動再叫一次。
- 每次都先讀現有設定，只問還沒設的；同樣的答案重跑結果一樣。

## 目標

兩段跑完後，專案有這些檔案：
- `.yunstack/workflow.yaml`：開關，從 preset 開始改。
- `.yunstack/roles.yaml`：14 個崗位各自的引擎、模型、思考強度；一個崗位可列多個模型、可混不同家。引擎名稱對應 `engines/<引擎>.yaml`。
  - 內建範本在 `templates/roles/`（`dual-claude-agy`、`single-claude`、`single-antigravity`），可用 `python <yunstack>/tools/workflow_config.py --init-roles .` 依本機 `claude`／`agy` 自動套用（同時有兩者用雙引擎：主 session 用 Claude、其餘用 Antigravity；只有其一時用單引擎）。
  - 審查崗位 `reviewer_bugs`、`reviewer_security`、`reviewer_verifier` 預設 claude、opus、medium；舊的 roles.yaml 缺這三個時補上預設，並告訴使用者補了什麼。
  - 寫規格崗位 `spec_writer` 預設 claude、opus、medium；舊的 roles.yaml 缺它時同樣補上並告知。
- `REVIEW.md`：審查規則。
- `.yunstack/constitution.md` 骨架：只放標題與「開關管不到的專案限制寫這裡」的說明。
- `AGENTS.md`：60 行內的索引。
- `CLAUDE.md`：只有一行 `@AGENTS.md`。
- Stop hook、Safety hook（`hooks/safety_guard.py`，擋直推 main、危險刪除、sleep 時的對外動作）的接線，照 `templates/verification/README.md`；`protected_paths` 設好或改過後跑 `python <yunstack>/tools/protect_sync.py --project .`。

| 段 | 何時 | 問什麼 |
|---|---|---|
| 第一段 | start-project 前 | preset、roles.yaml、平台與引擎、多帳號、遠端、工作區、要不要接 CI |
| 第二段 | start-project 後 | 測試指令、constitution、AGENTS 索引、環境、保護路徑、沙盒、CI 細節、審查規則 |

- 選值題（從選項挑一個值的設定）一律在設定面板問，不在對話裡問，讓使用者能一次總覽所有開關與預設值：兩段都由你直接跑 `python <yunstack>/tools/settings_panel.py --setup` 打開面板，不問要不要開，也不叫使用者自己跑；已有 `.yunstack/workflow.yaml`（bootstrap 安裝時就會建立）照樣開，現有的值與 `.yunstack/recommendations.json` 的推薦值會先填好。指令要等使用者按「完成」才結束，所以放背景執行並等它結束，同時告訴使用者面板已打開、網址、看完按「完成」；結束時指令印出填了哪些值。無瀏覽器或無人值守環境改跑 `python <yunstack>/tools/settings_panel.py --setup --apply --preset <preset> [--set key=value ...]` 直接寫入設定檔（也會自動對齊 git 預設分支到 `git.main_branch`）。再接著做要讀專案或動手的事（偵測沙盒並試跑、找測試指令、`git init` 前先問並在建立後確認 `git.main_branch` 與預設分支一致、constitution 與 REVIEW.md、接線），最後把填的值告訴使用者，不再問一次選值題。平常只想改一兩個值時，使用者自己跑 `python <yunstack>/tools/settings_panel.py`（或加 `--apply --set ...`）。
- 第一段的「平台與引擎」：`runtime.platform`（可選值與差別見 `platforms/README.md`，亦可用 `python <yunstack>/tools/platform_ctl.py capabilities` 查詢目前平台能力），引擎由 `roles.yaml` 的各崗位決定；「遠端」是 `git.remote_mode`；「工作區」是 `workspace`。
- 第二段的「測試指令」是 `verification.checks`，跑很久的（例：沙盒試跑、整套 E2E）再列進 `verification.slow_checks`：每回合 Stop hook 不跑，ship 與 CI 才跑，避免每回合都卡在慢速測試；「環境」是 `environment`；「保護路徑」是 `safety_hooks.protected_paths`；「沙盒」是 `testing.sandbox_level`；「CI 細節」是 `cicd`。

### 多帳號（第一段）

- 每個專案只問一次：已有 `.yunstack/state/multi-account-asked.txt` 或 `.yunstack/accounts.local.yaml` 就不問。不是設定值，所以在對話裡問，不在面板問；無人值守時不問、不寫檔，留給下次。
- 問兩件事：有沒有同一家的多個帳號要輪流用；有的話是哪幾家（Claude、Antigravity，可複選）、各幾個。不偵測帳號、不讀登入憑證。
- 問完把答案寫進 `.yunstack/state/multi-account-asked.txt`（一行，例「沒有」「claude 2、antigravity 2」），不寫帳號名稱或信箱；不寫在 `workflow.yaml`，換 preset 時註解會被洗掉。
- 沒有：不再提。有：先講輪流用多個訂閱帳號可能違反服務條款、風險自負，再請使用者照 `<yunstack>/extras/multi-account/README.md` 的「設定步驟」做他選的那幾家；不自動設定。若 `python <yunstack>/tools/platform_ctl.py capabilities --check multi_account` 回報不支援，照其輸出說明須改用支援多帳號的平台才有效（支援清單見 `platforms/README.md`）。

### 審查規則（第二段）

- 專案根目錄沒有 `REVIEW.md` 時，從 `templates/REVIEW.md.tmpl` 產生，`<主幹>` 換成 `verification.review_rules_ref`；專案規則的空位留給人填，不替人寫。
- `review.static_analysis` 有列工具時，問一次要不要把 `review.levels` 裡 standard 等級的 `reviewer_security` 改成 0；答案寫進設定，不由程式默默跳過，讓開關保持透明。

### 裝沙盒（第二段）

- 專案類型由使用者確認後才算數：`python <yunstack>/tools/workflow_config.py --detect-sandbox` 依特徵檔列出猜測與依據，猜不到或猜到多個都要問。
- 照確認的類型的 `templates/sandboxes/<類型>/README.md` 裝好，並照它的「試跑」跑過一次；試跑通過才算裝好，試跑指令接進 `verification.checks`。
- 缺工具或試跑做不到：`testing.sandbox_level` 降成 L3（人測），告訴使用者缺什麼、裝好後重跑 setup。
- 沒有對應範本的類型不裝並說明。新類型只加 `templates/sandboxes/<類型>/`（含 `detect.txt`），不改本 Skill。
- 接手既有專案時，第一段就把兩段一起問完。

## 完成條件

- 指令：`python <yunstack>/tools/workflow_config.py --show` 結束碼 0。
- 指令：`python <yunstack>/tools/doctor.py --project .` 沒有 FAIL。
- 第二段跑完後，有裝沙盒時，該範本的試跑通過過一次（輸出貼給使用者）。
- 第二段跑完後，指令：`python <yunstack>/tools/workflow_config.py --check-complete` 通過；`verification.checks` 填了測試指令，或 `verification.no_tests_reason` 寫明此專案為何沒有測試。

## 限制

- 只問一次要不要接 CI，預設不接，避免在還沒需要時硬塞 CI 設定。
- 資料夾還不是 git repo 時，`git init` 前先問，避免未經同意建立版本庫。
- constitution 由人寫，不從開關產生，確保硬性邊界反映人的真實決策；骨架之外的內容不替人寫。
- 同一條規則只寫一處，避免多處維護造成漂移：開關放 `workflow.yaml`，專案限制放 constitution，`AGENTS.md` 只當索引。
- 不動 `~/.claude/`；接線只改專案自己的 `.claude/settings.json` 與 git 設定。

## 零件

在專案根目錄執行 `python <yunstack>/tools/workflow_config.py --modules`，印出的是開關開著的零件（路徑相對於 `<yunstack>`）。本 Skill 只在接 CI 時用到 ci-gate；沒印出來的不讀。
