# 沙盒：Docker（測試在容器裡跑）

> **未驗證**：寫這份範本的機器沒有 Docker，照規則沒有安裝，`Dockerfile` 沒實際 build 過。第一次用的人請回報結果。

容器（container）是一個隔離的小系統：測試在裡面跑，裝的套件、寫的檔案都不會留在本機。

- **適合的 `testing.sandbox_level`**：L1（隔離整合）。測試需要系統層的東西（資料庫、特定版本的工具），或不想讓測試碰到本機時用。只是要讓幾個 agent 分開工作，用 `worktree/` 就夠。
- **要先裝**：Docker（Docker Desktop 或 Docker Engine）。

## 用法

1. 把 `Dockerfile` 複製到專案的 `sandbox/Dockerfile`。
2. 改 `COPY` 那幾行（一個資料夾一行，只列測試要的）、安裝那行與最後的 `CMD`，換成專案的路徑、相依與測試指令。
3. `requirements.txt` 要帶雜湊：用 `pip-compile --generate-hashes` 產生；套件只有原始碼、沒有 wheel 時，在安裝那行加 `--no-binary 套件名`。沒有相依就刪掉 `requirements.txt` 的 `COPY` 與安裝兩行。
4. 在專案根目錄加 `.dockerignore`，至少排除 `.git`、虛擬環境資料夾，映像檔才不會太大。

這幾條照 SonarCloud 的 Docker 規則寫：不用 root 跑（docker:S6471）、不整包複製專案資料夾（docker:S6470）、只裝 wheel 不跑安裝腳本（docker:S8541）、只裝鎖定的版本（docker:S8544）。

## 接進 `verification.checks`

`run_checks.py` 一行跑一個指令、不經過 shell，所以 build 和 run 分成兩行：

```yaml
verification:
  checks:
    - docker build -q -t <專案名>-sandbox -f sandbox/Dockerfile .
    - docker run --rm --network none <專案名>-sandbox
```

- `--rm`：跑完刪掉容器。
- `--network none`：測試連不到網路；測試真的要連網再拿掉。
