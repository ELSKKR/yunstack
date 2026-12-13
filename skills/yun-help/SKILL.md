---
name: yun-help
description: 回答「該用哪個 yunstack Skill、怎麼開口」：先給答案，最多附一個可直接送出的提示，並寫出答案出自哪個檔案。使用者打 /yun-help 加問題時使用。
disable-model-invocation: true
---

# yun-help

`<yunstack>` 指 yunstack 所在資料夾；在 yunstack repo 裡就是 `.`。

## 何時用

- 使用者打 `/yun-help 問題`。不會自動觸發（檔頭 `disable-model-invocation: true`，比照 pstack `poteto-help`、mattpocock `ask-matt`）。

## 目標

回答「該用哪個 Skill、怎麼開口」，讓使用者自己送出提示；這裡不開始做事。

## 完成條件

1. 先給答案，再附最多一個範例提示（放程式碼區塊，可以直接送出），最後一行寫「出處：<檔案>」。
2. 答案提到的每個 Skill，回答前已讀過它的原文 `skills/<名稱>/SKILL.md`；下方地圖只用來找方向。原文和地圖不一致時照原文答，並提一句「yun-help 地圖過時」。
3. 已用唯讀指令查過會改變答案的專案狀態；只在影響答案時才提，例：

   | 查到 | 答案要改成 |
   |---|---|
   | 沒有 workflow.yaml | 先跑 setup |
   | 設定完整檢查不過 | setup 第二段補完 |
   | checks 是空的 | 驗證沒東西可跑 |
   | 沒有 state.json | 還沒開工 |
   | 模式是 sleep | 說「我回來了」 |
   | 有待決定的題目 | 先答完 |

   - 「workflow.yaml」是專案的 `.yunstack/workflow.yaml`；「state.json」是 `.yunstack/state.json`。
   - 設定完整檢查：`python <yunstack>/tools/workflow_config.py --check-complete`。不過時 dispatch 不派工。
   - checks 是空的：`verification.checks` 沒填，Stop hook 直接放行（`hooks/stop_checks.py`），verify 只會印 `[WARN]`，不算驗證通過。
   - 模式、待決定：讀 state.json 的 `mode.name` 與 `questions`；`python <yunstack>/tools/state_ctl.py validate` 確認檔案能讀。

## 限制

- 不開始做事：跑 Skill 會花額度，使用者問的是怎麼做，就讓他自己送出提示。
- 訊息本身就是要做事（例：「幫我加匯出功能」「把 002 派出去」），不當成求助：照 `skills/dispatch/SKILL.md` 做。
- 需要不清楚時，問一題選擇題，選項：開新專案、中途要改東西、卡住了、想調整工作流；只回答選到的那類。
- 問的東西不在 yunstack 裡（例：Claude Code 內建指令），直接說不在，不硬套成某個 Skill。

## 流程地圖

```text
主線：setup → start-project → handoff → dispatch ⇄ 每份規格（write-spec → implement → verify → ship → review／blackbox-test）→ retro
入口：amend、set-mode（中途插進來，做完回到 dispatch）
獨立：context-cleanup、run-experiment、yun-help
```

| Skill | 段 | 誰觸發 | 做什麼 |
|---|---|---|---|
| `setup` | 主線 | 你打 | 建設定檔 |
| `start-project` | 主線 | 你打 | 拷問、切規格 |
| `handoff` | 主線 | 自動或說 | 換手、安全暫停 |
| `dispatch` | 主線 | 主 session | 派工、等回報 |
| `write-spec` | 主線 | spec_writer | 寫 spec.md |
| `implement` | 主線 | 做事的 agent | 照規格做 |
| `verify` | 主線 | Stop hook | 跑全部檢查 |
| `ship` | 主線 | 主 session | 審查到合併 |
| `review` | 主線 | ship 叫 | 多崗位審查 |
| `blackbox-test` | 主線 | ship 叫 | 不看程式碼實跑 |
| `retro` | 主線 | 你打 | 里程碑複盤 |
| `amend` | 入口 | 你說 | 中途加需求 |
| `set-mode` | 入口 | 你說 | 切 sleep／limit |
| `context-cleanup` | 獨立 | 你打 | 規則瘦身 |
| `run-experiment` | 獨立 | 你打 | 對照實驗 |
| `yun-help` | 獨立 | 你打 | 該用哪個 Skill |

