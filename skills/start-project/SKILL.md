---
name: start-project
description: 開工：拷問需求寫成需求決定文件，產出資料夾樹、相依方向、規格切法與先後，記下用量基準，補完設定後交接。開新專案、setup 第一段跑完後使用。
---

# start-project

`<yunstack>` 指 yunstack 所在資料夾；在 yunstack repo 裡就是 `.`。

## 何時用

- 開新專案，setup 第一段跑完後。
- 已有需求決定文件但還沒切規格時，也從這裡開始。

## 目標

把需求變成一份排好先後的規格清單，然後交接；派工交給新的主 session，讓開發階段在乾淨脈絡啟動。

## 完成條件

1. 有需求決定文件，路徑是 `workspace.decisions_doc`（`python <yunstack>/tools/workflow_config.py --show` 看）：沒有就先拷問，一次問一題，問到能寫出「決定、理由」為止。
2. 給人看的開工產出：
   - 資料夾樹與每個資料夾的用途。
   - 相依方向：哪一層可以引用哪一層。
   - 功能怎麼切成規格、先後順序、哪些可以同時做。
3. 人已確認第 2 點。
4. 已記下用量基準：`<yunstack>/tools/cost.py baseline` 印出當下時間，可加 `--note` 手抄當下用量讀數（例：5 小時用量 20%、每週用量 13%），存進狀態檔；複盤時 `cost.py report` 算這之後花了多少：
   - 指令：`python <yunstack>/tools/state_ctl.py init --milestone <里程碑> --usage "$(python <yunstack>/tools/cost.py baseline)"` 結束碼 0。
   - 切好的規格寫進 `.yunstack/state.json` 的 `specs`（編號、狀態 `todo`、`depends_on`），一份一個 `python <yunstack>/tools/state_ctl.py add-spec <編號> --depends-on <相依,…>`，不手改 JSON；開工時已知的推定寫進 `assumptions`。
   - 指令：`python <yunstack>/tools/state_ctl.py validate` 通過。
5. 已寫推薦檔 `.yunstack/recommendations.json`：格式 `{"設定路徑": {"value": 值, "reason": "理由"}}`，理由寫依據（例：需求決定文件的 Q 編號、偵測到的檔案）；找不到依據的設定不寫。設定面板打開時先填好推薦值、標「推薦」，使用者按「完成」才寫入。
6. 已再呼叫一次 setup 跑第二段：先寫好第 5 點的推薦檔，再由你跑 `python <yunstack>/tools/settings_panel.py --setup` 打開面板給使用者看推薦值（照 setup 的做法放背景等「完成」），不用對話或選項框代替；指令：`python <yunstack>/tools/workflow_config.py --check-complete` 通過。
7. 已呼叫 handoff 結束這個 session，避免把冗長的開工拷問對話帶進後續派工。

## 限制

- 需求的拷問只問需求與想要的結果；實作細節不問人，避免用技術細節干擾需求對齊。
- 拷問時每題先用一句白話說「這題在決定什麼、選錯會怎樣」，再列選項，建議的放第一個。
- 規格只切到「一份規格一個可驗收的結果」；每份規格的內容由 write-spec 寫，這裡不寫。
- 這個 session 不派工，把開工規劃和實際派工分開以保持脈絡乾淨。

## 零件

在專案根目錄執行 `python <yunstack>/tools/workflow_config.py --modules`，印出的是開關開著的零件（路徑相對於 `<yunstack>`）。本 Skill 用到 decision-rules；沒印出來的不讀。
