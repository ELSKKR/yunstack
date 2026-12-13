# 平台層（`runtime.platform`）

平台決定主 session 怎麼開幫手。Skill 只寫 `<平台> <動作>`，`tools/platform_ctl.py` 依 `.yunstack/workflow.yaml` 的 `runtime.platform` 翻成實際做法。

| 平台 | 幫手 | 說明 |
|---|---|---|
| `herdr` | 子 session（終端機分頁） | [herdr.md](herdr.md) |
| `subagent` | 子代理（同一個對話裡） | [subagent.md](subagent.md) |
| `none` | 沒有，主 session 自己做 | [none.md](none.md) |

- herdr 要另外裝，但子 session 能跑 claude 以外的引擎，也能換帳號（`extras/multi-account/`）。
- subagent 不用另外裝，只派得出 claude；子代理做完時，結果自動交回主 session。
- none 不派工：派工與原生多代理功能重疊，因此支援關閉；同時只做一份規格，比較慢但最省。
- 多帳號不是平台的值：專案有 `.yunstack/accounts.local.yaml` 才啟用。

## 7 個動作

| 動作 | 做什麼 |
|---|---|
| spawn | 依崗位派幫手 |
| wait_any | 等任一個做完，巡檢全部 |
| read | 讀回報 |
| send | 傳話給一個幫手 |
| broadcast | 通知全部（模式切換） |
| archive | 封存不刪 |
| rotate | 主 session 換手 |

每個平台檔寫這 7 個動作在那個平台怎麼做，以及那個平台才有的坑。

## 加新平台

1. 新增 `platforms/<名稱>.md`：寫 7 個動作怎麼對應、有哪些坑。
2. `tools/platform_ctl.py` 每個 `plan_*` 加這個平台的分支，坑寫進程式並補測試。
3. `tools/workflow_config.py` 的 `ALLOWED_RUNTIME_PLATFORMS` 加入新值；`doctor.py` 有平台專屬檢查時一起加。
4. 本檔的平台表加一列。Skill、零件、其他工具都不動。
