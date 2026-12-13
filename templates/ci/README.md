# CI 範本（三階段）

讓採用 yunstack 的專案依 `.yunstack/workflow.yaml` 產生 GitHub Actions workflow。範本寫在 `tools/ci_render.py` 裡：段落要依設定增減，用程式組比文字範本好讀。

## 產生

```
python <yunstack>/tools/ci_render.py <專案資料夾>
```

- 寫到 `<專案資料夾>/.github/workflows/yunstack-*.yml`。改了設定就重新執行一次，不要手改產出的檔。
- 設定縮減後，用不到的舊檔只會警告，不會自動刪除。
- yunstack 不在專案資料夾裡時，檔案中會留下 `<yunstack>`，要換成 CI 上 yunstack 的路徑（安裝方式見 bootstrap 腳本）。yunstack 自己的 repo 就是專案資料夾，路徑是 `.`。

## `cicd.tier` 決定產生哪幾段

| tier | 產出 |
|---|---|
| `off` | 不產生 |
| `upstream-only` | 不產生（以上游的 CI 為準） |
| `fast`、`diff-gate` | Fast Gate |
| `deep` | Fast Gate＋Deep Gate |
| `full-cd` | 三段全部 |

- **Fast Gate**：每個 PR 跑。`trigger: pr-and-main` 在 PR 和推到 main 時跑；`every-push` 在每次 push 時跑。有 Deep Gate 時，推到 main 只由 Deep Gate 跑，同一套測試不跑兩次。
- **Deep Gate**：推到 main、照 `cicd.deep_schedule` 排程（預設每週日 18:00 UTC；空字串不排程）、或手動觸發時跑。`coverage_min_pct` 大於 0 時檢查 Python 覆蓋率。
- **CD**：推 `v*` tag 時重跑檢查，再建立 GitHub Release。

## 每段都跑的內容

1. 取出程式碼、裝 Python：版本是 `environment.pinned_runtime`；它寫的是 `none`、`lock-existing`、`follow-upstream` 時用預設 3.12。版本要加引號（`"3.10"`），沒加引號會被讀成 3.1，設定檢查會擋。
2. `cicd.setup`（選填）：跑測試前的準備，例如安裝測試相依套件。
3. `verification.checks`：照順序各跑一次。checks 是空的、也沒寫 `no_tests_reason` 時，產生器拒絕產出。

## 機器與 action 版本

- `cicd.runs_on`（選填，預設 `ubuntu-latest`）：每個 job 用的 GitHub runner（執行 CI 的機器），例如 `windows-latest`。所有步驟都用 bash 跑，換機器步驟照樣能用。
- 用到的 action（GitHub 上別人寫好的步驟，例如 `actions/checkout`）和版本集中在 `tools/ci_render.py` 的 `ACTIONS` 表；要升版只改那裡，再重新產生。

## Fast Gate 另外跑：規格檢查（`testing.spec_check_in_ci`）

設 `true` 時，Fast Gate 在 checks 之後對 `specs/<分支名>` 跑 `tools/check_spec.py --stage post`（分支名等於規格資料夾名，例 `001-due-dates`）。找不到這個資料夾就印一行「略過規格檢查」，不算失敗。CI 取出的程式碼沒有本機的主幹分支，這一步會先從 `origin/<git.main_branch>` 建一個，讓「功能分支不准帶工作流文件」的比對找得到基準。

## 品質門檻（`cicd.quality_gate`）

| provider | 要設的 secret |
|---|---|
| `sonarcloud` | `SONAR_TOKEN` |
| `codacy` | `CODACY_PROJECT_TOKEN` |
| `codeql` | 不用（用內建的 `GITHUB_TOKEN`） |

- 掃描在 Fast Gate 跑，有 Deep Gate 時也在 Deep Gate 跑，讓 main 有比較基準。
- 缺 secret 時：`fail_on_missing_token: true` 讓 job 失敗；`false` 會跳過掃描並顯示警告。
- SonarCloud 專案還要有自己的 `sonar-project.properties`（`sonar.projectKey`、`sonar.organization`）。
- 從 fork 開的 PR 拿不到 secret：`fail_on_missing_token: true` 時這類 PR 的品質門檻會失敗。
