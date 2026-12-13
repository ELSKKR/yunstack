# 未驗證：寫範本的機器沒有 Docker，沒實際 build 過。說明見同資料夾 README.md。
# Python 專案的例子；其他語言換掉 FROM、安裝那行與 CMD。
FROM python:3.12-slim
# 測試用一般使用者跑，不用 root
RUN useradd --create-home tester
WORKDIR /work
# 一個資料夾一行，只複製測試要的；整個專案資料夾可能夾帶 .env、金鑰。換成專案的路徑
COPY requirements.txt ./requirements.txt
COPY --chown=tester src ./src
COPY --chown=tester tests ./tests
# requirements.txt 要帶雜湊（pip-compile --generate-hashes 產生）：只裝鎖定的版本，且只裝 wheel、不跑套件的安裝腳本
RUN pip install --no-cache-dir --require-hashes --only-binary :all: -r requirements.txt
USER tester
# 換成專案的測試指令（與 verification.checks 原本那行相同）
CMD ["python", "-m", "unittest", "discover", "-s", "tests"]
