"""手機推播：檢查持股與觀察清單，建議改變時透過 ntfy 推播到手機。

由 GitHub Actions 定時執行（.github/workflows/alerts.yml），也可在本機執行：
    NTFY_TOPIC=你的主題 HOLDINGS="2330,NVDA" WATCHLIST="2454,AAPL" python alerts.py

通知時機：
  持股：建議變成「賣出／減碼／加碼」
  觀察清單：建議變成「強力買進／買進」
短線、長線、超長線分開追蹤；STYLE=short、long 或 ultra 可只收其中一種（預設 both 全部都收）。
同一檔股票的同一個建議，一天最多通知一次（盤中訊號可能來回變動）。
另外追蹤「AI 泡沫警示」等級（正常／注意／警戒／危險），等級改變就通知。
每週六（或之後第一次執行）推播一次摘要，讓人知道系統還在運作；
資料抓不到或每日掃描太久沒更新時也會通知，一天最多一次。
自訂跌幅提醒：DIP_ALERTS="0050:30,VOO:15,*:25" 代表 0050 從一年高點跌 30%、VOO 跌 15%、
其他持股跌 25% 時各通知一次；回升到門檻以上 3 個百分點後重置，下次再跌到才會再通知。
夜間（台北 23:00–08:00）的通知改為靜音送達，不響鈴、不震動；每週摘要等到白天才發。
"""
import datetime as dt
import json
import os
import urllib.request

import analysis
import backtest

STATE_FILE = "alert_state.json"
SCAN_URL = os.environ.get("SCAN_URL", "https://raw.githubusercontent.com/ck5227/stock-radar/scan-data/result.json")
TAIPEI = dt.timezone(dt.timedelta(hours=8))
HOLD_ALERT = {"賣出": ("rotating_light", 5), "減碼": ("warning", 4), "加碼": ("chart_with_upwards_trend", 4)}
BUY_ALERT = {"強力買進": ("star", 4), "買進": ("moneybag", 3)}
AI_TAGS = {"正常": ("green_circle", 3), "注意": ("yellow_circle", 3), "警戒": ("orange_circle", 4), "危險": ("red_circle", 5)}
VIEWS = {"short": ("短線", "hold", "advice"), "long": ("長線", "hold_long", "advice_long"),
         "ultra": ("超長線", "hold_ultra", "advice_ultra")}


def symbols(env):
    return [analysis.normalize_symbol(s) for s in os.environ.get(env, "").replace("，", ",").replace(" ", ",").split(",") if s.strip()]


def show(a):
    code = a["symbol"].split(".")[0] if a["symbol"].endswith((".TW", ".TWO")) else a["symbol"]
    return f"{code} {a['name']}" if code != a["symbol"] and a["name"] else code


def is_quiet(hour):
    """台北時間 23:00–08:00 不打擾：GitHub 的排程時間不固定，美股盤中又剛好是台灣的半夜。"""
    return hour >= 23 or hour < 8


def push(topic, title, message, tag, priority, url):
    if is_quiet(dt.datetime.now(TAIPEI).hour):
        priority = min(priority, 2)      # ntfy 的 1–2 級不響鈴、不震動，早上打開手機才會看到
    body = {"topic": topic, "title": title, "message": message, "tags": [tag], "priority": priority}
    if url:
        body["click"] = url
    req = urllib.request.Request("https://ntfy.sh", json.dumps(body).encode(), {"Content-Type": "application/json"})
    urllib.request.urlopen(req, timeout=20).read()


def parse_dip_rules(text):
    """'0050:30, VOO:15, *:25' → [('0050.TW', 0.30), ('VOO', 0.15), ('*', 0.25)]；格式不對的略過。"""
    rules = []
    for part in text.replace("，", ",").replace("：", ":").replace(" ", ",").split(","):
        sym, sep, pct = part.rpartition(":")
        try:
            level = float(pct.strip().rstrip("%")) / 100
        except ValueError:
            continue
        if sep and sym.strip() and 0.01 <= level <= 0.9:
            rules.append(("*" if sym.strip() == "*" else analysis.normalize_symbol(sym), level))
    return rules


def dip_due(drawdown, level, active):
    """回傳（要不要通知, 新狀態）。跌到門檻時通知一次；回升到門檻以上 3 個百分點才重置，避免在門檻附近反覆通知。"""
    if drawdown >= level:
        return not active, True
    return False, active and drawdown >= level - 0.03


