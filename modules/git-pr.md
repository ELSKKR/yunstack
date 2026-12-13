# 零件：git-pr（push 與 PR）

- **何時適用**：要 push、開 PR、合併時。`git.remote_mode` 是 `local-only`（沒有遠端）時整份不適用，不讀。
- **開關**：`modules.git-pr`。

## push 與合併

- commit 不問人（可復原）。
- 直推 main、刪分支照 decision-rules 第 1 列（不可逆）處理。
- 推功能分支、開 PR、合併 PR 不問人，照 ship Skill 的合併門檻走。
- 開 PR 用 `python <yunstack>/tools/state_ctl.py open-pr <規格>`（推分支＋開 PR）；`git.open_as_draft` 是 true 就開成草稿。合併用 `python <yunstack>/tools/state_ctl.py merge <規格> <commit>`：合併前檢查過了才合併，草稿先轉正式，用 merge commit 保留規格合併紀錄。

## 限制

- 需求決定文件的 PR 寫完就合併，不放著；放著編號會撞。
- 疊在一起的 PR：下層要你測，上層也一起等，下層修改會連帶影響上層驗證結果。
