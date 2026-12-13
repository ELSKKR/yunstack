# 零件（`modules/`）

零件是多個 Skill 共用的規則片段，一個零件一個檔。`.yunstack/workflow.yaml` 的 `modules.<零件名>` 決定開或關；Skill 照 `python <yunstack>/tools/workflow_config.py --modules` 印出的路徑讀。

## 自訂零件

專案放 `.yunstack/modules/<零件名>.md`，就整份取代這裡的同名零件；9 個零件都適用，Skill 不用改。

1. 複製預設版：在專案根目錄跑 `python <yunstack>/tools/workflow_config.py --customize <零件名>`。檔案已存在時不覆蓋。
2. 改 `.yunstack/modules/<零件名>.md`。第一行的檔頭 `<!-- yunstack-module: <零件名> sha256=<前 12 碼> -->` 記的是複製時預設版的版本，不要刪。
3. `--modules` 會改印專案版的絕對路徑，行尾註明「專案版」。開關關掉的零件，有專案版也不讀。
4. `python <yunstack>/tools/doctor.py` 在預設版更新後印一行提醒和對照用的 diff 指令，不擋。跟上後把檔頭的 sha256 改成提醒裡的新值。

- `decision-rules` 的類別欄只能填 6 個類別（auto、notify、assume、experiment、ask-later、ask-now），或預設第 3 列的「回報主 session」：`check_spec.py` 與完成告知依名稱分區塊。判斷順序、情況描述、列數可以改。
- 不是分流規則的專案規定（例：本機設定檔修改前先備份）寫進專案的 `.yunstack/constitution.md`。