- **主線**：每個里程碑走一遍。你只要打 setup、start-project、retro；其他由主 session、做事的 agent 與 Stop hook 自己串。
- **自動或說**：handoff 在開工完成、上下文超過門檻時自動跑，你說「我要關機了」也會跑。
- **你打**：setup 每個專案一次，start-project 最後一步會再叫一次；retro 在里程碑交付、你實測過之後打，dispatch 會提醒。
- **你說**：amend、set-mode、handoff 不用記指令，直接用說的，主 session 會切過去；也可以打 `/set-mode <模式>`。
- **ship 叫**：review 由 ship 觸發；commit 或開 PR 前也可以自己打。
- **run-experiment**：也可能是主 session 核准做事 agent 的實驗申請；它從不自己跑。
- 每個 Skill 的原文都在 `skills/<名稱>/SKILL.md`。
- 改設定不用手改 YAML：在專案資料夾跑 `python <yunstack>/tools/settings_panel.py` 開設定面板。

## 狀況對照表

| 症狀 | 該怎麼做 | 看哪份 |
|---|---|---|
| 開新專案 | 打 setup，再 start-project | setup |
| 接手既有專案 | setup 第一段一次問完 | setup |
| 派工被擋，說設定不完整 | 補 setup 第二段 | dispatch |
| verify 說 checks 空的 | 填測試指令或寫理由 | verify |
| 想加或改需求 | 直接說 | amend |
| 要去睡了 | 說「我去睡了」 | set-mode |
| 額度快沒了 | 說「額度快沒了」 | set-mode |
| 早上回來 | 說「我回來了」 | set-mode |
| 要關機 | 說「我要關機了」 | handoff |
| 想知道做好了沒 | 直接問 | dispatch |
| 規格一直沒被派 | 看可派清單的原因 | dispatch |
| 做事的 session 上下文快滿 | 不用管，會自動壓縮 | implement |
| Stop hook 一直擋 | 照 verify 讀輸出 | verify |
| 交付前檢查不過 | 照輸出補齊再跑 | implement |
| 審查說不過 | 退回 implement 重做 | ship |
| 里程碑做完 | 實測後打 retro | retro |
| 覺得規則太多 | 打 context-cleanup | context-cleanup |
| 想比較兩個開關 | 打 run-experiment | run-experiment |
| 想改設定、換 preset | 跑 `python <yunstack>/tools/settings_panel.py` | setup |

- 「看哪份」指 `skills/<名稱>/SKILL.md`，回答前先讀那份。
- 可派清單：`python <yunstack>/tools/state_ctl.py dispatchable` 會列出每份不可派規格的原因（推定沒確認、等上游、換手 2 次）。
- 交付前檢查：`python <yunstack>/tools/check_spec.py specs/<編號-名稱> --stage post`，會列出缺的證據、空的「為什麼」、缺的紅燈紀錄。
- Stop hook：同一個失敗修了 `verification.max_failures` 輪（預設 3）還沒好，就停下來回報你。

## 回覆範例

使用者問：「我今晚要睡了，怎麼讓它繼續做？」

````text
直接說「我去睡了」，主 session 會切到 set-mode sleep。睡前它會先把要問你的題目問完，再和你約好：要做完什麼、准做什麼、卡住幾分鐘就停。夜裡只做本機 commit，不 push。

```text
我去睡了。今晚把 002、003 做完，只准本機 commit，卡住 30 分鐘就停，早上 8 點叫我。
```

出處：skills/set-mode/SKILL.md
````
