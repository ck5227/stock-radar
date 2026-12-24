# 選股雷達

追蹤台股與美股持股的長期狀態。結合 Mark Minervini（趨勢）與 Warren Buffett（公司體質與價格）的規則，給出持有 5 年以上、半年到一年、約 1 個月三種期間的判斷。

- **<https://stock.tox.tw>**：靜態頁，不會休眠。每個交易日收盤後更新，可看自己的持股與全市場掃描。
- **<https://stock-radar-aaez.onrender.com>**：即時服務（Render 免費方案，閒置會休眠）。可查任何股票、看走勢圖與歷史回測。

> 歷史實測顯示，這些訊號出現後的漲跌和任何一天差不多；這個工具不能預測股市，也不構成投資建議。

## 功能

| 功能 | 說明 |
| --- | --- |
| 我的持股 | 輸入代號即可。清單只存在瀏覽器裡，可用「複製同步連結」帶到另一台裝置 |
| 全市場掃描 | 台股約 100 檔大型股＋美股 S&P 500，列出趨勢與基本面都符合的股票 |
| 歷史上跌到這裡買進 | 過去從一年高點跌到類似幅度時買進，持有 1／3／5 年的結果 |
| 大盤方向與 AI 泡沫警示 | 加權指數、S&P 500、費城半導體指數的均線位置 |
| 手機推播（ntfy） | 持股建議改變、自訂跌幅門檻、每週摘要、故障通知 |

## 檔案

| 檔案 | 說明 |
| --- | --- |
| `analysis.py` | 抓資料、評分、三種期間的建議 |
| `backtest.py` | 歷史回測、5 年持有統計、「跌到這裡買進」統計 |
| `market_scan.py` | 全市場掃描與每日快照（GitHub Actions 執行） |
| `alerts.py` | 手機推播 |
| `app.py`、`static/index.html` | 即時服務與它的網頁 |
| `site/index.html` | stock.tox.tw 靜態頁 |
| `tests/smoke.py` | 部署前的自動檢查 |

## 自動排程（GitHub Actions）

| 工作 | 做什麼 |
| --- | --- |
| `scan.yml` | 收盤後掃描，把結果與靜態頁發佈到 `scan-data` 分支（GitHub Pages） |
| `alerts.yml` | 檢查持股並推播 |
| `deploy.yml` | 推上 `main` 後先跑測試，通過才通知 Render 部署 |

推播需要的 repository secrets：`NTFY_TOPIC`（ntfy 頻道）、`HOLDINGS`（持股代號，逗號分隔）、`STYLE`（`ultra`／`long`／`short`／`both`）、`DIP_ALERTS`（跌幅門檻，例如 `0050:30,*:25`）、`WATCHLIST`（選填）。部署需要 `RENDER_DEPLOY_HOOK`（或 `RENDER`）。

## 在自己電腦上執行

```bash
pip install -r requirements.txt
python app.py
```

開啟 <http://127.0.0.1:5057>。Windows 也可以直接雙擊 `start.bat`。

```bash
python tests/smoke.py
```

## 資料來源與限制

- 股價與財報來自 Yahoo Finance（約延遲 15–20 分鐘）；台股的本益比、股價淨值比、中文名稱與缺漏的交易日採用證交所、櫃買中心的官方開放資料。
- 內在價值是簡化的現金流折現，對景氣循環股與一次性支出多的公司較不準。
- 免費資料只有約 4–5 年財報，基本面無法做歷史驗證。
- GitHub 的排程常延後數小時，推播與掃描不是即時的。
