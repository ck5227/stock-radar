"""選股與持股訊號分析：Mark Minervini (SEPA / Trend Template) 與 Warren Buffett (價值投資)。

資料來源：Yahoo Finance (yfinance)。股價約有 15~20 分鐘延遲。
"""
import json
import math
import os
import urllib.request
import re
import ssl
import tempfile
import threading
import time

import pandas as pd
import yfinance as yf

# 用自己的快取資料夾，避免共用的 yfinance 快取損毀時連帶抓不到股價
yf.set_tz_cache_location(os.path.join(tempfile.gettempdir(), "stock_radar_yf_cache"))

PRICE_TTL = 60          # 股價快取秒數
FUND_TTL = 12 * 3600    # 財報快取秒數

_cache = {}
_lock = threading.Lock()


def _cached(key, ttl, fn):
    now = time.time()
    with _lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < ttl:
            return hit[1]
    val = fn()
    with _lock:
        _cache[key] = (now, val)
    return val


def num(x, nd=4):
    """轉成可 JSON 化的 float，NaN/None 回傳 None。"""
    try:
        x = float(x)
    except (TypeError, ValueError):
        return None
    if math.isnan(x) or math.isinf(x):
        return None
    return round(x, nd)


def normalize_symbol(s):
    s = s.strip().upper()
    if re.fullmatch(r"\d{4,6}[A-Z]?", s):   # 台股只輸入代號時預設上市（含 00631L 這類 ETF）
        s += ".TW"
    elif s in ("BRKB", "BRKA"):
        s = s[:3] + "-" + s[3]
    elif "." in s and not s.endswith((".TW", ".TWO")) and len(s.rsplit(".", 1)[1]) == 1:
        s = s.replace(".", "-")   # 美股類股代號：BRK.B → Yahoo 的 BRK-B
    return s


def benchmark_for(sym):
    return "^TWII" if sym.endswith((".TW", ".TWO")) else "^GSPC"


INDEX_NAMES = {"^TWII": "台股加權指數", "^GSPC": "美股 S&P 500"}


# ---------------------------------------------------------------- 資料抓取

def yf_retry(fn, tries=4):
    """yfinance 的快取是單一 SQLite 檔，多執行緒同時寫入偶爾會「database is locked」；稍等重試即可。"""
    for i in range(tries):
        try:
            return fn()
        except Exception as e:
            if "locked" not in str(e).lower() or i == tries - 1:
                raise
            time.sleep(0.3 * (i + 1))


def repair_unadjusted(h):
    """Yahoo 有時只對一部分歷史套用股票分割（例如 0050 在 2014 年以前沒有除以 4），
    會出現一天「跌 75%」的假缺口。缺口比例剛好等於該股票做過的分割比例時，把更早的價格補上調整。"""
    if "Stock Splits" not in h:
        return h
    ratios = sorted({float(k) for k in h["Stock Splits"] if k and k > 1.5})
    step = h["Close"] / h["Close"].shift(1)
    h = h.copy()
    for t in step.index[(step < 0.6)]:
        k = next((k for k in ratios if abs(step[t] * k - 1) < 0.04), None)
        if k and not h["Stock Splits"].get(t):
            old = h.index < t
            for col in ("Open", "High", "Low", "Close"):
                h[col] = h[col].astype(float).where(~old, h[col] / k)
            h["Volume"] = h["Volume"].astype(float).where(~old, h["Volume"] * k)
    return h


def annual_dividend(div):
    """近一年配息總額。用「最近 N 次」而不是「最近 365 天」：除息日每年差幾天，照天數算會漏掉一次。"""
    paid = div[div > 0]
    if paid.empty or (div.index[-1] - paid.index[-1]).days > 400:
        return 0.0
    gap = paid.index.to_series().diff().dt.days.median()   # 兩次配息的典型間隔 → 一年幾次
    per_year = max(round(365 / gap), 1) if gap and gap == gap else 1
    return float(paid.iloc[-per_year:].sum())


def get_history(sym):
    def fetch():
        t = yf.Ticker(sym)
        h = yf_retry(lambda: t.history(period="2y", auto_adjust=True))
        if h is None or h.empty or len(h) < 30:
            raise ValueError(f"找不到 {sym} 的股價資料")
        div = h["Dividends"] if "Dividends" in h else None
        try:
            meta = t.history_metadata or {}
        except Exception:
            meta = {}
        h = h[["Open", "High", "Low", "Close", "Volume"]]
        h.index = h.index.tz_localize(None)
        h = fill_last_bar(h, meta).dropna()
        h = fill_missing_days(sym, h)
        h.attrs["meta"] = {k: meta.get(k) for k in ("longName", "shortName", "currency", "instrumentType")}
        if div is not None:
            h.attrs["meta"]["div_ttm"] = annual_dividend(div)
        return h
    return _cached(("h", sym), PRICE_TTL, fetch)


def resolve(sym):
    """回傳 (實際代號, 股價歷史)。上市 .TW 找不到時改試上櫃 .TWO。"""
    sym = normalize_symbol(sym)
    try:
        return sym, get_history(sym)
    except Exception:
        if sym.endswith(".TW"):
            alt = sym[:-3] + ".TWO"
            return alt, get_history(alt)
        raise


def _row(df, *names):
    if df is None or getattr(df, "empty", True):
        return None
    for n in names:
        if n in df.index:
            s = df.loc[n].dropna()
            return s.sort_index() if not s.empty else None   # 舊 -> 新
    return None


TWSE_RATIOS = "https://openapi.twse.com.tw/v1/exchangeReport/BWIBBU_ALL"
TPEX_RATIOS = "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_peratio_analysis"


TWSE_QUOTES = "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL"
TPEX_QUOTES = "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_quotes"
TWSE_INDEX = "https://openapi.twse.com.tw/v1/exchangeReport/FMTQIK"
_names_lock = threading.Lock()


def _official_json(url):
    # 證交所部分伺服器的憑證缺少選用欄位，Python 3.13 起的嚴格檢查會間歇性拒絕連線；
    # 只對這兩個官方網站關掉「嚴格」旗標，憑證鏈與網域名稱照常驗證
    ctx = ssl.create_default_context()
    ctx.verify_flags &= ~getattr(ssl, "VERIFY_X509_STRICT", 0)
    with urllib.request.urlopen(url, timeout=30, context=ctx) as r:
        return json.loads(r.read().decode("utf-8"))


def _roc_date(d):
    """民國日期 1151222 → 2026-12-22。"""
    d = str(d)
    return pd.Timestamp(int(d[:-4]) + 1911, int(d[-4:-2]), int(d[-2:]))


