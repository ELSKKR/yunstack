# 沙盒：Playwright 無頭瀏覽器（看網頁畫面）

無頭瀏覽器是不開視窗的瀏覽器：agent 用它打開網頁、截圖、讀畫面上的字，不用人坐在螢幕前。`ui_check.py` 打開一頁、存一張截圖、確認一個元素的文字對不對。

- **適合的 `testing.sandbox_level`**：L2（無頭 UI）。`personal-app`、`team-prod` preset 預設就是 L2。
- **特徵檔**：`detect.txt`（`package.json`、`playwright.config.*`、根目錄的 `.html`），setup 第二段用它猜專案類型。
- **要先裝**：Python 3，以及專案自己的虛擬環境裡的 Playwright 和 Chromium。Playwright 不是 yunstack 的相依，不要裝進全域 Python。

## 安裝（只裝進虛擬環境）

在專案根目錄執行（Windows 的路徑；macOS、Linux 把 `.venv-ui/Scripts/python` 換成 `.venv-ui/bin/python`）：

```text
python -m venv .venv-ui
.venv-ui/Scripts/python -m pip install playwright
.venv-ui/Scripts/python -m playwright install chromium
```

- 把 `.venv-ui/` 加進 `.gitignore`。
- Chromium 預設下載到使用者資料夾的共用快取。要放在別處（例如暫存資料夾），安裝和執行時都設環境變數 `PLAYWRIGHT_BROWSERS_PATH=<資料夾>`。

## 試跑

```text
.venv-ui/Scripts/python <yunstack>/templates/sandboxes/playwright/ui_check.py <yunstack>/templates/sandboxes/playwright/example.html --selector "#title" --text 沙盒試跑成功 --shot shots/example.png
```

最後一行是 `[PASS] 包含 '沙盒試跑成功'` 就裝好了。結束碼：0 通過、1 文字不對或找不到元素、2 這個 Python 沒有 Playwright。截圖在讀文字之前就存好，失敗時也看得到當時畫面。

## 接進 `verification.checks`

`run_checks.py` 會把開頭的 `python` 換成跑 yunstack 的那個 Python，那裡沒有 Playwright，所以要直接寫虛擬環境的 python 路徑（用正斜線）：

```yaml
verification:
  checks:
    - python -m unittest discover -s tests
    - .venv-ui/Scripts/python sandbox/ui_check.py web/index.html --selector "#title" --text 首頁 --shot shots/home.png
```

- 先把 `ui_check.py` 複製到專案的 `sandbox/`，`web/index.html`、`#title`、`首頁` 換成自己的頁面、元素和文字。
- 本機伺服器的網址（如 `http://127.0.0.1:<埠>`）也可以，但伺服器要先開好；`ui_check.py` 不負責開伺服器。

## 當證據用

- 截圖存進規格資料夾，例如 `--shot <規格>/shots/after.png`，`proof.md` 寫 `![改後](shots/after.png)`。
- 改前截圖：用 `worktree/` 範本 `create before --base <動工前的 commit>` 開一個資料夾，在那裡照同一步驟拍。
- 不是網頁的畫面（Unity、桌面程式、真機）Playwright 管不到：Unity 用 `unity/` 範本；其他派到有畫面的機器，做不到就標「待人工驗收」。
