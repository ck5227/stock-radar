"""歷史回測：把網站的趨勢買賣規則套用到過去的股價，看實際表現。

只能回測「趨勢面 + 大盤方向」：免費資料只有最近幾年的財報，用今天的財報去判斷
過去的買點會偷看未來，所以 Buffett 基本面不納入回測。

規則（每天收盤後判斷，隔天開盤價成交）：
  進場：趨勢樣板 8/8，且股價在樞紐點（近 4 週高點）之上 5% 以內，且大盤未跌破 200 日線
  出場（三種風格可比較）：
    短線 short：網站持股建議的「減碼／賣出」規則——跌破 50 日線、從近 20 日高點回落 15%、
               15 日內急漲 25%（獲利了結）、跌破 200 日線
    中線 mid  ：帶量（1.5 倍均量）跌破 50 日線，或跌破 200 日線
    長線 long ：只在跌破 200 日線時出場
"""
import math

import pandas as pd
import yfinance as yf

import analysis

MODES = {"short": "短線", "mid": "中線", "long": "長線"}
COST = {"tw": 0.00585, "us": 0.001}   # 來回交易成本：台股手續費 0.1425%×2 + 證交稅 0.3%；美股約 0.1%


def long_history(sym):
    def fetch():
        h = analysis.yf_retry(lambda: yf.Ticker(sym).history(period="15y", auto_adjust=True))
        if h is None or h.empty or len(h) < 300:
            raise ValueError(f"{sym} 歷史資料不足")
        h = analysis.repair_unadjusted(h)
        h = h[["Open", "High", "Low", "Close", "Volume"]].dropna()
        h.index = h.index.tz_localize(None)
        return h
    return analysis._cached(("long", sym), 12 * 3600, fetch)


def _weighted(c):
    r = lambda n: c / c.shift(n) - 1
    return 0.4 * r(63) + 0.2 * r(126) + 0.2 * r(189) + 0.2 * r(252)


def signals(h, bench, mode="short"):
    """逐日計算進出場訊號（與 analysis.minervini / hold_advice 相同邏輯的向量化版本）。"""
    c, v = h["Close"], h["Volume"]
    ma50, ma150, ma200 = (c.rolling(n).mean() for n in (50, 150, 200))
    hi52, lo52 = h["High"].rolling(252).max(), h["Low"].rolling(252).min()
    b = bench.reindex(h.index, method="ffill")
    rs = (1 + _weighted(c)) / (1 + _weighted(b))
    tt = ((c > ma150) & (c > ma200)).astype(int) + (ma150 > ma200) + (ma200 > ma200.shift(21)) \
        + ((ma50 > ma150) & (ma50 > ma200)) + (c > ma50) + (c >= lo52 * 1.3) + (c >= hi52 * 0.75) + (rs > 1)
    pivot = h["High"].shift(1).rolling(20).max()
    market_ok = b > b.rolling(200).mean()
    entry = (tt == 8) & (c > pivot) & (c <= pivot * 1.05) & market_ok

    high20 = c.rolling(20).max()
    run15 = c / c.shift(15) - 1
    heavy = v > 1.5 * v.rolling(50).mean()
    rules = {
        "short": ((run15 >= 0.25, "急漲獲利了結"), (c <= high20 * 0.85, "從高點回落 15%"), (c < ma50, "跌破 50 日線")),
        "mid": (((c < ma50) & heavy, "帶量跌破 50 日線"),),
        "long": (),
    }[mode] + ((c < ma200, "跌破 200 日線"),)
    exit_reason = pd.Series("", index=h.index)
    for cond, why in rules:   # 後面的條件優先顯示
        exit_reason = exit_reason.where(~cond.fillna(False), why)
    return entry.fillna(False), exit_reason