def tw_quotes():
    """台股代號 → 中文名稱與最近一個交易日的官方收盤價（含 ETF）。抓不到就回傳空的，10 分鐘後再試，不影響分析。"""
    def number(x):
        try:
            return float(str(x).replace(",", ""))
        except ValueError:
            return None

    def fetch():
        out = {}
        for url, k in ((TWSE_QUOTES, ("Code", "Name", "OpeningPrice", "HighestPrice", "LowestPrice", "ClosingPrice", "TradeVolume")),
                       (TPEX_QUOTES, ("SecuritiesCompanyCode", "CompanyName", "Open", "High", "Low", "Close", "TradingShares"))):
            try:
                for r in _official_json(url):
                    out[str(r[k[0]]).strip()] = {"name": str(r[k[1]]).strip(), "date": _roc_date(r["Date"]),
                                                 "bar": [number(r.get(f)) for f in k[2:]]}
            except Exception:
                continue
        return out
    with _names_lock:   # 避免多個執行緒同時下載同一份清單
        hit = _cache.get(("tw_quotes",))
        return _cached(("tw_quotes",), 3 * 3600 if hit and len(hit[1]) > 1800 else 600, fetch)


def tw_index_closes():
    """加權指數本月每日官方收盤。"""
    def fetch():
        try:
            return {_roc_date(r["Date"]): float(r["TAIEX"].replace(",", "")) for r in _official_json(TWSE_INDEX)}
        except Exception:
            return {}
    with _names_lock:
        hit = _cache.get(("tw_index",))
        return _cached(("tw_index",), 3 * 3600 if hit and hit[1] else 600, fetch)


def fill_last_bar(h, meta):
    """最後一個交易日的價格有時是空的，改用同一天的最新報價，避免顯示成前一天的數字。"""
    price, when = meta.get("regularMarketPrice"), meta.get("regularMarketTime")
    if price is None or when is None or not math.isnan(h["Close"].iloc[-1]):
        return h
    when = pd.Timestamp(when, unit="s", tz="UTC") if isinstance(when, (int, float)) else pd.Timestamp(when)
    if when.tzinfo:
        when = when.tz_convert(meta.get("exchangeTimezoneName") or "UTC")
    if when.date() != h.index[-1].date():
        return h
    h = h.copy()
    last = h.index[-1]
    h.loc[last, ["Open", "High", "Low", "Close"]] = h.loc[last, ["Open", "High", "Low", "Close"]].fillna(float(price))
    h.loc[last, "Volume"] = float(meta.get("regularMarketVolume") or 0) if math.isnan(h.loc[last, "Volume"]) else h.loc[last, "Volume"]
    return h


def fill_missing_days(sym, h):
    """Yahoo 偶爾漏掉某個交易日，會把兩天的漲跌算成一天；台股用官方收盤資料補上最近缺的日子。"""
    bars = {}
    if sym == "^TWII":
        bars = {d: [c, c, c, c, 0] for d, c in tw_index_closes().items()}
    elif sym.endswith((".TW", ".TWO")):
        q = tw_quotes().get(sym.split(".")[0])
        if q and None not in q["bar"]:
            bars = {q["date"]: q["bar"]}
    have = set(h.index.normalize())
    new = {d: b for d, b in bars.items() if d not in have and d > h.index[-15]}
    if not new:
        return h
    add = pd.DataFrame.from_dict(new, orient="index", columns=list(h.columns)).astype(float)
    return pd.concat([h.astype(float), add]).sort_index()


def tw_official():
    """證交所、櫃買中心每日公布的本益比與股價淨值比（官方數字，雲端主機也抓得到）。"""

    def fetch():
        out = {}
        for url, code, pe, pb in ((TWSE_RATIOS, "Code", "PEratio", "PBratio"),
                                  (TPEX_RATIOS, "SecuritiesCompanyCode", "PriceEarningRatio", "PriceBookRatio")):
            try:
                rows = _official_json(url)
            except Exception:
                continue
            for row in rows:
                def val(k):
                    try:
                        v = float(str(row.get(k, "")).replace(",", ""))
                    except ValueError:
                        return None
                    return v if v > 0 else None   # 0 或空白代表虧損或無資料
                out[str(row.get(code, "")).strip()] = {"pe": val(pe), "pb": val(pb)}
        if not out:
            raise ValueError("抓不到證交所資料")   # 不快取，下次重試
        return out
    return _cached(("tw_official",), 6 * 3600, fetch)


def statement_currency(sym):
    """財報幣別。yfinance 不提供，直接讀 Yahoo 財報時間序列裡的 currencyCode（雲端主機也抓得到）。"""
    from yfinance.data import YfData
    url = (f"https://query2.finance.yahoo.com/ws/fundamentals-timeseries/v1/finance/timeseries/{sym}"
           f"?symbol={sym}&type=annualNetIncome&period1=1500000000&period2={int(time.time())}")
    res = YfData().get_raw_json(url)["timeseries"]["result"][0]
    for v in res.get("annualNetIncome") or []:
        if v and v.get("currencyCode"):
            return v["currencyCode"]
    return None


def fx_rate(src, dst):
    """1 單位 src 等於多少 dst（例如 TWD→USD）。"""
    if src == dst:
        return 1.0
    return float(get_history(f"{src}{dst}=X")["Close"].iloc[-1])


