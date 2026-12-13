# NOTICE

`SKILL.md` 有幾段改寫自下列開源檔案：

- 出處：`anthropics/claude-plugins-official` 的 `plugins/code-review/commands/code-review.md`（GitHub）
- 授權：Apache License 2.0（https://www.apache.org/licenses/LICENSE-2.0）
- 版權：見原 repo 的 LICENSE 與 NOTICE（如有）

## 借用的部分（中文改寫，非逐字照抄）

| SKILL.md | 原文 |
|---|---|
| 第 6 步：平行派多個審查者 | 第 4 步 Launch 4 agents in parallel |
| 第 6 步：只報有把握的、不報純風格 | CRITICAL: We only want HIGH SIGNAL issues…；Do NOT flag code style |
| 第 6 步：standards 只報能引用原句的違反 | Clear, unambiguous CLAUDE.md violations where you can quote the exact rule |
| 第 6 步：bugs 只看改動範圍內 | Only look for issues that fall within the changed code |
| 第 6 步：給審查者改動想做什麼 | each subagent should be told the PR title and description |
| 第 7 步：確認發現、刪掉確認不了的，與兩個例子 | 第 5、6 步 validate the issue…；filter out any issues that were not validated |

## 改了什麼

- 崗位改成 standards、bugs、security、spec、verifier，模型由 `roles.yaml` 指定，可混不同家；原文寫死 haiku、sonnet、opus。
- 原文 agent 3、4 合成 bugs 崗位，另加修 bug 時查根因；安全改由獨立的 security 崗位負責。
- 原文每條發現各派一個驗證者；這裡由一個 verifier 一次看全部。
- 原文把改動前就有的問題當誤報不報；這裡標 `pre-existing` 記錄、不擋合併。
- 加上規格證據審查（spec 崗位）、多輪審查只看新改動、結果寫進 `review.md`。
- 拿掉 GitHub 相關步驟（檢查 PR 狀態、留言、連結格式）；PR 標題與說明改成規格標題。