def run_symbol(sym, years, mode="short"):
    sym, _ = analysis.resolve(sym)
    h = long_history(sym)
    bench = long_history(analysis.benchmark_for(sym))["Close"]
    entry, exit_reason = signals(h, bench, mode)
    start = h.index[-1] - pd.DateOffset(years=years)
    idx = h.index
    first = idx.searchsorted(start)
    if first < 260:
        first = 260          # 至少留一年暖機，均線與 52 週高低點才算得出來
    cost = COST["tw" if sym.endswith((".TW", ".TWO")) else "us"]

    trades, pos = [], None
    for i in range(first, len(idx) - 1):
        if pos is None and entry.iloc[i]:
            pos = {"i": i + 1, "price": float(h["Open"].iloc[i + 1])}
        elif pos is not None and i >= pos["i"] and exit_reason.iloc[i]:
            px = float(h["Open"].iloc[i + 1])
            trades.append(_trade(idx, pos, i + 1, px, exit_reason.iloc[i], cost))
            pos = None
    if pos is not None:   # 尚未出場：以最後收盤價計算
        trades.append(_trade(idx, pos, len(idx) - 1, float(h["Close"].iloc[-1]), "持有中", cost))

    period = h["Close"].iloc[first:]
    strat = math.prod(1 + t["ret"] for t in trades) - 1
    held_days = sum(t["days"] for t in trades)
    b = bench.reindex(period.index, method="ffill")
    return {
        "symbol": sym,
        "start": period.index[0].strftime("%Y-%m-%d"),
        "end": period.index[-1].strftime("%Y-%m-%d"),
        "trades": trades,
        **stats(trades),
        "strategy_return": analysis.num(strat),
        "buy_hold_return": analysis.num(period.iloc[-1] / period.iloc[0] - 1),
        "index_return": analysis.num(b.iloc[-1] / b.iloc[0] - 1),
        "exposure": analysis.num(held_days / max(len(period), 1)),
    }


def _trade(idx, pos, j, px, why, cost):
    ret = px / pos["price"] * (1 - cost) - 1
    return {
        "entry_date": idx[pos["i"]].strftime("%Y-%m-%d"), "entry": round(pos["price"], 2),
        "exit_date": idx[j].strftime("%Y-%m-%d"), "exit": round(px, 2),
        "ret": round(ret, 4), "days": int(j - pos["i"]), "reason": why,
    }


def stats(trades):
    rets = [t["ret"] for t in trades]
    wins, losses = [r for r in rets if r > 0], [r for r in rets if r <= 0]
    avg = lambda xs: sum(xs) / len(xs) if xs else None
    return {
        "n": len(rets),
        "win_rate": analysis.num(len(wins) / len(rets)) if rets else None,
        "avg_win": analysis.num(avg(wins)),
        "avg_loss": analysis.num(avg(losses)),
        "expectancy": analysis.num(avg(rets)),
        "best": analysis.num(max(rets)) if rets else None,
        "worst": analysis.num(min(rets)) if rets else None,
        "profit_factor": analysis.num(sum(wins) / -sum(losses)) if losses and sum(losses) < 0 else None,
    }


def run(symbols, years, pool, mode="short"):
    def one(s):
        try:
            return run_symbol(s, years, mode)
        except Exception as e:
            return {"symbol": s, "error": str(e)}
    results = list(pool.map(one, symbols))
    ok = [r for r in results if "error" not in r]
    all_trades = [t for r in ok for t in r["trades"]]
    avg = lambda k: analysis.num(sum(r[k] for r in ok) / len(ok)) if ok else None
    return {
        "years": years,
        "mode": mode,
        "summary": {
            **stats(all_trades),
            "stocks": len(ok),
            "avg_strategy_return": avg("strategy_return"),
            "avg_buy_hold_return": avg("buy_hold_return"),
            "avg_index_return": avg("index_return"),
            "beat_buy_hold": sum(r["strategy_return"] > r["buy_hold_return"] for r in ok),
            "avg_exposure": avg("exposure"),
        },
        "results": results,
    }