def get_fundamentals(sym):
    def fetch():
        t = yf.Ticker(sym)
        info = {}
        try:
            info = yf_retry(lambda: t.info) or {}
        except Exception:
            pass

        def safe(attr):
            try:
                return yf_retry(lambda: getattr(t, attr))
            except Exception:
                return None

        inc, qinc, cf, bs = (safe(a) for a in ("income_stmt", "quarterly_income_stmt", "cashflow", "balance_sheet"))
        qbs = safe("quarterly_balance_sheet")
        net_income = _row(inc, "Net Income", "Net Income Common Stockholders")
        fcf = _row(cf, "Free Cash Flow")
        q_eps = _row(qinc, "Diluted EPS", "Basic EPS")
        q_rev = _row(qinc, "Total Revenue", "Operating Revenue")

        def yoy(series):
            # 最新一季 vs 去年同季；資料不足則回傳 None
            if series is None or len(series) < 5:
                return None
            prev = series.iloc[-5]
            if prev is None or prev <= 0:
                return None
            return series.iloc[-1] / prev - 1

        def last(df, *names):
            r = _row(df, *names)
            return float(r.iloc[-1]) if r is not None else None

        def ratio(a, b):
            return a / b if a is not None and b not in (None, 0) else None

        # 雲端主機常被 Yahoo 擋下公司簡介（info），這些指標改由財務報表計算
        def ttm(*names):
            # 近四季合計；季資料不足時用最近一個年度
            r = _row(qinc, *names)
            if r is not None and len(r) >= 4:
                return float(r.iloc[-4:].sum())
            return last(inc, *names)

        def latest_bs(*names):
            v = last(qbs, *names)
            return v if v is not None else last(bs, *names)

        revenue = ttm("Total Revenue", "Operating Revenue")
        gross = ttm("Gross Profit")
        ni_last = ttm("Net Income", "Net Income Common Stockholders")
        equity = latest_bs("Stockholders Equity", "Common Stock Equity")
        debt = latest_bs("Total Debt")
        shares_bs = latest_bs("Ordinary Shares Number", "Share Issued")
        eps_ttm = float(q_eps.iloc[-4:].sum()) if q_eps is not None and len(q_eps) >= 4 else last(inc, "Diluted EPS", "Basic EPS")
        # 沒有毛利、但有利息淨收入 → 銀行／保險等金融業
        looks_financial = gross is None and last(inc, "Net Interest Income", "Interest Income") is not None

        if not info and inc is None and bs is None:
            raise ValueError(f"暫時抓不到 {sym} 的財報")   # 不快取，下次重試

        # 幣別與股數：海外公司在美國掛牌（ADR，如 TSM＝5 股台積電）時，財報幣別與股價幣別不同，
        # 股數也要用「掛牌單位」計算，否則每股價值會差好幾倍
        price_ccy = info.get("currency")
        # 多類股公司（ABNB、GOOGL…）的 sharesOutstanding 只算單一類股，要取涵蓋全部類股的最大值
        share_counts = [info.get("sharesOutstanding"), info.get("impliedSharesOutstanding")]
        try:
            fi = t.fast_info
            price_ccy = price_ccy or fi.currency
            if not info.get("impliedSharesOutstanding"):
                share_counts.append(fi.shares)
        except Exception:
            pass
        listing_shares = max((x for x in share_counts if x), default=None)
        fin_ccy = info.get("financialCurrency")
        if not fin_ccy:
            try:
                fin_ccy = statement_currency(sym)
            except Exception:
                fin_ccy = None
        fx, fx_note = 1.0, None
        if fin_ccy and price_ccy and fin_ccy != price_ccy:
            try:
                fx = fx_rate(fin_ccy, price_ccy)
                fx_note = f"財報為 {fin_ccy}，已依匯率 1 {fin_ccy} = {fx:.4g} {price_ccy} 換算"
            except Exception:
                fx = None   # 換算失敗就不估值
        # 財報股數是原股，ADR 不能用；同幣別時一併比較，避免漏算類股
        same_listing = fx == 1.0 and not fx_note
        shares = max((x for x in (listing_shares, shares_bs if same_listing or not listing_shares else None) if x), default=None)

        def conv(x):
            return float(x) * fx if x is not None and fx else None

        q_eps_growth = yoy(q_eps)
        if q_eps_growth is None:
            q_eps_growth = info.get("earningsQuarterlyGrowth") or info.get("earningsGrowth")
        q_rev_growth = yoy(q_rev)
        if q_rev_growth is None:
            q_rev_growth = info.get("revenueGrowth")

        return {
            "name": info.get("longName") or info.get("shortName"),
            "sector": info.get("sector") or ("Financial Services" if looks_financial else None),
            "industry": info.get("industry"),
            "looks_financial": looks_financial,
            "has_profile": bool(info.get("sector") or info.get("returnOnEquity") is not None),
            "currency": price_ccy,
            "financial_currency": price_ccy if fx else fin_ccy,   # 已換算成股價幣別；換算失敗則保留原幣別讓估值略過
            "reported_currency": fin_ccy,
            "fx_note": fx_note,
            # 比率以財報近四季計算為主（較接近證交所公布值，且雲端抓不到公司簡介時結果一致），簡介只當備援
            "roe": ratio(ni_last, equity) if ratio(ni_last, equity) is not None else info.get("returnOnEquity"),
            "debt_to_equity": ratio(debt, equity) if ratio(debt, equity) is not None
            else (info["debtToEquity"] / 100 if info.get("debtToEquity") is not None else None),
            "gross_margin": ratio(gross, revenue) if ratio(gross, revenue) is not None else info.get("grossMargins"),
            "net_margin": ratio(ni_last, revenue) if ratio(ni_last, revenue) is not None else info.get("profitMargins"),
            "pe": None,                          # 在 analyze() 依股價計算
            "pe_info": info.get("trailingPE"),
            "forward_pe": info.get("forwardPE"),
            "pb": info.get("priceToBook"),
            "eps_ttm": eps_ttm if fx == 1.0 else None,   # 幣別不同時改用市值／淨利算本益比
            "ni_ttm": conv(ni_last),
            "dividend_yield": info.get("dividendYield"),
            "shares": shares,
            "book_per_share": ratio(conv(equity), shares),
            "fcf_latest": conv(last(cf, "Free Cash Flow") or info.get("freeCashflow")),   # 以年報自由現金流為準；簡介裡的 freeCashflow 是定義不同、波動很大的 levered FCF
            "net_income": [conv(x) for x in net_income] if net_income is not None and fx else [],
            "revenue_hist": [float(x) for x in _row(inc, "Total Revenue", "Operating Revenue")]
            if _row(inc, "Total Revenue", "Operating Revenue") is not None else [],
            "fcf": [conv(x) for x in fcf] if fcf is not None and fx else [],
            "q_eps_growth": q_eps_growth,
            "q_rev_growth": q_rev_growth,
        }
    return _cached(("f", sym), FUND_TTL, fetch)


# ---------------------------------------------------------------- Minervini

def _ret(c, n):
    if len(c) <= n:
        return c.iloc[-1] / c.iloc[0] - 1
    return c.iloc[-1] / c.iloc[-n - 1] - 1


def weighted_perf(c):
    """IBD 式相對強度：近 3 個月權重加倍。"""
    return 0.4 * _ret(c, 63) + 0.2 * _ret(c, 126) + 0.2 * _ret(c, 189) + 0.2 * _ret(c, 252)


