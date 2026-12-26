"""云端盯盘（GitHub Actions 上运行，每分钟检查一次）
- 全部用 Yahoo Finance 公开行情（品种和提醒线都在 config.json 里改）
- 提醒线 = config 里手动写的固定线（可只报一个方向：dir=down 只报跌破，dir=up 只报突破）
  + 可选的每日自动线（auto_levels=true 时：日线 EMA7、EMA25、20 日最高、20 日最低）
- 品种 alerts=false：盘中完全不提醒，只出现在早上的汇总里
- 品种 drawdown_line_pct=20：早报里显示离“52 周最高点跌 20%”那条线还有多远（随新高自动变）
- 关键位穿越（每分钟比较收盘价）：同一条线 4 小时内只报一次，价格离开该线 1% 以上再回来才算新信号
- 1 小时急涨急跌：同一方向 30 分钟内只报一次
- 15 分钟放量（volume_alerts=true 时）：成交量超过前 20 根平均的 3 倍就报（美股开盘、收盘那根不算）
- 静音时段（默认喀麦隆时间 23:00–07:00）：只报急涨急跌，其他提醒攒到早上的每日汇总里
- 每日汇总（默认喀麦隆时间 08:00）：各品种现价、昨日涨跌、离每条提醒线多远，加上夜里攒下的提醒
- 每次启动后连续跑约 5.5 小时（python3 check.py --loop 330），结束后由工作流自动接上下一轮
只用 Python 标准库。TG_TOKEN / TG_CHAT_ID 来自仓库 Secrets。
"""
import json, os, sys, time, urllib.parse, urllib.request
from datetime import datetime, timezone, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(HERE, "state", "state.json")
LEVEL_LOCK_H = 4     # 同一关键位报过后，4 小时内不重复报
REARM_PCT = 1.0      # ……除非价格先离开这条线 1% 以上，再回来才算新信号
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}


def get_json(url):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode("utf-8"))


def yahoo(sym, interval, rng, prepost):
    q = urllib.parse.quote(sym)
    d = get_json(f"https://query1.finance.yahoo.com/v8/finance/chart/{q}?interval={interval}&range={rng}"
                 f"&includePrePost={'true' if prepost else 'false'}")
    r = d["chart"]["result"][0]
    ts, qt = r.get("timestamp") or [], r["indicators"]["quote"][0]
    out = []
    for i, t in enumerate(ts):
        o, h, l, c = qt["open"][i], qt["high"][i], qt["low"][i], qt["close"][i]
        v = (qt.get("volume") or [None] * len(ts))[i] or 0
        if None not in (o, h, l, c):
            out.append((t, o, h, l, c, v))
    return out, r.get("meta", {})


def bars_1m(sym):
    return yahoo(sym, "1m", "1d", True)[0]


def fmt(p):
    return f"{p:,.0f}" if p >= 10000 else f"{p:,.1f}" if p >= 1000 else f"{p:,.2f}"


def ema(vals, n):
    k, e = 2 / (n + 1), vals[0]
    for v in vals[1:]:
        e = v * k + e * (1 - k)
    return e


def tg(text):
    tok, chat = os.environ.get("TG_TOKEN"), os.environ.get("TG_CHAT_ID")
    print("ALERT:", text)
    if not tok or not chat:
        print("（没设 TG_TOKEN / TG_CHAT_ID，只打印不发送）")
        return
    data = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
    for i in range(3):  # 网络抖一下就重试，最多 3 次；失败也不让程序退出
        try:
            urllib.request.urlopen(urllib.request.Request(f"https://api.telegram.org/bot{tok}/sendMessage", data=data), timeout=15)
            return True
        except Exception as e:
            print(f"发送 Telegram 失败（第 {i + 1} 次）: {e}")
            time.sleep(5)
    return False


def load_state():
    try:
        st = json.load(open(STATE, encoding="utf-8"))
    except Exception:
        st = {}
    for k in ("last", "cool", "lv", "auto", "vol", "queue"):
        st.setdefault(k, [] if k == "queue" else {})
    return st


def daily_info(tk):
    """日线：昨日涨跌、EMA7/EMA25、20 日最高/最低（只用已经收完的日K线）"""
    bars, _ = yahoo(tk, "1d", "1y", False)
    today = datetime.now(timezone.utc).date()
    done = [b for b in bars if datetime.fromtimestamp(b[0], timezone.utc).date() < today]
    closes = [b[4] for b in done]
    last20 = done[-20:]
    return {
        "date": str(today),
        "close": closes[-1],
        "chg": (closes[-1] - closes[-2]) / closes[-2] * 100,
        "high52": max(b[2] for b in done),
        "levels": [
            {"price": round(ema(closes, 7), 2), "name": "日线 EMA7（自动）"},
            {"price": round(ema(closes, 25), 2), "name": "日线 EMA25（自动）"},
            {"price": max(b[2] for b in last20), "name": "20日最高（自动）"},
            {"price": min(b[3] for b in last20), "name": "20日最低（自动）"},
        ],
    }