def rolling_hold(symbols, years, pool):
    """超長線驗證：歷史上任何一天買進、抱滿 years 年，結果如何（已還原股息與分割）。"""
    days = years * 252

    def one(sym):
        try:
            sym, _ = analysis.resolve(sym)
            c = long_history(sym)["Close"]
            bench = long_history(analysis.benchmark_for(sym))["Close"].reindex(c.index, method="ffill")
        except Exception as e:
            return {"symbol": sym, "error": str(e)}
        r = (c / c.shift(days) - 1).dropna()
        if len(r) < 252:
            return {"symbol": sym, "error": f"上市不足 {years + 1} 年，資料不夠"}
        rb = (bench / bench.shift(days) - 1).reindex(r.index)
        cagr = (1 + r) ** (1 / years) - 1
        return {
            "symbol": sym, "samples": len(r), "start": c.index[0].strftime("%Y-%m-%d"),
            "win_rate": analysis.num((r > 0).mean()),
            "beat_index": analysis.num((r > rb).mean()),
            "median_cagr": analysis.num(cagr.median()),
            "worst": analysis.num(r.min()), "best": analysis.num(r.max()),
            "max_drawdown": analysis.num((c / c.cummax() - 1).min()),
        }
    results = list(pool.map(one, symbols))
    ok = [r for r in results if "error" not in r]

    def index_row(idx):
        c = long_history(idx)["Close"]
        r = (c / c.shift(days) - 1).dropna()
        return {"symbol": idx, "name": analysis.INDEX_NAMES[idx], "win_rate": analysis.num((r > 0).mean()),
                "median_cagr": analysis.num(((1 + r) ** (1 / years) - 1).median()), "worst": analysis.num(r.min()),
                "max_drawdown": analysis.num((c / c.cummax() - 1).min())}
    avg = lambda k: analysis.num(sum(r[k] for r in ok) / len(ok)) if ok else None
    return {
        "years": years, "results": results, "indexes": [index_row(i) for i in ("^TWII", "^GSPC")],
        "summary": {"stocks": len(ok), "win_rate": avg("win_rate"), "beat_index": avg("beat_index"),
                    "median_cagr": avg("median_cagr"), "avg_worst": avg("worst"), "avg_max_drawdown": avg("max_drawdown")},
    }


# ---------------------------------------------------------------- 跌到這裡買，歷史上結果如何

def dip_table(c, horizons=(1, 3, 5), band=0.05):
    """c：還原股息後的收盤價。找出歷史上「距一年高點的跌幅」和現在差不多（±5 個百分點）的日子，
    統計那時買進、持有 1／3／5 年的結果，並和「任何一天買進」比較。這是歷史統計，不是預測。"""
    c = c.dropna()
    if len(c) < 252 * 3:
        return None
    dd = 1 - c / c.rolling(252, min_periods=120).max()
    now = float(dd.iloc[-1])
    low, high = (0.0, band) if now < band else (now - band, now + band)
    zone = (dd >= low) & (dd <= high)
    rows = []
    for y in horizons:
        f = c.shift(-y * 252) / c - 1
        base, sel = f.dropna(), f[zone].dropna()
        if len(base) < 252:
            continue        # 上市時間不夠長，沒有這個期間的資料
        pos = [c.index.get_loc(i) for i in sel.index]
        row = {"years": y, "days": len(sel),
               "episodes": (1 + sum(b - a > 63 for a, b in zip(pos, pos[1:]))) if pos else 0,   # 相隔 3 個月以上算不同次
               "base_up": analysis.num((base > 0).mean()),
               "base_cagr": analysis.num((1 + base.median()) ** (1 / y) - 1)}
        if len(sel):
            row.update(up=analysis.num((sel > 0).mean()), cagr=analysis.num((1 + sel.median()) ** (1 / y) - 1),
                       worst=analysis.num(sel.min()), best=analysis.num(sel.max()))
        rows.append(row)
    return {"drawdown": analysis.num(now), "low": analysis.num(low), "high": analysis.num(high),
            "since": c.index[0].strftime("%Y-%m"), "years": round(len(c) / 252, 1), "rows": rows} if rows else None


def full_history(sym):
    """上市以來的收盤價（個股與 ETF 已還原股息與分割）。"""
    def fetch():
        h = analysis.yf_retry(lambda: yf.Ticker(sym).history(period="max", auto_adjust=True))
        c = (h if sym.startswith("^") else analysis.repair_unadjusted(h))["Close"].dropna()
        c.index = c.index.tz_localize(None)
        return c
    return analysis._cached(("full", sym), 12 * 3600, fetch)


def dip_stats(sym):
    try:
        return dip_table(full_history(analysis.resolve(sym)[0]))
    except Exception:
        return None


# ---------------------------------------------------------------- 鑑往知來：持有 N 年的歷史範圍

