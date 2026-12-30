"""部署前檢查：python tests/smoke.py　任何一項不符就以非 0 結束，網站不會更新。

每一項都對應實際發生過的錯誤（BRK-B 被誤判賣出、TSM 幣別、ETF 被當成體質差…）。
離線檢查一定要過；連線檢查最多重試 3 次，避免 Yahoo 偶發逾時擋住部署。
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import pandas as pd  # noqa: E402
import analysis  # noqa: E402
import app  # noqa: E402
import backtest  # noqa: E402

BUY, HOLD = {"強力買進", "買進", "觀察", "避開"}, {"賣出", "減碼", "續抱", "加碼"}


def check(ok, msg):
    if not ok:
        raise AssertionError(msg)


# ---------------------------------------------------------------- 離線
def test_symbols():
    for raw, want in {"2330": "2330.TW", "00631l": "00631L.TW", "brk.b": "BRK-B", "BRKB": "BRK-B", "AAPL": "AAPL"}.items():
        check(analysis.normalize_symbol(raw) == want, f"代號 {raw} → {analysis.normalize_symbol(raw)}")


def fund(**kw):
    base = {"sector": "Technology", "industry": "Software", "currency": "USD", "financial_currency": "USD", "roe": .3,
            "debt_to_equity": .2, "gross_margin": .6, "net_margin": .25, "pe": 20, "pb": 5, "shares": 100.0,
            "fcf_latest": 1000.0, "fcf": [700.0, 800.0, 900.0, 1000.0], "net_income": [800.0, 900.0, 1000.0, 1100.0],
            "revenue_hist": [4000.0, 4200.0, 4400.0, 4600.0]}
    return {**base, **kw}


def test_valuation():
    cheap, dear = analysis.buffett(fund(), 100), analysis.buffett(fund(), 10000)
    check(analysis.buy_advice_ultra(100, cheap)["action"] == "強力買進", "便宜的好公司應為強力買進")
    check(analysis.buy_advice_ultra(10000, dear)["action"] == "觀察", "太貴的好公司應為觀察")
    check(analysis.hold_advice_ultra(10000, dear)["action"] == "續抱", "好公司太貴時，超長線應續抱")
    spike = analysis.intrinsic_value(fund(net_income=[100.0, 900.0, 1000.0, 1100.0]))[1]
    check(spike < .06, f"基期獲利偏低不應拉高成長率（{spike}）")
    check(analysis.intrinsic_value(fund(financial_currency="TWD"))[0] is None, "幣別不同且未換算時不應估值")


def test_annual_dividend():
    def series(dates):
        s = pd.Series(0.0, index=pd.date_range("2024-12-24", "2026-12-22", freq="D"))
        s[pd.to_datetime(dates)] = 1.0
        return s
    nine = ["2024-12-24", "2025-03-27", "2025-06-30", "2025-09-29", "2025-12-22", "2026-03-27", "2026-06-26", "2026-09-28", "2026-12-21"]
    check(analysis.annual_dividend(series(nine)) == 4, "季配息兩年內有 9 次時，一年仍應算 4 次")
    check(analysis.annual_dividend(series(nine[:-1])) == 4, "最近一次還沒除息時，仍應算 4 次")
    check(analysis.annual_dividend(series(["2025-07-03", "2026-07-09"])) == 1, "年配息應算 1 次")
    check(analysis.annual_dividend(series([])) == 0, "不配息應為 0")


def test_missing_days():
    idx = pd.to_datetime([f"2026-12-{d:02d}" for d in range(1, 22)] + ["2026-12-23"])
    h = pd.DataFrame({k: 100.0 for k in ("Open", "High", "Low", "Close", "Volume")}, index=idx)
    analysis._cache[("tw_index",)] = (time.time(), {pd.Timestamp("2026-12-22"): 98.0, pd.Timestamp("2026-12-21"): 1.0})
    out = analysis.fill_missing_days("^TWII", h)
    del analysis._cache[("tw_index",)]
    check(len(out) == len(h) + 1 and out["Close"].iloc[-2] == 98.0, "漏掉的交易日應補上官方收盤")
    check(out["Close"][pd.Timestamp("2026-12-21")] == 100.0, "已有的資料不應被覆蓋")
    h.iloc[-1] = float("nan")
    meta = {"regularMarketPrice": 97.0, "regularMarketTime": pd.Timestamp("2026-12-23 16:00", tz="America/New_York"),
            "exchangeTimezoneName": "America/New_York"}
    check(analysis.fill_last_bar(h, meta)["Close"].iloc[-1] == 97.0, "最後一天空白時應用當日報價")
    meta["regularMarketTime"] = pd.Timestamp("2026-12-22 16:00", tz="America/New_York")
    check(pd.isna(analysis.fill_last_bar(h, meta)["Close"].iloc[-1]), "不是同一天的報價不應使用")


def test_dip_table():
    days = pd.bdate_range("2010-01-01", periods=252 * 12)
    wave = [100 * (1.0004 ** i) * (0.75 if i % 756 > 630 else 1.0) for i in range(len(days))]   # 每三年有半年跌 25%
    d = backtest.dip_table(pd.Series(wave, index=days))
    check(d and 0.18 < d["drawdown"] < 0.26, f"目前跌幅應在 18–26%（{d and d['drawdown']}）")
    one = d["rows"][0]
    check(one["years"] == 1 and one["episodes"] >= 3 and one["up"] == 1.0, f"低點買進一年後應全部上漲 {one}")
    check(one["cagr"] > one["base_cagr"], "低點買進的報酬應高於任何一天買進")
    check(backtest.dip_table(pd.Series(wave[:300], index=days[:300])) is None, "資料太短不應給統計")


def test_repair_unadjusted():
    days = pd.bdate_range("2020-01-01", periods=300)
    px = [400.0] * 100 + [100.0] * 200          # 前 100 天沒有套用 1 拆 4
    h = pd.DataFrame({k: px for k in ("Open", "High", "Low", "Close")}, index=days)
    h["Volume"], h["Stock Splits"] = 1000.0, 0.0
    h.loc[days[250], "Stock Splits"] = 4.0     # 分割記錄在別的日期
    fixed = analysis.repair_unadjusted(h)
    check(fixed["Close"].iloc[0] == 100.0 and fixed["Volume"].iloc[0] == 4000.0, "未調整的分割應被修復")
    h2 = h.copy(); h2["Stock Splits"] = 0.0
    check(analysis.repair_unadjusted(h2)["Close"].iloc[0] == 400.0, "沒有分割紀錄時，真實的大跌不應被改動")


def test_dip_alert_rules():
    import alerts
    check(alerts.parse_dip_rules("0050:30, voo：15%，*:25, bad, x:200") == [("0050.TW", 0.30), ("VOO", 0.15), ("*", 0.25)], "跌幅門檻解析")
    check(alerts.dip_due(0.31, 0.30, False) == (True, True), "跌到門檻應通知")
    check(alerts.dip_due(0.33, 0.30, True) == (False, True), "已通知過不重複")
    check(alerts.dip_due(0.285, 0.30, True) == (False, True), "門檻附近小幅回升不重置")
    check(alerts.dip_due(0.25, 0.30, True) == (False, False), "明顯回升後重置")
    check(alerts.dip_due(0.25, 0.30, False) == (False, False), "還沒跌到不通知")


def test_outlook():
    import backtest
    import json
    import pandas as pd
    days = pd.bdate_range("2000-01-03", periods=252 * 6)
    # 100 漲到 200，跌到 120，再漲回 300：只有一次超過 20% 的大跌，且已經回到高點
    pts = pd.Series([100.0, 200.0, 120.0, 300.0], index=[0, 400, 600, len(days) - 1]).reindex(range(len(days))).interpolate()
    c = pd.Series(pts.values, index=days)
    falls = backtest.crashes(c)
    check(len(falls) == 1 and abs(falls[0]["depth"] - 0.4) < 1e-6 and falls[0]["recovered"], f"大跌統計錯誤：{falls}")
    check(backtest.crashes(c[:700])[0]["recovered"] is None, "還沒回到高點的大跌應標示為未回復")
    o = backtest.outlook(c)
    check([r["years"] for r in o["rows"]] == [1, 3], "資料不足兩段的期間不應列出")
    check(all(r["worst"] <= r["p10"] <= r["p50"] <= r["p90"] <= r["best"] for r in o["rows"]), "百分位順序錯誤")
    json.dumps(o)
    # 每月投入 1 年：直接逐筆買進核對
    m = backtest.monthly_plan(c, 1)
    by_hand = [sum(c.iloc[s + 252] / c.iloc[s + 21 * k] for k in range(12)) / 12 - 1 for s in range(len(c) - 252)]
    check(abs(m["worst"] - min(by_hand)) < 1e-3, f"每月投入計算錯誤：{m['worst']} / {min(by_hand)}")
    # 每年固定成長：任何時候的結果都等於歷史，全部應落在範圍內
    flat = pd.Series([1.0005 ** i for i in range(252 * 30)], index=pd.bdate_range("1990-01-01", periods=252 * 30)).round(12)
    cal = backtest.calibration(flat)
    check(cal["checks"] >= 60 and abs(cal["inside"] + cal["below"] + cal["above"] - 1) < 0.001, f"範圍檢驗錯誤：{cal}")


def test_quiet_hours():
    import alerts
    check([h for h in range(24) if alerts.is_quiet(h)] == [0, 1, 2, 3, 4, 5, 6, 7, 23], "夜間靜音應為 23:00–08:00")


def test_digest_week():
    import alerts
    import datetime as dt
    check(alerts.last_saturday(dt.date(2026, 12, 26)) == dt.date(2026, 12, 26), "週六當天")
    check(alerts.last_saturday(dt.date(2026, 12, 28)) == dt.date(2026, 12, 26), "週一補發上週六那一期")
    check(alerts.last_saturday(dt.date(2026, 12, 25)) == dt.date(2026, 12, 19), "週五還是上一期")


def test_insurer_paper_loss():
    b = analysis.buffett(fund(sector="Financial Services", industry="Insurance - Diversified", roe=.1, pb=1.6,
                              net_income=[-22.0, 96.0, 89.0, 67.0]), 500)
    check(analysis.hold_advice_ultra(500, b)["action"] != "賣出", "保險公司一年帳面虧損不應建議賣出")


def test_page_script():
    for page in (("static", "index.html"), ("site", "index.html")):   # 主網站與 stock.tox.tw 靜態頁
        html = open(os.path.join(ROOT, *page), encoding="utf-8").read()
        js = re.findall(r"<script>(.*?)</script>", html, re.S)[-1]
        ids = set(re.findall(r'\$\("#([A-Za-z]+)"\)', js))
        missing = [i for i in ids if f'id="{i}"' not in html]
        check(not missing, f"{page[0]} 網頁缺少元件 {missing}")
        if shutil.which("node"):
            with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as f:
                f.write(js)
            r = subprocess.run(["node", "--check", f.name], capture_output=True, text=True, encoding="utf-8")
            os.unlink(f.name)
            check(r.returncode == 0, f"{page[0]} 網頁程式語法錯誤：" + (r.stderr or "")[:300])


def test_pages():
    c = app.app.test_client()
    for url in ("/", "/robots.txt", "/sitemap.xml", "/api/version", "/api/defaults"):
        check(c.get(url).status_code == 200, f"{url} 無法開啟")


# ---------------------------------------------------------------- 連線
def test_live():
    rows = app.app.test_client().post("/api/analyze", json={"symbols": ["2330", "0050", "BRKB", "TSM", "VOO", "2881"]}).get_json()
    by = {r["symbol"]: r for r in rows}
    check(not [r for r in rows if "error" in r], f"分析失敗 {[r for r in rows if 'error' in r]}")
    for r in rows:
        for k in ("advice", "advice_long", "advice_ultra"):
            check(r[k]["action"] in BUY and r[k]["reasons"], f"{r['symbol']} {k} 內容不對")
        for k in ("hold", "hold_long", "hold_ultra"):
            check(r[k]["action"] in HOLD and r[k]["reasons"], f"{r['symbol']} {k} 內容不對")
        check(r["price"] > 0 and (r["pe"] is None or r["pe"] > 3), f"{r['symbol']} 股價或本益比不合理 {r['price']} {r['pe']}")
    for s in ("0050.TW", "VOO"):
        check(by[s]["is_etf"] and by[s]["hold_ultra"]["action"] == "續抱", f"{s} ETF 超長線應續抱")
        check(0 < (by[s]["dividend_yield"] or 0) < .2, f"{s} 殖利率不合理 {by[s]['dividend_yield']}")
    check(by["BRK-B"]["hold_ultra"]["action"] != "賣出", "BRK-B 超長線不應賣出")
    a, b = by["2330.TW"]["buffett"]["intrinsic_value"], by["TSM"]["buffett"]["intrinsic_value"]
    fx = analysis.fx_rate("TWD", "USD")
    check(a and b and abs(b / (a * 5 * fx) - 1) < .1, f"TSM 與 2330 內在價值換算不一致 {a} {b} {fx}")
    if by["2330.TW"]["name"] != "台積電":
        print("  提醒：這次抓不到台股中文名稱（不擋部署）")


def main():
    failed = 0
    for name, fn in list(globals().items()):
        if not name.startswith("test_"):
            continue
        tries = 3 if name == "test_live" else 1
        for i in range(tries):
            try:
                fn()
                print("通過", name)
                break
            except Exception as e:
                print("失敗", name, f"（第 {i + 1}/{tries} 次）", type(e).__name__, e)
                if i == tries - 1:
                    failed += 1
                else:
                    analysis._cache.clear()
                    time.sleep(20)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