def minervini(h, bench_close, fund):
    c, v = h["Close"], h["Volume"]
    last = c.iloc[-1]
    ma50, ma150, ma200 = (c.rolling(n).mean() for n in (50, 150, 200))
    ema10, ema21 = c.ewm(span=10, adjust=False).mean(), c.ewm(span=21, adjust=False).mean()
    yr = h.iloc[-252:]
    hi52, lo52 = yr["High"].max(), yr["Low"].min()
    m50, m150, m200 = ma50.iloc[-1], ma150.iloc[-1], ma200.iloc[-1]
    m200_1m = ma200.iloc[-22] if len(ma200.dropna()) > 22 else float("nan")

    stock_wp = weighted_perf(c)
    bench_wp = weighted_perf(bench_close) if bench_close is not None else 0.0
    rs_ratio = (1 + stock_wp) / (1 + bench_wp)

    def crit(label, ok, value=None):
        return {"label": label, "pass": None if ok is None else bool(ok), "value": value}

    have200 = not math.isnan(m200)
    criteria = [
        crit("股價 > 150日 & 200日均線", (last > m150 and last > m200) if have200 else None),
        crit("150日均線 > 200日均線", (m150 > m200) if have200 else None),
        crit("200日均線上揚至少 1 個月", (m200 > m200_1m) if not math.isnan(m200_1m) else None),
        crit("50日均線 > 150日 & 200日均線", (m50 > m150 and m50 > m200) if have200 else None),
        crit("股價 > 50日均線", last > m50),
        crit("股價高於 52 週低點 30% 以上", last >= lo52 * 1.30, f"{(last / lo52 - 1) * 100:.0f}%"),
        crit("股價距 52 週高點 25% 以內", last >= hi52 * 0.75, f"-{(1 - last / hi52) * 100:.0f}%"),
        crit("相對強度勝過大盤 (RS)", rs_ratio > 1.0, f"{rs_ratio:.2f}x"),
    ]
    tt_pass = sum(1 for x in criteria if x["pass"])

    # 波動收縮 (VCP)：三段區間振幅遞減 + 量縮
    def rng(seg):
        return (seg["High"].max() - seg["Low"].min()) / seg["High"].max()
    r1, r2, r3 = rng(h.iloc[-60:-40]), rng(h.iloc[-40:-20]), rng(h.iloc[-20:])
    avg_vol50 = v.iloc[-50:].mean()
    vol_dry = v.iloc[-10:].mean() < avg_vol50 * 0.9
    vcp = r1 > r2 > r3 and r3 < 0.12 and vol_dry

    pivot = h["High"].iloc[-21:-1].max()          # 近 4 週高點作為樞紐點
    dist_pivot = last / pivot - 1
    vol_ratio = v.iloc[-1] / avg_vol50 if avg_vol50 else None
    breakout = last > pivot and vol_ratio is not None and vol_ratio >= 1.4
    in_buy_zone = 0 <= dist_pivot <= 0.05

    # SEPA 基本面：盈餘與營收成長
    eps_g, rev_g = fund.get("q_eps_growth"), fund.get("q_rev_growth")
    sepa = [
        crit("最近一季 EPS 年增 ≥ 25%", None if eps_g is None else eps_g >= 0.25,
             None if eps_g is None else f"{eps_g * 100:.0f}%"),
        crit("最近一季營收年增 ≥ 20%", None if rev_g is None else rev_g >= 0.20,
             None if rev_g is None else f"{rev_g * 100:.0f}%"),
    ]

    if have200 and last < m200 and m200 < m200_1m:
        stage = "第四階段（下跌）"
    elif tt_pass == 8:
        stage = "第二階段（上升）"
    elif have200 and last > m200 and m200 <= m200_1m:
        stage = "第一/三階段（整理）"
    else:
        stage = "非上升趨勢"

    candidate = tt_pass == 8 and (breakout or in_buy_zone or (vcp and -0.08 <= dist_pivot <= 0))
    return {
        "criteria": criteria,
        "tt_pass": tt_pass,
        "sepa": sepa,
        "stage": stage,
        "rs_ratio": num(rs_ratio),
        "stock_perf": num(stock_wp),
        "vcp": bool(vcp),
        "contractions": [num(r1), num(r2), num(r3)],
        "vol_dry": bool(vol_dry),
        "pivot": num(pivot),
        "dist_pivot": num(dist_pivot),
        "breakout": bool(breakout),
        "in_buy_zone": bool(in_buy_zone),
        "vol_ratio": num(vol_ratio),
        "ma50": num(m50), "ma150": num(m150), "ma200": num(m200),
        "ema10": num(ema10.iloc[-1]), "ema21": num(ema21.iloc[-1]),
        "hi52": num(hi52), "lo52": num(lo52),
        "candidate": bool(candidate),
    }


# ---------------------------------------------------------------- Buffett

def _cagr(series):
    s = [x for x in series if x is not None]
    if len(s) < 2 or s[0] <= 0 or s[-1] <= 0:
        return None
    return (s[-1] / s[0]) ** (1 / (len(s) - 1)) - 1


def is_financial(fund):
    """銀行、保險、券商等以資產負債表為主的金融股（Visa、Mastercard 等支付網路除外）。"""
    if fund.get("looks_financial"):
        return True
    return fund.get("sector") == "Financial Services" and fund.get("industry") != "Credit Services"


def intrinsic_value(fund):
    """自由現金流折現 (DCF)：前 5 年用歷史獲利與營收成長率較低者（上限 20%），後 5 年減半，折現率 10%，永續成長 3%。"""
    if is_financial(fund):
        return None, None, "金融股不適用自由現金流折現"
    if fund.get("financial_currency") and fund.get("currency") and fund["financial_currency"] != fund["currency"]:
        return None, None, fund.get("fx_note") or "財報幣別與股價幣別不同，略過估值"
    shares = fund.get("shares")
    fcf = [x for x in fund.get("fcf", []) if x is not None]
    base = fund.get("fcf_latest") or (fcf[-1] if fcf else None)
    if base is None or base <= 0:
        base = sum(fcf[-3:]) / len(fcf[-3:]) if fcf else None
    if not shares or not base or base <= 0:
        return None, None, "自由現金流為負或資料不足"
    # 獲利成長率容易被某一年的一次性損益扭曲（例如基期年認列減損），長期而言獲利不可能一直跑贏營收，
    # 所以取「獲利成長率」與「營收成長率」較低者，較保守
    rates = [x for x in (_cagr(fund.get("net_income", [])), _cagr(fund.get("revenue_hist", []))) if x is not None]
    g = min(rates) if rates else _cagr(fcf)
    g = min(max(g if g is not None else 0.05, 0.0), 0.20)
    r, tg = 0.10, 0.03
    pv, cash = 0.0, base
    for year in range(1, 11):
        cash *= 1 + (g if year <= 5 else g / 2)
        pv += cash / (1 + r) ** year
    pv += cash * (1 + tg) / (r - tg) / (1 + r) ** 10
    return pv / shares, g, fund.get("fx_note")


