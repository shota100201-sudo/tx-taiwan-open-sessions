# 臺指期近月逐筆資料收檔

這支程式只向[臺灣期貨交易所 OpenAPI](https://openapi.taifex.com.tw/swagger.json)取當期資料。每筆成交保留期交所原欄位及原始順序，按交易日、日盤和夜盤分開存成 gzip 檔。[公開索引](feed/index.json) 包含自 2026 年 11 月 30 日起已核對的歷史盤及後續新增的盤別。12 月 28 日交易日的夜盤於 12 月 24 日下午開盤，12 月 25 日清晨收盤。只提供已收妥的盤別。當期 API 沒有指定過去日期的參數，漏收且未留下原檔的批次不能靠重跑找回。

## 歷史盤來源

11 月 30 日至 12 月 24 日已匯入 18 個交易日的日夜盤。12 月 14 日兩盤仍缺可確認的開放資料來源，請勿視為休市。資料來自[期交所 OpenAPI 每日逐筆](https://data.gov.tw/dataset/20668)，透過 [dj8111 保存的開放資料快照](https://github.com/dj8111/taiwan-stock-datalake)還原單式成交的九個原始欄位，去除空白和缺值占位符，保持逐筆順序。這些歷史盤的 `RawSHA` 對應還原的當日 TX 單式 CSV。[來源對照表](feed/sources.json)列有快照版本、原始檔與轉檔後的雜湊。校驗使用同交易日的期交所行情日報，計入價差對價差的成交量，必要時再計入鉅額交易。

## 使用方式

使用有台北時區資料的 Linux，Python 3.11 以上，不必安裝 Python 套件。在本目錄執行。

| 指令 | 用途 |
| --- | --- |
| `python3 -m unittest -v test_collect` | 用合成資料離線測試，不連線、不修改既有索引。 |
| `python3 collect.py --root /srv/tx` | 向期交所查一次，在指定目錄下更新 `feed/`。省略 `--root` 則使用目前目錄。 |
| `python3 collect.py --root /srv/tx --scheduled` | 供排程執行。依台北時間和開休市表判斷當期，已收即跳過。 |
| `python3 collect.py --root /srv/tx --check` | 離線核對索引、每個檔案的雜湊、交易日、近月、筆數及口數。這一步不會重新下載日報。 |

有留存、可確認來源的同批 OpenAPI 檔案時，可以離線補入。以下檔名為示例。日盤須有日報，單月及價差與報表仍有差額才需要鉅額明細。原檔請存放於發布目錄外。

```sh
python3 collect.py --root /srv/tx --raw /private/TimeAndSalesData.csv \
  --report /private/DailyMarketReportFut.csv --blocks /private/BlockTrade.csv
```

若只剩夜盤逐筆且沒有同期日報，單用 `--raw` 會標為「夜盤先收，待日報複核」。全日檔含同一份夜盤，且核對相符，才會把這盤改成「日報相符」。只收到日盤時，不會把先前待核的夜盤一起改成已核對。

## 來源與核對

- `TimeAndSalesData` 提供逐筆。成交數量 B+S 在單式逐筆欄位保持原值，索引中的 `Volume` 為單邊口數，除以 2 後加總。價差成交按雙邊兩腿除以 4，近月那一腿只用來對帳。日報與逐筆有差額時再核對 `BlockTrade`。不把價差及鉅額補成單式逐筆。
- `DailyMarketReportFut` 核對相同交易日、合約及盤別的開高低收及合計成交量。缺開收盤、時間倒序、中斷逾 30 分鐘、筆數不足 1,000、無法核對的日盤或同一盤別出現不同內容，都會報錯。這些檢查不能保證每一筆成交都沒有缺漏。
- 索引的 `Date` 是交易日，`Start` 是開盤當地日期。夜盤跨午夜，歸至下一個開市日。近月按第三個星期三決定，休市順延，到期日近月日盤到 13:30。內含 2026、2027 年開休市資料。臨時休市、特殊結算及跨出涵蓋年分前，請依[期交所公告](https://www.taifex.com.tw/cht/4/calendar)更新並測試。
- 每次只向必要端點各查一次。遇 403、401 或網頁驗證至少停 24 小時，429 至少停 30 分鐘，若 `Retry-After` 更長則照辦。冷卻期限存在根目錄的 `.pause-until`。請保留這個檔案，所有排程共用同一個目錄。

## 排程與發布

可在自有 Linux 主機安排排程，或將此目錄單獨放入經授權的 GitHub 公開儲存庫。工作流程在非 fork 公開儲存庫的預設分支執行，須啟用 Actions 並允許工作流程寫入該分支。使用標準 Ubuntu runner，不需要個人存取權杖。先測試同庫程式，通過才收檔，最後只提交索引所列的壓縮檔、索引和冷卻期限。發生衝突時不強制推送。請在 Actions 檢查失敗紀錄，尤其是提交失敗時，資料或冷卻期限可能還沒存回儲存庫。

| 台北時間 | 第一次 | 尚未收齊時再查一次 |
| --- | --- | --- |
| 夜盤收盤當天，週二至週六 | 06:47 | 09:47 |
| 日盤交易日，週一至週五 | 17:17 | 20:17 |

這是預定檢查時間，公布以期交所為準。GitHub 可能延後或略過排程，公開儲存庫若連續 60 天沒有活動也可能停用排程。另可從 Actions 手動執行一次，仍遵守冷卻期限。使用前請核對 [GitHub Actions 使用條款](https://docs.github.com/en/site-policy/github-terms/github-terms-for-additional-products-and-features)、[計費](https://docs.github.com/en/actions/concepts/billing-and-usage)及[排程限制](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule)。檔案可直接從本庫讀取。大量下載建議自備有權使用的 HTTPS 靜態主機。

靜態主機只需提供 `feed/index.json` 和索引所列的 `feed/<SHA>.csv.gz`。把主機的發布目錄指到 `feed/`，或先傳壓縮檔、確認可讀後再更新索引。索引宜短暫快取。壓縮檔請原樣傳送，避免設定會自動解壓的 `Content-Encoding: gzip`。下載端以含結尾斜線的 HTTPS 目錄為基底，直接讀取 `index.json` 和同目錄的檔案。索引中的 `SHA` 是未壓縮分盤 CSV 的 SHA-256。工作流程不會把檔案另送到其他主機。

## 開放資料顯名聲明

金融監督管理委員會證券期貨局／臺灣期貨交易所《[每日期貨每筆成交資料](https://data.gov.tw/dataset/20668)》，資料集 20668。年份與每日批次見索引各筆 `Date`，直接下載的批次以期交所原始下載檔的 SHA-256（`RawSHA`）識別。資料集未另列版號。這裡只取出 TX 近月單式成交，按盤別分檔，另計單邊口數。

此開放資料依政府資料開放授權條款 (Open Government Data License) 進行公眾釋出，使用者於遵守本條款各項規定之前提下，得利用之。

[政府資料開放授權條款第 1 版](https://data.gov.tw/license)。利用資料及衍生物時請保留顯名聲明。提供機關未為本程式背書。此聲明適用於上述開放資料，其他來源須各自確認使用權。
