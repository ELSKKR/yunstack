---
name: set-mode
description: 切換工作模式 default／sleep／limit：把模式與 sleep 合約寫進 state.json、通知進行中子 session，切回 default 時交出夜間完成告知與待決定彙整。使用者說「我去睡了」「額度快沒了」「我回來了」或打 /set-mode 時使用。
---

# set-mode

`<yunstack>` 指 yunstack 所在資料夾；在 yunstack repo 裡就是 `.`。`<平台>` 指 `python <yunstack>/tools/platform_ctl.py`。

## 何時用

- 使用者說「我去睡了」→ sleep；「額度快沒了」→ limit；「我回來了」→ default。也可以直接打 `/set-mode <模式>`。

## 三種模式

default 是平常的做法，照各 Skill 原本的規則。另外兩種和 default 不同的地方：

| 項目 | sleep | limit |
|---|---|---|
| 打擾你 | 不打擾，寫待決定 | 照常 |
| 派工 | 只派不依賴推定的 | 單線、降模型 |
| 對外動作 | 只能本機 commit | 照常 |
| 交給你的事 | 無 | 看畫面、貼輸出 |

## 目標

模式寫進狀態檔，主 session 與每個子 session 都照同一個模式做事；人回來時一次拿到夜間做完的與要他拍板的。

## 完成條件

1. **進 sleep**：
   - 要問人的題目已先問完，避免人離開後所有任務卡死；人沒答就走了的，寫成待決定（見限制），才能進 sleep。
   - 合約已和人說好：要做完什麼、准做什麼、卡住幾分鐘就停。
   - 指令：`python <yunstack>/tools/state_ctl.py mode sleep --done-when "<要做完什麼>" --allowed "<准做什麼>" --stuck-minutes <分鐘>` 結束碼 0。缺合約或待決定缺欄位會被擋。
   - 早上要叫醒的話，`mode.wake_at` 已填。
2. **進 limit 或切回 default**：指令：`python <yunstack>/tools/state_ctl.py mode <limit|default>` 結束碼 0。
3. **通知**：指令：`<平台> broadcast "<新模式與要守的>"` 結束碼 0，讓進行中的子 session 同步切換行為。
4. **從 sleep 切回 default**，交給人兩樣：
   - 夜間完成告知：列出夜裡進到 ship 的規格與完成告知路徑，各附一句做了什麼。
   - 待決定彙整：直接貼上 `mode default` 印出的「夜間待決定」段，每題有問題、為何卡住、建議答案。
   - 人拍板的題目從 `questions` 移除；確認了的推定改 `confirmed: true`。

## 限制

**sleep**：
- 不打擾人。卡住的題目寫進 state.json 的 `questions`，每題要有 `why`（為何卡住）與 `suggest`（建議答案），然後跳去做不依賴它的工作，避免整條排程停擺。
- 只派 `state_ctl.py dispatchable` 列在「可派」的規格；新的推定照 decision-rules 記下，依賴它的下游不派。
- 不准 push、刪除或做任何對外動作，只能本機 commit，避免無人看顧時發生不可逆異動（由 `hooks/safety_guard.py` 把關）。
- 超出合約「准做」的事、或卡住超過合約分鐘數，就停下寫待決定，不自己擴大範圍。

**limit**：
- 不做順手檢查。
- 把人做比較便宜的事交給人：看畫面、跑指令貼回、讀長文件，把有限的 AI 額度留給改程式與推理；寫清楚步驟與要貼回什麼。不交 `/compact`、填測試資料。

## 零件

在專案根目錄執行 `python <yunstack>/tools/workflow_config.py --modules`，印出的是開關開著的零件（路徑相對於 `<yunstack>`）。本 Skill 用到 decision-rules、git-pr；沒印出來的不讀。