def buffett(fund, price):
    fin = is_financial(fund)

    def crit(label, ok, value=None):
        return {"label": label, "pass": None if ok is None else bool(ok), "value": value}

    def pct(x):
        return None if x is None else f"{x * 100:.1f}%"

    roe, de, gm, nm = fund.get("roe"), fund.get("debt_to_equity"), fund.get("gross_margin"), fund.get("net_margin")
    ni, fcf = fund.get("net_income", []), fund.get("fcf", [])
    iv, g, iv_note = intrinsic_value(fund)
    mos = (iv - price) / iv if iv else None

    stable, stable_note = None, None
    if len(ni) >= 3:
        if fin:
            # 會計規定要把持股的未實現損益算進淨利（例如波克夏 2022 年帳面虧損），允許一年虧損
            profitable = sum(x > 0 for x in ni)
            stable = profitable >= len(ni) - 1 and ni[-1] > 0 and sum(ni) > 0
            stable_note = f"{len(ni)} 年中 {profitable} 年獲利（含投資帳面損益）"
        else:
            stable = all(x > 0 for x in ni) and ni[-1] > ni[0]

    criteria = [
        crit("股東權益報酬率 ROE ≥ 15%", None if roe is None else roe >= 0.15, pct(roe)),
        crit("負債 / 股東權益 < 0.5", None if (de is None or fin) else de < 0.5,
             "金融股不適用" if fin else (None if de is None else f"{de:.2f}")),
        crit("毛利率 ≥ 40%（護城河）", None if (gm is None or fin or gm == 0) else gm >= 0.40,
             "金融股不適用" if fin else pct(gm)),
        crit("淨利率 ≥ 10%", None if nm is None else nm >= 0.10, pct(nm)),
        crit("近年自由現金流皆為正", None if (not fcf or fin) else all(x > 0 for x in fcf),
             "金融股不適用" if fin else (f"{len(fcf)} 年" if fcf else None)),
        crit("獲利穩定成長（各年皆賺錢且成長）", stable,
             stable_note or (None if _cagr(ni) is None else f"年複合 {_cagr(ni) * 100:.1f}%")),
    ]
    if fin:
        pb = fund.get("pb")
        criteria.append(crit("股價淨值比 ≤ 1.5（金融股估值）", None if pb is None else pb <= 1.5,
                             None if pb is None else f"{pb:.2f}"))
    else:
        criteria.append(crit("股價低於內在價值（安全邊際 ≥ 0）", None if mos is None else mos >= 0,
                             iv_note if mos is None else (f"{mos * 100:.0f}%" if mos >= -1 else f"股價為價值的 {1 - mos:.1f} 倍")))

    quality = [x for x in criteria[:-1] if x["pass"] is not None]
    q_score = sum(x["pass"] for x in quality) / len(quality) if quality else None
    applicable = [x for x in criteria if x["pass"] is not None]
    score = sum(x["pass"] for x in applicable)
    cheap = criteria[-1]["pass"]

    if q_score is None:
        verdict = "資料不足"
    elif q_score >= 0.7 and cheap:
        verdict = "優質且價格合理"
    elif q_score >= 0.7:
        verdict = "優質但偏貴"
    elif q_score >= 0.5:
        verdict = "品質普通"
    else:
        verdict = "不符合"

    return {
        "criteria": criteria,
        "score": score,
        "max": len(applicable),
        "quality": num(q_score),
        "intrinsic_value": num(iv, 2),
        "growth_used": num(g),
        "margin_of_safety": num(mos),
        "iv_note": iv_note,
        "verdict": verdict,
        "candidate": bool(q_score is not None and q_score >= 0.7 and cheap),
    }


# ---------------------------------------------------------------- 整合

def analyze(sym):
    sym, h = resolve(sym)
    try:
        bench = get_history(benchmark_for(sym))["Close"]
        bench = bench.reindex(h.index, method="ffill")
    except Exception:
        bench = None
    try:
        fund = get_fundamentals(sym)
    except Exception:
        fund = {"net_income": [], "fcf": []}

    c = h["Close"]
    price, prev = c.iloc[-1], c.iloc[-2]
    try:
        mkt = market_status(benchmark_for(sym))
    except Exception:
        mkt = None
    meta = h.attrs.get("meta", {})
    fund = {**fund}   # 不改到快取
    official = None
    if sym.endswith((".TW", ".TWO")) and meta.get("instrumentType") not in ("ETF", "MUTUALFUND"):
        try:
            official = tw_official().get(sym.split(".")[0])
        except Exception:
            official = None
    if official:
        fund["pe"], fund["pb"] = official["pe"], official["pb"]
        if official["pe"] and official["pb"]:
            fund["roe"] = official["pb"] / official["pe"]   # ROE = 每股盈餘 / 每股淨值 = 股價淨值比 / 本益比
        fund["official"] = True
    fund["name"] = fund.get("name") or meta.get("longName") or meta.get("shortName") or sym
    fund["currency"] = fund.get("currency") or meta.get("currency")
    if official:
        pass   # 官方沒有本益比代表虧損，不用財報補算
    elif fund.get("pe") is None and (fund.get("eps_ttm") or 0) > 0:
        fund["pe"] = price / fund["eps_ttm"]
    elif fund.get("pe") is None and (fund.get("ni_ttm") or 0) > 0 and fund.get("shares"):
        fund["pe"] = price * fund["shares"] / fund["ni_ttm"]
    if fund.get("pe") is None and not official:
        fund["pe"] = fund.get("pe_info")
    if not fund.get("reported_currency") and fund.get("pe") is not None and fund["pe"] < 3:
        fund["pe"] = fund["pb"] = None
        fund["financial_currency"] = "?"   # 讓估值略過
        fund["fx_note"] = "財報幣別無法確認，略過估值"
    if fund.get("pb") is not None and fund["pb"] < 0.1:
        fund["pb"] = None   # 不合理，改用財報淨值重算
    if fund.get("pb") is None and (fund.get("book_per_share") or 0) > 0:
        fund["pb"] = price / fund["book_per_share"]
    tech = minervini(h, bench, fund)
    buff = buffett(fund, price)
    etf = meta.get("instrumentType") in ("ETF", "MUTUALFUND")
    if etf:
        buff["verdict"] = "ETF 不適用"
    name_zh = tw_quotes().get(sym.split(".")[0], {}).get("name") if sym.endswith((".TW", ".TWO")) else None
    result = {
        "symbol": sym,
        "name": name_zh or fund["name"],
        "name_en": fund["name"],
        "is_etf": etf,
        "dividend_yield": num(meta["div_ttm"] / price) if meta.get("div_ttm") is not None else None,
        "drawdown": num(max(1 - price / tech["hi52"], 0)) if tech.get("hi52") else None,
        "sector": fund.get("sector"),
        "currency": fund.get("currency"),
        "price": num(price, 2),
        "change": num(price / prev - 1),
        "date": h.index[-1].strftime("%Y-%m-%d"),
        "pe": num(fund.get("pe"), 2),
        "minervini": tech,
        "buffett": buff,
        "fx": {"reported": fund.get("reported_currency"), "note": fund.get("fx_note")},
        "market": mkt,
        "advice": buy_advice(tech, buff, mkt),
        "hold": hold_advice(h, tech, buff, mkt),
        "advice_long": buy_advice_long(price, tech, buff, mkt),
        "hold_long": hold_advice_long(h, tech, buff, mkt),
        "advice_ultra": buy_advice_ultra(price, buff),
        "hold_ultra": hold_advice_ultra(price, buff),
    }
    if etf:
        result.update(etf_advice(result, price, tech, mkt))
    return result


