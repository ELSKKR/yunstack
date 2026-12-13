# 沙盒：Unity 無頭測試（不開編輯器視窗跑測試）

`unity_check.py` 用專案指定版本的 Unity，以 batchmode（不開視窗、不用人點）跑 EditMode 測試，讀 Unity 寫出的結果檔判斷過或不過。EditMode 測試是不進 Play 模式就能跑的測試，最快；PlayMode 測試會進 Play 模式，加 `--platform PlayMode`。

- **適合的 `testing.sandbox_level`**：L2（無頭跑遊戲邏輯）。
- **要先裝**：Python 3（只用標準函式庫）、專案 `ProjectSettings/ProjectVersion.txt` 寫的那一版 Unity 編輯器，且授權已啟用；專案要有 Unity Test Framework 套件（`com.unity.test-framework`，寫在 `Packages/manifest.json`；用指令 `-createProject` 建的空專案沒有，要自己加）。
- **狀態**：2026-12-10 在 Windows 用 Unity 2022.3.62f2、`com.unity.test-framework` 1.1.33 的空專案試跑過，`SandboxSmokeTest` 通過；PlayMode、macOS、Linux、Unity 6 還沒試過。

## 找編輯器的順序

1. `--editor <Unity 執行檔>`，或環境變數 `UNITY_EDITOR`。
2. 有裝 `unity` 指令（Unity 官方 CLI）時，它列出的已安裝編輯器。
3. Unity Hub 的預設安裝資料夾（Windows `C:/Program Files/Unity/Hub/Editor/<版本>/`）。

都找不到就印 `[L3] 缺 Unity 編輯器 <版本>`、結束碼 2；缺 Test Framework 套件時印 `[L3] 缺 Unity Test Framework 套件`，同樣結束碼 2。兩種都是沙盒降成 L3 人測（`testing.sandbox_level: L3`），裝好後重跑 setup。

## 試跑

1. 把 `SandboxSmokeTest.cs` 與 `SandboxSmokeTests.asmdef` 複製到專案的 `Assets/Tests/Editor/`。
2. 在專案根目錄執行：

```text
python <yunstack>/templates/sandboxes/unity/unity_check.py .
```

最後一行是 `[PASS] 結果 Passed：共 1 個…` 就裝好了。結束碼：0 通過；1 有測試失敗、一個測試都沒跑或 Unity 沒寫出結果檔；2 不是 Unity 專案、缺編輯器或缺 Test Framework 套件（降成 L3）。結果檔預設在 `sandbox-results/EditMode.xml`，Unity 的 log 在同資料夾的 `EditMode.log`；把 `sandbox-results/` 加進 `.gitignore`。

- 同一個專案已經用 Unity 編輯器開著時，batchmode 會開不起來，先關掉編輯器。
- 第一次跑要匯入整個專案，可能要好幾分鐘。

## 接進 `verification.checks`

```yaml
verification:
  checks:
    - python <yunstack>/templates/sandboxes/unity/unity_check.py .
```

也可以把 `unity_check.py` 複製到專案的 `sandbox/`，改寫成 `python sandbox/unity_check.py .`。

## 當證據用

- 結果檔就是證據：`--results <規格>/unity-editmode.xml`，`proof.md` 寫通過幾個測試。
- 遊戲畫面、手感這類要看螢幕的，這個範本管不到：標「待人工驗收」。