def last_saturday(day):
    """day 當天或之前最近的星期六：摘要以週六為一期，週六沒跑到就由下一次執行補發。"""
    return day - dt.timedelta(days=(day.weekday() - 5) % 7)


def scan_age_days(now):
    with urllib.request.urlopen(SCAN_URL, timeout=20) as r:
        made = dt.datetime.fromisoformat(json.loads(r.read().decode("utf-8"))["generated_at"])
    return (now - made).total_seconds() / 86400


def main():
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if not topic:
        print("未設定 NTFY_TOPIC，略過通知")
        return
    url = os.environ.get("SITE_URL", "")
    now = dt.datetime.now(TAIPEI)
    today = now.date().isoformat()
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            state = json.load(f)
    except (OSError, ValueError):
        state = {}
    first_run = not state.get("actions")
    actions, notified = state.get("actions", {}), state.get("notified", {})
    alerts, summary = [], []
    style = os.environ.get("STYLE", "both").strip().lower()
    views = [v for v in VIEWS if style in ("both", v)] or list(VIEWS)

    names = {}   # 代號 → 通知上顯示的名稱
    held, failed, problems = [], [], []

    def check(kind, sym, action, reasons, table, label):
        key = f"{kind}:{sym}:{label}"
        changed = actions.get(key) != action
        actions[key] = action
        if action in table and changed and notified.get(key) != f"{action}@{today}":
            notified[key] = f"{action}@{today}"
            alerts.append((sym, label, action, reasons, *table[action]))

    for sym in symbols("HOLDINGS"):
        try:
            a = analysis.analyze(sym)
        except Exception as e:
            print(sym, "失敗：", e)
            failed.append(sym)
            continue
        names[a["symbol"]] = show(a)
        held.append(a)
        parts = []
        for v in views:
            label, hold_key, _ = VIEWS[v]
            check("H", a["symbol"], a[hold_key]["action"], a[hold_key]["reasons"], HOLD_ALERT, label)
            parts.append(f"{label}{a[hold_key]['action']}")
        summary.append(f"{show(a)}（{'、'.join(parts)}）")
    for sym in symbols("WATCHLIST"):
        try:
            a = analysis.analyze(sym)
        except Exception as e:
            print(sym, "失敗：", e)
            continue
        names[a["symbol"]] = show(a)
        for v in views:
            label, _, buy_key = VIEWS[v]
            check("W", a["symbol"], a[buy_key]["action"], a[buy_key]["reasons"], BUY_ALERT, label)

    # 自訂跌幅提醒
    dips = state.get("dips", {})
    rules = parse_dip_rules(os.environ.get("DIP_ALERTS", ""))
    targets = {a["symbol"]: a for a in held}
    own = lambda sym: next((a for k, a in targets.items() if k in (sym, sym + "O")), None)
    for sym, _ in rules:
        if sym != "*" and not own(sym):      # 門檻可以設在沒列入持股的股票上
            try:
                a = analysis.analyze(sym)
                targets[a["symbol"]] = a
            except Exception as e:
                print(sym, "失敗：", e)
    specific = {own(sym)["symbol"] for sym, _ in rules if sym != "*" and own(sym)}
    for sym, level in rules:
        group = [a for a in held if a["symbol"] not in specific] if sym == "*" else [own(sym)] if own(sym) else []
        for a in group:
            if a.get("drawdown") is None:
                continue
            key = f"{a['symbol']}@{level:.2f}"
            due, dips[key] = dip_due(a["drawdown"], level, dips.get(key, False))
            if not due:
                continue
            text = f"目前 {a['price']:,.2f}，距一年高點 −{a['drawdown'] * 100:.0f}%，達到你設定的 {level * 100:.0f}% 門檻。"
            stats = backtest.dip_stats(a["symbol"])
            five = next((r for r in (stats or {}).get("rows", []) if r["years"] == 5 and r.get("days")), None)
            if five:
                text += (f"\n歷史上類似跌幅時買進，5 年後上漲機率 {five['up'] * 100:.0f}%、年化中位數 {five['cagr'] * 100:+.1f}%"
                         f"（發生過 {five['episodes']} 次；過去的統計，不是預測）。")
            push(topic, f"{show(a)} 跌到你設定的 {level * 100:.0f}%", text + "\n回升後會重置，下次再跌到才會再通知。",
                 "chart_with_downwards_trend", 4, os.environ.get("DIGEST_URL") or url)
            print("已通知跌幅", a["symbol"], f"{level:.0%}")

    # AI 泡沫警示：等級改變就通知（含回到正常）
    try:
        ai = analysis.ai_watch()
        prev_ai = state.get("ai_level")
        state_ai = ai["level"]
        if prev_ai and prev_ai != state_ai:
            worse = analysis.AI_LEVELS.index(state_ai) > analysis.AI_LEVELS.index(prev_ai)
            push(topic, f"AI 泡沫警示：{prev_ai} → {state_ai}" + ("（轉弱）" if worse else "（好轉）"),
                 f"{ai['note']}。費半距高點 -{ai['drawdown'] * 100:.0f}%，{ai['count']} 檔 AI 龍頭中 {ai['below200']} 檔跌破 200 日線。",
                 *AI_TAGS[state_ai], url)
            print("已通知 AI 警示", prev_ai, "→", state_ai)
    except Exception as e:
        print("AI 警示失敗：", e)
        state_ai = state.get("ai_level")

    # 故障通知：一天最多一次
    wanted = symbols("HOLDINGS")
    if wanted and len(failed) * 2 >= len(wanted):
        problems.append(f"{len(wanted)} 檔持股中有 {len(failed)} 檔抓不到資料（{'、'.join(failed[:5])}）")
    try:
        age = scan_age_days(now)
        if age > 4:
            problems.append(f"每日掃描已經 {age:.0f} 天沒有更新，網站上的資料可能過期")
    except Exception as e:
        print("無法確認掃描時間：", e)
    if problems and state.get("problem_day") != today:
        push(topic, "選股雷達需要檢查", "；".join(problems) + "。可以請 Claude 幫忙看看。", "hammer_and_wrench", 4, url)
        state["problem_day"] = today
        print("已通知故障", problems)

    # 每週摘要
    week = last_saturday(now.date()).isoformat()
    if not first_run and held and state.get("digest") != week and not is_quiet(now.hour):
        lines = []
        for a in held:
            acts = "、".join(f"{VIEWS[v][0]}{a[VIEWS[v][1]]['action']}" for v in views)
            dd = f"，距高點 −{a['drawdown'] * 100:.0f}%" if a.get("drawdown") is not None and a["drawdown"] >= 0.005 else "，接近高點"
            lines.append(f"{show(a)}：{acts}{dd}")
        mk = []
        for idx in ("^TWII", "^GSPC"):
            try:
                m = analysis.market_status(idx)
                mk.append(f"{m['name']}{m['status']}")
            except Exception:
                pass
        attention = sum(a[VIEWS[v][1]]["action"] != "續抱" for a in held for v in views)
        push(topic, f"本週摘要：{'全部續抱' if not attention else f'{attention} 項需要留意'}",
             "\n".join(lines) + "\n\n" + "、".join(mk) + (f"；AI 泡沫警示：{state_ai}" if state_ai else "") +
             (f"\n抓不到：{'、'.join(failed)}" if failed else ""), "calendar", 2, os.environ.get("DIGEST_URL") or url)
        state["digest"] = week
        print("已發送每週摘要", week)
    elif first_run:
        state["digest"] = week

    if first_run:
        push(topic, "選股雷達通知已啟用", "目前持股：" + ("；".join(summary) or "無") +
             (f"\nAI 泡沫警示：{state_ai}" if state_ai else "") +
             "\n之後建議改變時會通知你。", "white_check_mark", 3, url)
    for sym, label, action, reasons, tag, priority in alerts:
        kind = "持股" if action in HOLD_ALERT else "買點"
        push(topic, f"{names[sym]} {label}建議{action}（{kind}）", "；".join(reasons), tag, priority, url)
        print("已通知", sym, label, action)

    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump({"actions": actions, "notified": notified, "ai_level": state_ai, "digest": state.get("digest"), "dips": dips,
                   "problem_day": state.get("problem_day"), "updated": now.isoformat()}, f, ensure_ascii=False)
    print(f"檢查完成：{len(actions)} 項建議，通知 {len(alerts)} 則")


if __name__ == "__main__":
    main()
