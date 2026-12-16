---
name: write-spec
description: 寫或改一份規格 spec.md（只有目標、完成條件、限制三段），最後跑動工前檢查。由 spec_writer 崗位另開 session 跑；主 session 開新規格、或中途加需求要改規格時派它。
---

# write-spec

`<yunstack>` 指 yunstack 所在資料夾；在 yunstack repo 裡就是 `.`。

## 何時用

- 主 session 要開一份新規格，或改一份規格。
- `amend` 判定要新增或改規格時，也走這裡。

## 誰跑

由 `.yunstack/roles.yaml` 的 `spec_writer` 崗位另開 session 跑，不在主 session 跑。為什麼：讀文件、讀程式碼、起草都很吃上下文，拆出去主 session 才撐得久。
- 主 session 用 `<平台> spawn --role spec_writer --task <任務單>` 派（`<平台>` 見 dispatch）；`runtime.platform` 是 `none` 時主 session 自己跑。
- 要拷問使用者時，spec_writer 把題目回報主 session，不自己開選項框；主 session 改寫成白話（這題在決定什麼、選錯會怎樣）再問使用者，把回答用 `<平台> send` 傳回，維持單一溝通窗口。

## 目標

一份 `specs/<編號-名稱>/spec.md`（編號採三位數前綴），只有三段，段內照標準格式寫：
- `## 目標`：要達成什麼。
- `## 完成條件`：一行一條，每條是下面一種，最後接驗法：
  - `FR-NNN：`（功能性需求）在［觸發條件／情境］時做［動作］，產生［結果］。
  - `NFR-NNN：`（非功能性需求，例如速度、容量、可用性）在［情境］下，［結果］須達到［量化目標值］。目標值要是數字，不寫「很快」「穩定」。
  - 驗法：`指令：<可執行指令>` 或 `情境：<操作步驟與預期看到什麼>`。驗法寫怎麼檢查，不寫怎麼做。
- `## 限制`：一行一條，`CON-NNN：系統 MUST／MUST NOT［內容］，因為［原因］`。只放對這份規格有效的；專案層的放 `.yunstack/constitution.md`，避免規格間重複抄寫。

編號是三位數，FR、NFR、CON 各自從 001 起；同一份規格不重複。proof.md、review.md 都照這個編號對照，所以改規格時舊編號不換號、刪掉的不補號。

範例：

```markdown
## 完成條件
- FR-001：在使用者按「匯出」時，產生 report.csv（使用者定）。
  情境：開啟 App → 按「匯出」→ 看到 report.csv
- FR-002：在匯出測試跑起來時，報表欄位和畫面一致（Q1）。
  指令：`python -m unittest tests.test_export`
- NFR-001：在 1 萬筆資料下，匯出須在 2 秒內完成（拷問第 2 題）。
  指令：`python tools/bench_export.py --rows 10000 --max-seconds 2`

## 限制
- CON-001：系統 MUST NOT 把報表上傳到雲端，因為資料含個資（憲法）。
- CON-002：系統 MUST 存成 UTF-8 with BOM，因為使用者用 Excel 開（使用者定）。
```

每條 FR／NFR／CON 第一行的最後要用全形括號寫來源（後面可接句號；指令、情境寫到縮排的下一行，如上例）。只看這一組全形括號，半形括號和句中其他括號不算來源。來源可以是：使用者定、拷問第 N 題、原型第 N 輪使用者定、Claude 加，或指向既有規則（憲法、Q 編號）；自己加的標「（Claude 加）」，由主 session 問過使用者再改成「（Claude 加，使用者同意 <日期>）」。`check_spec --stage pre` 會擋，確保 AI 補的條目都先取得使用者同意。

做法（how，例如用哪個套件、檔案格式、存在哪）不准寫進規格，交給實作的 AI 決定；只有使用者或需求方在拷問時自己定的做法可以寫，並在那句後面寫出來源，例如「（使用者定）」「（拷問第 3 題）」。上例 `CON-002` 就是這種。

## 完成條件

- 指令：`python <yunstack>/tools/check_spec.py specs/<編號-名稱> --stage pre` 通過。
- 改到人看得到的結果（畫面、名稱、費用、功能取捨、範圍與時間）時，人已確認（decision-rules 第 2 列）。

## 限制

- 目標不清楚就拷問補齊，避免帶著模糊假設開工。
- 不寫做法，不寫 plan、tasks，讓實作階段保有選擇最佳解的空間；例外只有上面說的「使用者定的做法附來源」。`check_spec.py` 不檢查這條，由 review 的 Spec 軸審。
- 寫不出驗法的條件，退回改寫，因為無法驗證就無法判定完工；NFR 寫不出量化目標值，也退回改寫。
- 每條 `情境：` 要在 5 分鐘內跑完，讓驗收能快速反覆執行；情境由誰測不寫進規格。
- 只產精簡三段格式，避免冗長文件佔用脈絡。
- 條件要自己解析輸入（指令語法、檔案格式、畫面文字）時，寫一條 CON 列出支援範圍與不支援的（已知限制），因為範圍沒定時審查會逐輪補例外，一份規格常被退 3–4 輪。
- NFR 目標值寫下前先量一次現況（例：跑現有測試計時）；差距大就先交主 session 問使用者，避免動工後才放寬目標，空等使用者拍板。

## 零件

在專案根目錄執行 `python <yunstack>/tools/workflow_config.py --modules`，印出的是開關開著的零件（路徑相對於 `<yunstack>`）。只讀其中本 Skill 用到的 `decision-rules`、`proof`；沒印出來的代表開關關了，不讀。
