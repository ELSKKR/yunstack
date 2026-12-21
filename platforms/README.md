# 平台層（`runtime.platform`）

平台決定主 session 怎麼開幫手。Skill 只寫 `<平台> <動作>`，`tools/platform_ctl.py` 依 `.yunstack/workflow.yaml` 的 `runtime.platform` 翻成實際做法。

| 平台 | 幫手 | 說明 |
|---|---|---|
| `herdr` | 子 session（終端機分頁） | [herdr.md](herdr.md) |
| `mira` | Mira App 裡的對話 | [mira.md](mira.md) |
| `subagent` | 子代理（同一個對話裡） | [subagent.md](subagent.md) |
| `none` | 沒有，主 session 自己做 | [none.md](none.md) |

- herdr 要另外裝，但子 session 能跑 claude 以外的引擎，也能換帳號（`extras/multi-account/`）。
- mira 要裝 Mira App，並在 Mira 對話裡執行；能派多種引擎，帳號由 Mira 自動挑，只能在本機。
- subagent 不用另外裝，只派得出 claude；子代理做完時，結果自動交回主 session。
- none 不派工：派工與原生多代理功能重疊，因此支援關閉；同時只做一份規格，比較慢但最省。
- 多帳號不是平台的值：herdr 要專案有 `.yunstack/accounts.local.yaml` 才啟用；mira 用它自己的帳號清單。

## 7 個動作

| 動作 | 做什麼 |
|---|---|
| spawn | 依崗位派幫手 |
| wait_any | 等任一個做完，巡檢全部 |
| read | 讀回報 |
| send | 傳話給一個幫手 |
| broadcast | 通知全部（模式切換） |
| archive | 封存不刪（直接下，不看自動封存設定） |
| rotate | 主 session 換手 |

另有兩個照 `runtime.auto_archive`（沒寫算開）與 `runtime.auto_archive_keep`（保留的崗位，沒寫算沒有）決定要不要封存的動作：

- `accept <位址>`：主 session 收下產出後回報驗收通過，程式封存或保留那個子 session，並從 `sessions` 移除。只收登記在 `sessions` 的；封存失敗時結束碼非 0、仍留在 `sessions`，可重跑。
- `takeover <新主位址>`：舊主確認新主已接管後封存自己。要新主是從這個對話開出來的才封存，認不出就不動。

每個平台檔寫這 7 個動作在那個平台怎麼做，以及那個平台才有的坑。另外可用 `python tools/platform_ctl.py capabilities [--json] [--check <能力>]` 查詢目前平台的能力與退路；Skill 一律只看 `<平台> <動作>` 的統一輸出與結束碼，不寫任何特定平台名稱或平台 CLI。

## 加新平台

1. 新增 `platforms/<名稱>.md`：寫 7 個動作怎麼對應、有哪些坑。
2. `tools/platform_ctl.py` 每個 `plan_*` 與 `PLATFORM_CAPABILITIES` 加這個平台的分支與能力表，坑寫進程式並補測試。
3. `tools/workflow_config.py` 的 `ALLOWED_RUNTIME_PLATFORMS` 加入新值；若有新的平台 CLI 名稱，加入 `tools/lint_context.py` 的 `KNOWN_PLATFORM_CLIS`；`doctor.py` 有平台專屬檢查時一起加。
4. 本檔的平台表加一列。Skill、零件、其他工具都不動。
