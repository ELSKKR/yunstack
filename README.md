# yunstack

> 語言：**繁體中文（預設）** ｜ English（結構已預留，未來以 `README.en.md` 擴充）

**yunstack** 是專為 AI 輔助軟體工程打造的跨引擎工作流技能棧：把「精簡規格與紅燈驗收」、「宣告式 `workflow.yaml` 與 6 套 Preset」、「Herdr 非同步多代理派工」、「Safety Hooks 與測試沙盒」以及「脈絡防腐閉環（Context Hygiene）」整理成可開關、可替換、可單獨測試的模組化套件。

- **跟著原生 harness 進步**：只接官方公開擴充點（Skill、Hook、`settings.json`），主核心一律原廠 CLI 直連。
- **不汙染本機環境**：`yunstack` 獨立放在本機工具資料夾（以下指令範例皆以 `~/tools/yunstack` 或 Windows 的 `$HOME\tools\yunstack` 為例，若放別處請替換成你的路徑），目標專案只放自己的設定與 hook 接線，不修改 `~/.claude/` 或其他既有專案。
- **開箱即用、可自訂**：安裝時自動對齊專案的 git 預設主分支（`main`／`master`／自訂）並依本機已安裝的 AI CLI 自動套用單引擎或雙引擎 `.yunstack/roles.yaml` 範本；流程開關集中在 `.yunstack/workflow.yaml`，可用瀏覽器設定面板或無瀏覽器指令（`tools/settings_panel.py --setup --apply`）完成設定。

---

## 新手最快上手：把這段貼給 AI 即可完成安裝

只要已經打開任一個 AI CLI（Claude Code 或 Antigravity）並在你的專案資料夾內，直接把下面這段貼給 AI 即可無人值守完成下載、安裝與初始化設定：

```text
請幫我把 https://github.com/ELSKKR/yunstack 安裝到目前這個專案：
1. 若本機還沒有，請用 git clone https://github.com/ELSKKR/yunstack.git 下載到 ~/tools/yunstack（Windows 放到 $HOME\tools\yunstack）。
2. 對目前專案執行安裝腳本並一併自動安裝缺少的外部工具（Windows 用 bootstrap.ps1 -Project . -InstallTools，macOS/Linux 用 bootstrap.sh --project . --install-tools；若只想裝 yunstack 不動外部工具，拿掉該選項即可）。
3. 若需要無人值守完成初始化設定，請執行 settings_panel.py --setup --apply（預設已自動對齊 git 主分支與單／雙引擎 roles.yaml）。
4. 若本機有 Claude Code，執行 claude plugin marketplace add ~/tools/yunstack（Windows 用 $HOME\tools\yunstack）和 claude plugin install yunstack@yunstack，把 yunstack 的 Skill 永久裝進 Claude Code；若本機有 Antigravity（agy），再執行 agy plugin install ~/tools/yunstack（Windows 用 $HOME\tools\yunstack）。
5. 執行 doctor.py --level 1 --project . 確認健檢通過；最後提醒我重開 Claude Code 或 agy（Skill 要重開才會出現），再告訴我怎麼開始第一個規格。
```

---

## 手動下載與一鍵安裝（兩層用法）

### 步驟 0：下載 `yunstack`

**Windows（PowerShell）**

```powershell
git clone https://github.com/ELSKKR/yunstack.git "$HOME\tools\yunstack"
```

**macOS / Linux（Bash）**

```bash
git clone https://github.com/ELSKKR/yunstack.git ~/tools/yunstack
```

### 第一層：預設模式（只裝 `yunstack`，不動外部工具）

只會在目標專案建立 `.yunstack/workflow.yaml`（自動對齊專案預設 git 分支至 `git.main_branch`）、依本機已安裝的 `claude`／`agy` 自動建立 `.yunstack/roles.yaml`（同時具備兩者套用雙引擎：主 session 用 Claude、其餘崗位用 Antigravity；僅具備其一套用單引擎）、將 hook 接線寫進專案自己的 `.claude/settings.json` 並同步受保護路徑規則，最後執行 `doctor.py --level 1` 並列出缺少的外部工具與各自安裝指令：

**Windows（PowerShell）**

```powershell
& "$HOME\tools\yunstack\bootstrap.ps1" -Project .
```

**macOS / Linux（Bash）**

```bash
~/tools/yunstack/bootstrap.sh --project .
```

> 可加上 `-Preset prototype`（Windows）或 `--preset prototype`（macOS / Linux）指定初始 Preset（預設 `personal-app`）；重複執行不會覆蓋既有 `.yunstack/workflow.yaml`、`.yunstack/roles.yaml` 或重複寫入 hook。

### 第二層：全裝模式（一併自動安裝缺少的外部工具）

加上 `-InstallTools`（Windows）或 `--install-tools`（macOS / Linux），除了上述專案安裝外，會依序檢查並自動安裝缺少的外部工具（`git`、`herdr`、`gh`、`claude`、`agy`）；已安裝的不重裝，若有單一工具安裝失敗會印出原因與手動安裝指令並繼續處理其餘工具：

**Windows（PowerShell）**

```powershell
& "$HOME\tools\yunstack\bootstrap.ps1" -Project . -InstallTools
```

**macOS / Linux（Bash）**

```bash
~/tools/yunstack/bootstrap.sh --project . --install-tools
```

---

## 安裝後開始使用