def chart_data(sym, days=260):
    sym, h = resolve(sym)
    c = h["Close"]
    df = pd.DataFrame({
        "close": c,
        "ma50": c.rolling(50).mean(),
        "ma150": c.rolling(150).mean(),
        "ma200": c.rolling(200).mean(),
        "volume": h["Volume"],
    }).iloc[-days:]
    return {
        "dates": [d.strftime("%Y-%m-%d") for d in df.index],
        **{k: [num(x, 2) for x in df[k]] for k in df.columns},
    }


# ---------------------------------------------------------------- 大盤方向

def market_status(index_sym):
    """大盤多空：約四分之三的個股跟著大盤走，空頭時不進場。
    多頭：指數在 50 日與 200 日線之上且 200 日線上揚；修正：仍在 200 日線上；空頭：跌破 200 日線。"""
    h = get_history(index_sym)
    c = h["Close"]
    last = c.iloc[-1]
    ma50, ma200 = c.rolling(50).mean(), c.rolling(200).mean()
    m50, m200, m200_1m = ma50.iloc[-1], ma200.iloc[-1], ma200.iloc[-22]
    if last > m200 and last > m50 and m200 > m200_1m:
        status, note = "多頭", "指數在 50 日與 200 日均線之上，適合進場"
    elif last > m200:
        status, note = "修正", "指數跌破 50 日均線或 200 日線走平，進場要更挑剔"
    else:
        status, note = "空頭", "指數跌破 200 日均線，暫停買進"
    return {
        "symbol": index_sym, "name": INDEX_NAMES.get(index_sym, index_sym),
        "status": status, "note": note,
        "price": num(last, 2), "change": num(last / c.iloc[-2] - 1),
        "ma50": num(m50, 2), "ma200": num(m200, 2),
        "date": h.index[-1].strftime("%Y-%m-%d"),
    }


# ---------------------------------------------------------------- 短線建議
# 趨勢面（Minervini）決定「時機」，基本面（Buffett）決定「值不值得」，兩者合併成單一建議。
# 回測中短線持有中位數約 3–4 週、賺錢的部位約 2 個月。

def buy_advice(t, b, mkt=None):
    """選股：強力買進 / 買進 / 觀察 / 避開。"""
    q = b["quality"] if b["quality"] is not None else 0.5
    good, cheap = q >= 0.7, b["candidate"]
    downtrend = t["stage"].startswith("第四")
    reasons = []

    if t["candidate"]:
        reasons.append("趨勢強且在買點" + ("（帶量突破）" if t["breakout"] else "（接近樞紐點）"))
    elif t["tt_pass"] == 8:
        reasons.append("上升趨勢中，等待突破買點")
    elif downtrend:
        reasons.append("股價處於下跌趨勢")
    else:
        reasons.append(f"趨勢條件 {t['tt_pass']}/8，尚未成形")

    if good and cheap:
        reasons.append("優質企業且價格低於內在價值")
    elif good:
        reasons.append("優質企業，但價格偏高")
    elif q >= 0.5:
        reasons.append("基本面普通")
    else:
        reasons.append("基本面偏弱")

    if t["candidate"] and good:
        action = "強力買進"
    elif (t["candidate"] and q >= 0.5) or (cheap and not downtrend and t["tt_pass"] >= 5):
        action = "買進"
    elif downtrend or (q < 0.5 and t["tt_pass"] < 5):
        action = "避開"
    else:
        action = "觀察"

    status = mkt["status"] if mkt else None
    if status == "空頭" and action in ("強力買進", "買進"):
        action = "觀察"
        reasons.append(f"{mkt['name']}為空頭（跌破 200 日線），暫不進場")
    elif status == "修正" and action == "強力買進":
        action = "買進"
        reasons.append(f"{mkt['name']}修正中，建議降一級")
    return {"action": action, "reasons": reasons}


def hold_advice(h, t, b, mkt=None):
    """持股：賣出 / 減碼 / 續抱 / 加碼（不需要成本或買進日期）。"""
    c, v = h["Close"], h["Volume"]
    price = c.iloc[-1]
    avg_vol50 = v.iloc[-50:].mean()
    vol_ratio = v.iloc[-1] / avg_vol50 if avg_vol50 else 1
    q = b["quality"] if b["quality"] is not None else 0.5
    good = q >= 0.7
    iv, mos = b["intrinsic_value"], b["margin_of_safety"]

    sell, trim, add = [], [], []
    # 趨勢面
    if t["ma200"] and price < t["ma200"]:
        sell.append("跌破 200 日均線，主要趨勢轉弱")
    if t["ma50"] and price < t["ma50"]:
        (sell if vol_ratio >= 1.5 else trim).append(
            f"{'帶量' if vol_ratio >= 1.5 else ''}跌破 50 日均線")
    high20 = c.iloc[-20:].max()
    if price <= high20 * 0.85:
        trim.append(f"從近一個月高點回落 {(1 - price / high20) * 100:.0f}%")
    run15 = price / c.iloc[-16] - 1 if len(c) > 16 else 0
    if run15 >= 0.25:
        trim.append(f"15 日內急漲 {run15 * 100:.0f}%，可能過熱，可分批獲利")
    if t["tt_pass"] == 8 and t["breakout"] and t["in_buy_zone"]:
        add.append(f"帶量突破樞紐點 {t['pivot']:.2f}")
    if (t["tt_pass"] >= 7 and t["ema21"] and abs(price / t["ema21"] - 1) <= 0.02
            and v.iloc[-5:].mean() < avg_vol50 and price > (t["ma50"] or 0)):
        add.append("回測 21 日均線且量縮，趨勢仍在")
    # 基本面
    if _weak_quality(b):
        sell.append(f"基本面偏弱（{_quality_text(b)}），不符合優質企業標準")
    if iv and price > iv * 2:
        trim.append(f"股價超過內在價值 {iv:.2f} 的 2 倍")
    if good and mos is not None and mos >= 0.25:
        add.append(f"優質企業且安全邊際 {mos * 100:.0f}%")

    # 合併：好公司趨勢轉壞先減碼；普通公司趨勢轉壞直接賣
    if sell and (not good or len(sell) >= 2):
        action, reasons = "賣出", sell + trim
    elif sell or trim:
        action, reasons = "減碼", sell + trim
        if good and sell:
            reasons.append("但仍是優質企業，可先減碼觀察")
    elif add and mkt and mkt["status"] == "空頭":
        action, reasons = "續抱", add + [f"但{mkt['name']}為空頭，暫不加碼"]
    elif add:
        action, reasons = "加碼", add
    else:
        action = "續抱"
        reasons = ["趨勢與基本面都沒有轉壞" if good else "趨勢未轉壞，持續觀察"]
    return {"action": action, "reasons": reasons}


