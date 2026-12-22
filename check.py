"""云端盯盘（GitHub Actions 上运行，每分钟检查一次）
- 全部用 Yahoo Finance 公开行情（BTC-USD、ETH-USD、NVDA、ANT、黄金 GC=F）
- 关键位穿越（每分钟比较收盘价）、1 小时急涨急跌
- 报警发 Telegram，前面标 [云端]；同一关键位 4 小时内只报一次（价格离开该线 1% 以上再回来才算新信号），急涨急跌 30 分钟内只报一次
- 每次启动后连续跑约 5.5 小时、每分钟查一次（python3 check.py --loop 330），结束后由工作流自动接上下一轮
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


def bars_binance(sym):
    rows = get_json(f"https://data-api.binance.vision/api/v3/klines?symbol={sym}&interval=1m&limit=90")
    return [(r[0] // 1000, float(r[1]), float(r[2]), float(r[3]), float(r[4])) for r in rows]


def bars_yahoo(sym):
    q = urllib.parse.quote(sym)
    d = get_json(f"https://query1.finance.yahoo.com/v8/finance/chart/{q}?interval=1m&range=1d&includePrePost=true")
    r = d["chart"]["result"][0]
    ts, qt = r.get("timestamp") or [], r["indicators"]["quote"][0]
    out = []
    for i, t in enumerate(ts):
        o, h, l, c = qt["open"][i], qt["high"][i], qt["low"][i], qt["close"][i]
        if None not in (o, h, l, c):
            out.append((t, o, h, l, c))
    return out


def fmt(p):
    return f"{p:,.1f}" if p >= 1000 else f"{p:,.2f}"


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
    st.setdefault("last", {}); st.setdefault("cool", {}); st.setdefault("lv", {})
    return st


def check_once(st):
    cfg = json.load(open(os.path.join(HERE, "config.json"), encoding="utf-8"))
    now = time.time()
    cool_s = cfg.get("cooldown_minutes", 30) * 60
    bj = datetime.now(timezone(timedelta(hours=8))).strftime("%m-%d %H:%M")

    def alert(key, text):
        if now - st["cool"].get(key, 0) < cool_s:
            print("冷却中，跳过:", text)
            return
        if tg(f"[云端] {text}（北京时间 {bj}）") is not False:
            st["cool"][key] = now  # 发送失败就不进冷却，下一分钟还会再试

    for s in cfg["symbols"]:
        name, tk = s["name"], s["ticker"]
        try:
            bars = bars_binance(tk) if s["source"] == "binance" else bars_yahoo(tk)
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

        # 关键位：上次价格在线的一边、现在价格到了另一边，才算穿越（用收盘价，不看盘中毛刺）
        # 同一条线报过一次后先“上锁”：4 小时内不再报，除非价格先离开这条线 1% 以上再回来
        if fresh:
            for lv in s.get("levels", []):
                x = lv["price"]
                key = f"{tk}|{x}"
                rec = st["lv"].get(key)
                if rec and abs(p - x) / x >= REARM_PCT / 100:
                    rec["away"] = True
                if not prev:
                    continue
                up, dn = prev["p"] < x <= p, prev["p"] > x >= p
                if not (up or dn):
                    continue
                if rec and not rec["away"] and now - rec["t"] < LEVEL_LOCK_H * 3600:
                    print("同一价位刚报过，跳过:", name, fmt(x))
                    continue
                word = "向上突破" if up else "向下跌破"
                if tg(f"[云端] {name} {word} {fmt(x)}（{lv.get('name', '')}），现价 {fmt(p)}（北京时间 {bj}）") is not False:
                    st["lv"][key] = {"t": now, "away": False}

        # 1 小时急涨急跌
        if fresh:
            hour = [b for b in bars if b[0] >= t_last - 3600]
            if len(hour) >= 30:
                p0 = hour[0][1]
                chg = (p - p0) / p0 * 100
                th = s.get("fast_move_pct_1h", cfg.get("default_fast_move_pct_1h", 3.0))
                if abs(chg) >= th:
                    alert(f"{tk}|fast{'up' if chg > 0 else 'dn'}",
                          f"{name} 1小时{'急涨' if chg > 0 else '急跌'} {chg:+.2f}%（{fmt(p0)} → {fmt(p)}）")

        if fresh or not prev:
            st["last"][tk] = {"p": p, "t": t_last}

    st["cool"] = {k: v for k, v in st["cool"].items() if now - v < 86400}
    st["lv"] = {k: v for k, v in st["lv"].items() if now - v["t"] < LEVEL_LOCK_H * 3600}


def save_state(st):
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    json.dump(st, open(STATE, "w", encoding="utf-8"), ensure_ascii=False, indent=1)


def main():
    minutes = float(sys.argv[sys.argv.index("--loop") + 1]) if "--loop" in sys.argv else 0
    end = time.time() + minutes * 60
    st = load_state()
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
        tg("[云端] ✅ 云端盯盘已连上 Telegram。之后每分钟检查一次关键位和急涨急跌。")
    main()