1. **執行環境健檢**（在目標專案根目錄執行）：
   - Windows（PowerShell）：
     ```powershell
     python "$HOME\tools\yunstack\tools\doctor.py" --level 1 --project .
     ```
   - macOS / Linux（Bash）：
     ```bash
     python ~/tools/yunstack/tools/doctor.py --level 1 --project .
     ```
   已具備 Python 3.10+、`git` 與任一個 AI CLI（`claude` 或 `agy`）時，Level 1 健檢 `FAIL` 為 0。
2. **把 `yunstack` Skill 裝進 AI CLI**：
   - Claude Code（裝一次即可，裝完重開 Claude Code）：
     ```bash
     claude plugin marketplace add ~/tools/yunstack
     claude plugin install yunstack@yunstack
     ```
     （Windows PowerShell 把路徑換成 `"$HOME\tools\yunstack"`。`git pull` 更新後執行 `claude plugin marketplace update yunstack` 與 `claude plugin update yunstack@yunstack`。只想試用、不安裝：`claude --plugin-dir ~/tools/yunstack`，只對那一次啟動有效。）
   - Antigravity（`agy`，裝一次即可，裝完重開 agy）：
     ```bash
     agy plugin install ~/tools/yunstack
     ```
     （會自動把 Claude 格式轉成 agy 格式；`git pull` 更新後重跑同一行。）
   - 其他引擎：直接指示讀取 `~/tools/yunstack/skills/setup/SKILL.md` 與 `~/tools/yunstack/skills/yun-help/SKILL.md`。
3. **完成專案設定（瀏覽器或無瀏覽器皆可）**：
   - 開啟本機瀏覽器設定面板完成選值設定（`setup` Skill 與 `start-project` 收尾時也會自動打開；已有的設定會先填好，按「完成」才寫入）：
     ```bash
     python ~/tools/yunstack/tools/settings_panel.py --setup
     ```
   - 無瀏覽器／SSH／AI 無人值守環境直接套用選值：
     ```bash
     python ~/tools/yunstack/tools/settings_panel.py --setup --apply --preset personal-app
     ```
     （可加 `--set runtime.platform=herdr`、`--set git.remote_mode=local-only`、`--roles-template dual-claude-agy` 等覆寫任意開關）
   - 接著在 AI CLI 執行 `setup` Skill，補齊專案自己的 `AGENTS.md`、`CLAUDE.md`、`REVIEW.md` 與 `.yunstack/constitution.md`。

---

## 能力分級

| 等級 | 適用情境 | 需求工具 | 健檢指令 |
|---|---|---|---|
| **Level 1（核心）** | 單引擎規格驅動、紅燈驗證、Stop / Safety Hook、脈絡檢查 | Python 3.10+、`git`、任一 AI CLI（`claude` 或 `agy`） | `python ~/tools/yunstack/tools/doctor.py --level 1` |
| **Level 2（非同步派工）** | 透過 Herdr（`hc`）在隔離 worktree 背景派工與等待 | Level 1 ＋ `herdr`（`hc`） | `python ~/tools/yunstack/tools/doctor.py --level 2` |
| **Level 3（跨引擎與 PR/CI）** | 雙引擎分工（Claude ＋ Antigravity）＋ GitHub PR 與 CI 整合 | Level 2 ＋ 雙 AI CLI ＋ `gh` | `python ~/tools/yunstack/tools/doctor.py --level 3` |

---

## Preset 套餐一覽

- **Stable（正式版）**：
  - `presets/prototype.yaml`：快速原型、個人小工具
  - `presets/personal-app.yaml`：個人桌面／網頁產品開發（預設）
  - `presets/research.yaml`：量化／機器學習／資料科學實驗專案
- **Beta（測試版）**：
  - `presets/beta/oss-contrib.yaml`：開源專案貢獻
  - `presets/beta/legacy-takeover.yaml`：既有專案接手
  - `presets/beta/team-prod.yaml`：多人團隊正式產品

---

## 專案結構與文件索引

| 類別 | 路徑 | 說明 |
|---|---|---|
| 一鍵安裝 | `bootstrap.ps1`、`bootstrap.sh`、`tools/bootstrap.py` | Windows / macOS / Linux 跨平台專案安裝腳本 |
| Skill 與零件 | `skills/yun-help/SKILL.md`、`modules/README.md` | 16 個 Skill 流程地圖與 9 個可替換零件 |
| Preset 套餐 | `presets/personal-app.yaml`、`presets/prototype.yaml`、`presets/research.yaml` | 6 套內建工作流設定範本（含 `presets/beta/`） |
| 崗位範本 | `templates/roles/dual-claude-agy.yaml`、`templates/roles/single-claude.yaml`、`templates/roles/single-antigravity.yaml` | 雙引擎與單引擎 `.yunstack/roles.yaml` 預設範本 |
| 平台與引擎 | `platforms/README.md`、`engines/claude.yaml`、`engines/antigravity.yaml` | 派工平台（`herdr` / `mira` / `subagent` / `none`）與可插拔引擎定義 |
| 靜態分析 | `analyzers/README.md`、`analyzers/sonarcloud.yaml` | 可選靜態分析工具轉接定義 |
| 驗證與沙盒 | `templates/verification/README.md`、`templates/ci/README.md`、`templates/sandboxes/worktree/README.md` | Stop / Safety Hook 接線、三階段 CI 與測試沙盒範本 |
| 核心工具 | `tools/doctor.py`、`tools/check_spec.py`、`tools/lint_context.py`、`tools/settings_panel.py` | 健檢、規格兩階段把關、脈絡衛生檢查、設定面板 |
| 授權 | `LICENSE` | MIT License |