# ---------------------------------------------------------------- 長線建議
# 回測顯示長線持有（只在跌破 200 日線時出場）中位數約 6 個月、賺錢的部位約 11 個月，
# 每筆期望值遠高於短線規則。長線以 Buffett 的公司品質為主，趨勢只用 200 日線把關。

def buy_advice_long(price, t, b, mkt=None):
    """長線選股：好公司、價格不離譜、主要趨勢（200 日線）向上，回檔到 50 日線附近是好買點。"""
    q = b["quality"] if b["quality"] is not None else 0.5
    good, cheap = q >= 0.7, b["candidate"]
    iv = b["intrinsic_value"]
    above200 = bool(t["ma200"]) and price > t["ma200"]
    near50 = bool(t["ma50"]) and abs(price / t["ma50"] - 1) <= 0.05
    pricey = bool(iv) and price > iv * 2
    reasons = []

    if q < 0.5:
        action = "避開"
        reasons.append("公司體質不符合長期持有標準")
    elif not above200:
        action = "觀察" if good else "避開"
        reasons.append("股價在 200 日線之下，主要趨勢未轉強" + ("，好公司可等站回再買" if good else ""))
    elif good and cheap:
        action = "強力買進"
        reasons.append("優質企業、價格低於內在價值，且主要趨勢向上")
    elif good and near50 and not pricey:
        action = "買進"
        reasons.append("優質企業回檔到 50 日線附近，長線好買點")
    elif good:
        action = "觀察"
        reasons.append("優質企業，但" + ("股價遠高於內在價值" if pricey else "離 50 日線較遠，可等回檔"))
    else:
        action = "觀察"
        reasons.append("基本面普通，長線吸引力有限")

    if mkt and mkt["status"] == "空頭" and action == "強力買進":
        action = "買進"
        reasons.append(f"{mkt['name']}為空頭，可分批慢慢買")
    return {"action": action, "reasons": reasons}


def hold_advice_long(h, t, b, mkt=None):
    """長線持股：一般回檔都續抱，只有跌破 200 日線或基本面不符合標準時才動作。"""
    c, v = h["Close"], h["Volume"]
    price = c.iloc[-1]
    q = b["quality"] if b["quality"] is not None else 0.5
    good = q >= 0.7
    iv, mos = b["intrinsic_value"], b["margin_of_safety"]
    reasons, action = [], "續抱"

    if _weak_quality(b):
        action = "賣出"
        reasons.append(f"基本面偏弱（{_quality_text(b)}），不符合長期持有標準")
    if t["ma200"] and price < t["ma200"]:
        if good and action != "賣出":
            action = "減碼"
            reasons += ["跌破 200 日均線，主要趨勢轉弱", "仍是優質企業，可先減碼，站回 200 日線再補"]
        else:
            action = "賣出"
            reasons.append("跌破 200 日均線，主要趨勢轉弱")
    pricey = bool(iv) and price > iv * 2   # 長線不因貴就賣（Buffett 長抱可口可樂、蘋果），只是不加碼

    if action == "續抱":
        add = []
        if good and mos is not None and mos >= 0.25:
            add.append(f"優質企業且安全邊際 {mos * 100:.0f}%")
        if (good and t["tt_pass"] >= 6 and t["ma50"] and abs(price / t["ma50"] - 1) <= 0.03
                and v.iloc[-5:].mean() < v.iloc[-50:].mean()):
            add.append("回測 50 日線且量縮，主要趨勢仍向上")
        if add and pricey and not (mos is not None and mos >= 0.25):
            reasons = add + ["但股價超過內在價值 2 倍，不宜加碼"]
        elif add and mkt and mkt["status"] == "空頭":
            reasons = add + [f"但{mkt['name']}為空頭，暫不加碼"]
        elif add:
            action, reasons = "加碼", add
        else:
            reasons = ["站穩 200 日線，回檔屬正常波動" + ("，好公司長期持有" if good else "")]
            if pricey:
                reasons.append("估值偏高（超過內在價值 2 倍），續抱但不加碼")
    return {"action": action, "reasons": reasons}


# ---------------------------------------------------------------- 超長線建議（5 年以上）
# 持有期長到足以跨越多次大跌，所以不看均線與大盤，只問兩件事：公司能不能撐過 5 年以上、買價合不合理。

def _weak_quality(b):
    """品質 < 50 分且至少有 3 項品質條件可判斷，才當成基本面賣出理由（資料太少不據以賣出）。"""
    known = [c for c in b["criteria"][:-1] if c["pass"] is not None]
    return b["quality"] is not None and b["quality"] < 0.5 and len(known) >= 3


def _quality_text(b):
    return f"品質 {round((b['quality'] or 0) * 100)} 分"


def _lasting(b):
    """公司體質：獲利穩定成長且品質 ≥ 70%。回傳 (品質, 是否合格, 獲利是否穩定)。"""
    q = b["quality"] if b["quality"] is not None else 0
    stable = next((c["pass"] for c in b["criteria"] if c["label"].startswith("獲利穩定成長")), None)
    return q, q >= 0.7 and stable is True, stable