def all_levels(s, st):
    lv = list(s.get("levels", []))
    if s.get("auto_levels", False) and s["ticker"] in st["auto"]:
        for a in st["auto"][s["ticker"]]["levels"]:  # 和手动线几乎重合（差 0.3% 以内）的自动线就不要了
            if all(abs(a["price"] - m["price"]) / m["price"] > 0.003 for m in lv):
                lv.append(a)
    return lv


def check_volume(s, st, send):
    """15 分钟放量：只在每个 15 分钟刚收完的头 3 分钟里查一次"""
    tk, name = s["ticker"], s.get("short", s["name"])
    if int(time.time() // 60) % 15 > 2:
        return
    bars, meta = yahoo(tk, "15m", "5d", False)
    now = time.time()
    done = [b for b in bars if b[0] + 900 <= now and b[5] > 0]
    if len(done) < 21:
        return
    b, before = done[-1], done[-21:-1]
    if st["vol"].get(tk) == b[0]:
        return  # 这根已经查过
    st["vol"][tk] = b[0]
    reg = (meta.get("currentTradingPeriod") or {}).get("regular") or {}
    if meta.get("instrumentType") == "EQUITY" and b[0] in (reg.get("start"), (reg.get("end") or 0) - 900):
        return  # 美股开盘第一根、收盘最后一根本来就量大，不算
    if now - b[0] > 45 * 60:
        return  # 太旧了（休市后的数据）
    avg = sum(x[5] for x in before) / len(before)
    if avg > 0 and b[5] >= s.get("volume_x", 3) * avg:
        chg = (b[4] - b[1]) / b[1] * 100
        send("vol", f"📊 {name} 15分钟放量 {b[5] / avg:.1f} 倍，{chg:+.2f}%（{fmt(b[1])}→{fmt(b[4])}）")


def daily_summary(cfg, st, local):
    lines = [f"☀️ 早报 {local:%m-%d}"]
    for s in cfg["symbols"]:
        tk = s["ticker"]
        short = s.get("short", s["name"])
        p = st["last"].get(tk, {}).get("p")
        a = st["auto"].get(tk)
        if p is None or not a:
            lines.append(f"{short}：暂时取不到数据")
            continue
        line = f"{short} {fmt(p)}（{a['chg']:+.1f}%）"
        lv = all_levels(s, st) if s.get("alerts", True) else []
        if lv:
            line += "  距 " + " · ".join(f"{fmt(x['price'])} {(x['price'] - p) / p * 100:+.1f}%"
                                         for x in sorted(lv, key=lambda x: x["price"]))
        if s.get("drawdown_line_pct") and a.get("high52"):  # 例：QQQ 从 52 周最高点跌 20% 那条线（规则书：定投翻倍）
            line_p = a["high52"] * (1 - s["drawdown_line_pct"] / 100)
            line += f"  距 -{s['drawdown_line_pct']:g}% 线 {fmt(line_p)} {(line_p - p) / p * 100:+.1f}%"
        lines.append(line)
    if st["queue"]:
        lines.append("")
        lines.append("🌙 夜里：")
        lines += [f"· {q}" for q in st["queue"][-10:]]
        if len(st["queue"]) > 10:
            lines.append(f"（还有 {len(st['queue']) - 10} 条更早的）")
    return "\n".join(lines)


def check_once(st):
    cfg = json.load(open(os.path.join(HERE, "config.json"), encoding="utf-8"))
    now = time.time()
    cool_s = cfg.get("cooldown_minutes", 30) * 60
    local = datetime.now(timezone(timedelta(hours=cfg.get("tz_offset_hours", 1))))
    q0, q1 = cfg.get("quiet_hours", [23, 7])
    quiet = (local.hour >= q0 or local.hour < q1) if q0 > q1 else (q0 <= local.hour < q1)

    def send(kind, text):
        """kind=fast 急涨急跌：随时发；其他：静音时段攒起来，早上汇总里一起发"""
        if quiet and kind != "fast":
            st["queue"].append(f"{local:%H:%M} {text}")
            print("静音时段，攒到早上:", text)
            return True
        return tg(f"{text} ☁️")

    for s in cfg["symbols"]:
        name, tk = s.get("short", s["name"]), s["ticker"]
        alerts_on = s.get("alerts", True)

        # 每天第一次检查时更新日线数据和自动提醒线
        if st["auto"].get(tk, {}).get("date") != str(datetime.now(timezone.utc).date()):
            try:
                st["auto"][tk] = daily_info(tk)
                print(f"{name} 自动提醒线:", [fmt(x["price"]) for x in st["auto"][tk]["levels"]])
            except Exception as e:
                print(f"{name} 日线取数失败: {e}")

        try:
            bars = bars_1m(tk)
        except Exception as e:
            print(f"{name} 取数失败: {e}")
            continue
        if not bars:
            print(f"{name} 没有数据（休市？）")
            continue
        t_last, p = bars[-1][0], bars[-1][4]
        fresh = now - t_last < 15 * 60  # 最新一根在 15 分钟内，才算在交易
        prev = st["last"].get(tk)  # {"p": 上次价格, "t": 上次检查时间}
        if prev and t_last - prev["t"] > 20 * 60:
            prev = None  # 上次检查太久以前（停过机/休市），不拿旧价格比，免得报出过时的“突破”
        print(f"{name}: {fmt(p)}  {'交易中' if fresh else '休市/无新数据'}")

        if not alerts_on:  # 只进早报的品种：记下价格就够了
            if fresh or not prev:
                st["last"][tk] = {"p": p, "t": t_last}
            continue

        # 关键位：上次价格在线的一边、现在价格到了另一边，才算穿越（用收盘价，不看盘中毛刺）
        # 同一条线报过一次后先“上锁”：4 小时内不再报，除非价格先离开这条线 1% 以上再回来
        if fresh:
            for lv in all_levels(s, st):
                x = lv["price"]
                key = f"{tk}|{x}"
                rec = st["lv"].get(key)
                if rec and abs(p - x) / x >= REARM_PCT / 100:
                    rec["away"] = True
                if not prev:
                    continue
                up, dn = prev["p"] < x <= p, prev["p"] > x >= p
                up, dn = up and lv.get("dir") != "down", dn and lv.get("dir") != "up"
                if not (up or dn):
                    continue
                if rec and not rec["away"] and now - rec["t"] < LEVEL_LOCK_H * 3600:
                    print("同一价位刚报过，跳过:", name, fmt(x))
                    continue
                word = "🔺 突破" if up else "🔻 跌破"
                if send("level", f"{word} {name} {fmt(x)}，现价 {fmt(p)}") is not False:
                    st["lv"][key] = {"t": now, "away": False}

        # 1 小时急涨急跌
        if fresh:
            hour = [b for b in bars if b[0] >= t_last - 3600]
            if len(hour) >= 30:
                p0 = hour[0][1]
                chg = (p - p0) / p0 * 100
                th = s.get("fast_move_pct_1h", cfg.get("default_fast_move_pct_1h", 3.0))
                key = f"{tk}|fast{'up' if chg > 0 else 'dn'}"
                if abs(chg) >= th and now - st["cool"].get(key, 0) >= cool_s:
                    if send("fast", f"⚡ {name} 1小时{'急涨' if chg > 0 else '急跌'} {chg:+.1f}%（{fmt(p0)}→{fmt(p)}）") is not False:
                        st["cool"][key] = now

        # 15 分钟放量
        if fresh and cfg.get("volume_alerts", False):
            try:
                check_volume(s, st, send)
            except Exception as e:
                print(f"{name} 成交量检查失败: {e}")

        if fresh or not prev:
            st["last"][tk] = {"p": p, "t": t_last}

    # 每日汇总：到了设定的钟点、今天还没发过，就发
    today = f"{local:%Y-%m-%d}"
    if local.hour >= cfg.get("daily_summary_hour", 8) and st.get("summary_date") != today and not quiet:
        if tg(daily_summary(cfg, st, local)) is not False:
            st["summary_date"] = today
            st["queue"] = []

    st["cool"] = {k: v for k, v in st["cool"].items() if now - v < 86400}
    st["lv"] = {k: v for k, v in st["lv"].items() if now - v["t"] < LEVEL_LOCK_H * 3600}


def save_state(st):
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    json.dump(st, open(STATE, "w", encoding="utf-8"), ensure_ascii=False, indent=1)


def main():
    minutes = float(sys.argv[sys.argv.index("--loop") + 1]) if "--loop" in sys.argv else 0
    end = time.time() + minutes * 60
    st = load_state()
    if "--summary-now" in sys.argv:  # 手动测试：马上打印一次每日汇总
        check_once(st)
        cfg = json.load(open(os.path.join(HERE, "config.json"), encoding="utf-8"))
        print(daily_summary(cfg, st, datetime.now(timezone(timedelta(hours=cfg.get("tz_offset_hours", 1))))))
        return
    while True:
        start = time.time()
        try:
            check_once(st)
        except Exception as e:  # 任何意外都只记下来，不让整轮盯盘停掉
            print("本次检查出错:", e)
        save_state(st)
        if time.time() + 60 > end:
            break
        time.sleep(max(1, 60 - (time.time() - start)))


if __name__ == "__main__":
    if os.environ.get("TEST_TG") == "1":
        tg("✅ 云端盯盘已连上 Telegram ☁️")
    main()
