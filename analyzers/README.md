# 規則掃描轉接層（`review.static_analysis`）

規則掃描工具（例：SonarCloud）是固定規則的程式檢查，和 AI 審查崗位互補。`.yunstack/workflow.yaml` 的 `review.static_analysis` 列要用哪些工具，每個名稱對應這個資料夾的一個轉接檔 `<名稱>.yaml`。審查時讀轉接檔知道去哪裡拿結果；換工具或工具改版時只改轉接檔。

| 工具 | 說明 |
|---|---|
| `sonarcloud` | [sonarcloud.yaml](sonarcloud.yaml)：SonarCloud Web API |

- AI 審查型產品（CodeRabbit 等）不接：和崗位自選模型衝突。
- 開了掃描工具時，setup 會問要不要把 `review.levels.standard.reviewer_security` 改成 0；寫在設定裡，程式不會默默跳過。

## 欄位

| 欄位 | 必填 | 說明 |
|---|---|---|
| `name` | 是 | 工具名稱，和檔名相同 |
| `results` | 是 | 怎麼取得結果：指令或 API、回傳格式 |
| `quality_gate` | 否 | 怎麼看整體過不過 |
| `auth` | 否 | 要什麼憑證、放哪個環境變數；不寫憑證本身 |
| `notes` | 否 | 前提或坑 |
| `fetch_url` | 否 | 程式抓這次 PR 結果的網址；`{pr}` 換成 PR 編號、`{project_key}` 換成專案 key |
| `project_key` | 否 | 專案 key；寫成「檔名: 鍵」就從專案的那個 key=value 檔讀 |
| `token_env` | 否 | 憑證所在的環境變數名稱；有值時以 `Authorization: Bearer` 送出 |

- 值都是字串。沒實測過的值開頭寫「未驗證：」，比照 `engines/*.yaml`；程式讀 `fetch_url` 時會略過這個標記。
- `review_plan.py --write-tasks` 照 `fetch_url` 抓結果寫進審查任務單；抓不到時任務單寫明哪個工具、為什麼。
- `python tools/workflow_config.py --validate` 會檢查：列出的工具都有轉接檔、必填欄位有值、沒有未知欄位。

## 加新工具

1. 新增 `analyzers/<名稱>.yaml`，照上表填欄位；沒實測過的值寫「未驗證：」。
2. 本檔的工具表加一列。
3. 在 `.yunstack/workflow.yaml` 的 `review.static_analysis` 加上名稱。Skill 與其他工具都不動。