def buy_advice_ultra(price, b):
    """超長線選股：體質決定能不能買，價格決定現在買不買，與短期走勢無關。"""
    q, lasting, stable = _lasting(b)
    iv, mos = b["intrinsic_value"], b["margin_of_safety"]
    cheap = b["criteria"][-1]["pass"]      # 內在價值或金融股的股價淨值比
    if q < 0.5:
        return {"action": "避開", "reasons": ["公司體質不足以放 5 年以上"]}
    if not lasting:
        why = "獲利不夠穩定" if stable is False else "公司品質未達長期持有標準"
        return {"action": "觀察", "reasons": [why + "，先不列入超長線"]}
    if mos is not None and mos >= 0.25:
        return {"action": "強力買進", "reasons": [f"長期體質佳，安全邊際 {mos * 100:.0f}%"]}
    if cheap:
        return {"action": "買進", "reasons": ["長期體質佳，價格合理"]}
    if iv and price <= iv * 1.5:
        return {"action": "買進", "reasons": ["長期體質佳，價格略高於內在價值，可分批慢慢買"]}
    return {"action": "觀察", "reasons": ["長期體質佳，但目前太貴，等回檔或獲利成長追上股價"]}


def hold_advice_ultra(price, b):
    """超長線持股：股價下跌不是賣出理由，只有公司本身變差才動作。"""
    q, lasting, stable = _lasting(b)
    mos = b["margin_of_safety"]
    if _weak_quality(b):
        return {"action": "賣出", "reasons": [f"公司體質不符合長期持有標準（{_quality_text(b)}），重新檢視持有理由"]}
    if stable is False and q < 0.7:
        return {"action": "減碼", "reasons": [f"獲利不穩且{_quality_text(b)}，重新檢視是否值得長抱"]}
    if lasting and mos is not None and mos >= 0.25:
        return {"action": "加碼", "reasons": [f"長期體質佳且安全邊際 {mos * 100:.0f}%"]}
    return {"action": "續抱", "reasons": ["公司體質未變差，短期漲跌不影響超長線判斷" if lasting
                                       else "體質普通，持續追蹤財報"]}


# ---------------------------------------------------------------- ETF
# ETF 沒有公司財報，不能用基本面判斷；沒資料不等於體質差。只依趨勢與持有期間給建議。

LEVERAGED = re.compile(r"正\s*2|反\s*1|2X|3X|LEVERAGED|INVERSE|ULTRA|BEAR|DAILY", re.I)


def etf_advice(a, price, t, mkt):
    name = f"{a['name'] or ''} {a.get('name_en') or ''}"
    above200 = bool(t["ma200"]) and price > t["ma200"]
    near50 = bool(t["ma50"]) and abs(price / t["ma50"] - 1) <= 0.05
    bear = bool(mkt) and mkt["status"] == "空頭"
    strip = lambda x: {**x, "reasons": [r for r in x["reasons"] if "基本面" not in r] or ["ETF 依趨勢判斷"]}
    out = {"advice": strip(a["advice"]), "hold": strip(a["hold"])}

    if LEVERAGED.search(name) or a["symbol"].split(".")[0].endswith(("L", "R")):
        why = "槓桿／反向 ETF 每日重設，長期持有會有耗損，不適合長抱"
        out["advice_long"] = out["advice_ultra"] = {"action": "避開", "reasons": [why]}
        out["hold_long"] = out["hold_ultra"] = {"action": "賣出", "reasons": [why]}
        return out

    if not above200:
        out["advice_long"] = {"action": "觀察", "reasons": ["跌破 200 日線，等趨勢轉強再買"]}
        out["hold_long"] = {"action": "減碼", "reasons": ["跌破 200 日線，依長線規則可先減碼；打算長抱者不必理會"]}
    elif near50:
        out["advice_long"] = {"action": "買進", "reasons": ["站上 200 日線且回檔到 50 日線附近"]}
        out["hold_long"] = {"action": "續抱", "reasons": ["站穩 200 日線，回檔屬正常波動"]}
    else:
        out["advice_long"] = {"action": "觀察", "reasons": ["趨勢向上，但離 50 日線較遠，可等回檔"]}
        out["hold_long"] = {"action": "續抱", "reasons": ["站穩 200 日線，回檔屬正常波動"]}

    out["advice_ultra"] = {"action": "買進", "reasons": [
        ("大盤空頭時價格較低，" if bear else "") + "若追蹤大盤，分散且不需選股，適合分批定期買；產業型 ETF 風險較集中"]}
    out["hold_ultra"] = {"action": "續抱", "reasons": ["ETF 沒有單一公司風險，短期下跌不是賣出理由；需要用錢或產業型 ETF 前景改變時再檢視"]}
    return out


# ---------------------------------------------------------------- AI 族群警示
# 沒有人能預測泡沫何時破，這裡只追蹤「泡沫破裂時通常會先出現」的訊號：
# 費城半導體指數與 AI 龍頭股跌破長期均線、從高點大幅回落。

AI_INDEX = "^SOX"
AI_BASKET = ["NVDA", "AVGO", "AMD", "TSM", "MU", "2330.TW"]
AI_LEVELS = ["正常", "注意", "警戒", "危險"]


def ai_watch():
    h = get_history(AI_INDEX)
    c = h["Close"]
    last = c.iloc[-1]
    ma50, ma200 = c.rolling(50).mean(), c.rolling(200).mean()
    m50, m200, m200_1m = ma50.iloc[-1], ma200.iloc[-1], ma200.iloc[-22]
    drawdown = 1 - last / h["High"].iloc[-252:].max()

    below50 = below200 = 0
    members = []
    for sym in AI_BASKET:
        try:
            s = get_history(sym)["Close"]
        except Exception:
            continue
        p, s50, s200 = s.iloc[-1], s.rolling(50).mean().iloc[-1], s.rolling(200).mean().iloc[-1]
        below50 += p < s50
        below200 += p < s200
        members.append({"symbol": sym, "below50": bool(p < s50), "below200": bool(p < s200),
                        "drawdown": num(1 - p / s.iloc[-252:].max())})
    n = max(len(members), 1)

    if last < m200 and m200 < m200_1m and drawdown >= 0.25:
        level, note = "危險", "費半跌破 200 日線且均線下彎、離高點跌超過 25%，過去泡沫破裂時多是這種走勢"
    elif last < m200 or below200 / n >= 0.5:
        level, note = "警戒", "費半或過半 AI 龍頭跌破 200 日線，長期趨勢可能轉弱"
    elif last < m50 or below50 / n >= 0.5:
        level, note = "注意", "費半或過半 AI 龍頭跌破 50 日線，短期轉弱，留意是否續跌"
    else:
        level, note = "正常", "費半與 AI 龍頭股都在均線之上，趨勢仍向上"
    return {
        "name": "AI 族群（費城半導體）", "symbol": AI_INDEX, "level": level, "note": note,
        "price": num(last, 2), "change": num(last / c.iloc[-2] - 1),
        "drawdown": num(drawdown), "ma50": num(m50, 2), "ma200": num(m200, 2),
        "below50": int(below50), "below200": int(below200), "count": len(members), "members": members,
        "date": h.index[-1].strftime("%Y-%m-%d"),
    }