def crashes(c, threshold=0.20):
    """從歷史高點跌超過 20% 的每一次：何時開始、跌多深、多久才回到原來的高點。"""
    out, peak, peak_day, low, low_day = [], c.iloc[0], c.index[0], None, None
    def close(end):
        if low is not None and 1 - low / peak >= threshold:
            out.append({"peak": peak_day.strftime("%Y-%m"), "trough": low_day.strftime("%Y-%m"),
                        "depth": analysis.num(1 - low / peak), "recovered": end.strftime("%Y-%m") if end is not None else None,
                        "years": round(((end if end is not None else c.index[-1]) - peak_day).days / 365.25, 1)})
    for day, x in c.items():
        if x >= peak:
            close(day)
            peak, peak_day, low, low_day = x, day, None, None
        elif low is None or x < low:
            low, low_day = x, day
    close(None)
    return out


def calibration(c, years=5, warmup=10):
    """歷史範圍本身可不可信的檢驗。

    只用「當時已經知道」的資料畫出 10%～90% 的歷史範圍，看之後真正的結果落在哪裡。
    範圍可信的話，應有約 80% 落在裡面。每月檢查一次。"""
    n, v = years * 252, c.values
    done = v[n:] / v[:-n] - 1 if len(v) > n else []      # done[i]：第 i 天買進、第 i+n 天的結果
    inside = below = above = 0
    for t in range(warmup * 252 + n, len(v) - n, 21):
        known = pd.Series(done[:t - n + 1])              # 第 t 天收盤時已經滿期的紀錄
        lo, hi = known.quantile(0.1), known.quantile(0.9)
        r = done[t]
        inside, below, above = inside + (lo <= r <= hi), below + (r < lo), above + (r > hi)
    total = inside + below + above
    return {"years": years, "checks": int(total), "inside": analysis.num(inside / total),
            "below": analysis.num(below / total), "above": analysis.num(above / total)} if total >= 60 else None


def monthly_plan(c, years):
    """同一筆總額改成每月（21 個交易日）投入一份，連續 N 年，期滿時相對總投入金額的報酬分布。"""
    n, v = years * 252, c.values
    shares = sum(1 / v[21 * k:len(v) - n + 21 * k] for k in range(12 * years)) / (12 * years)
    r = pd.Series(v[n:] * shares - 1, index=c.index[:-n])
    return {"loss": analysis.num((r < 0).mean()), "worst": analysis.num(r.min()), "worst_from": r.idxmin().strftime("%Y-%m"),
            **{f"p{q}": analysis.num(r.quantile(q / 100)) for q in (10, 50, 90)}}


def month_returns(sym, months=60):
    """最近 60 個完整月份的月報酬，網頁用來計算持股之間的重疊程度。"""
    try:
        c = full_history(analysis.resolve(sym)[0])
        m = c.groupby(c.index.strftime("%Y-%m")).last()
        r = m.pct_change().iloc[1:-1].tail(months)      # 最後一個月還沒結束，不列入
        return {k: round(float(x), 4) for k, x in r.items()}
    except Exception:
        return None


def outlook(c, horizons=(1, 3, 5, 10, 15, 20)):
    """歷史上任何一天買進、持有 N 年的總報酬分布。至少要有兩段不重疊的期間才列出。"""
    c = c.dropna()
    span = len(c) / 252
    rows = []
    for y in horizons:
        if span < 2 * y:
            continue
        r = (c.shift(-y * 252) / c - 1).dropna()
        rows.append({"years": y, "loss": analysis.num((r < 0).mean()), "worst": analysis.num(r.min()),
                     "worst_from": r.idxmin().strftime("%Y-%m"), "best": analysis.num(r.max()),
                     **{f"p{q}": analysis.num(r.quantile(q / 100)) for q in (10, 25, 50, 75, 90)},
                     "independent": int(span // y), "monthly": monthly_plan(c, y)})
    if not rows:
        return None
    return {"since": c.index[0].strftime("%Y-%m"), "span": round(span, 1), "rows": rows,
            "crashes": crashes(c), "calibration": calibration(c)}


# 長期指數：給晚成立的 ETF 當對照，補上它們沒經歷過的大跌（皆不含股息）
LONG_INDEXES = {"^GSPC": "美股 S&P 500", "^NDX": "Nasdaq-100", "^TWII": "台股加權指數", "^N225": "日股日經 225"}


def index_outlooks():
    out = {}
    for sym, name in LONG_INDEXES.items():
        try:
            o = outlook(full_history(sym))
        except Exception:
            continue
        if o:
            out[sym] = {"name": name, **o}
    return out


def outlook_stats(sym):
    try:
        return outlook(full_history(analysis.resolve(sym)[0]))
    except Exception:
        return None
