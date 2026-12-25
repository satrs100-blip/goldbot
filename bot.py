# بوت تحليل وتنبيهات الذهب XAU/USD. لا يفتح أي صفقة.
import json, os, re, urllib.parse, urllib.request
from bisect import bisect_right
from datetime import datetime, timedelta, timezone

SPREAD = 0.30                       # فرق سعر تقريبي بالدولار
MIN_SCORE, STRONG_SCORE = 65, 80    # أقل قوة للإشارة، وقوة "الصفقة القوية"
MINUTES = {"M5": 5, "M15": 15, "M30": 30, "H1": 60, "H4": 240, "D1": 1440}
FIB = [0, 23.6, 38.2, 50, 61.8, 78.6, 100]
BAGHDAD = timezone(timedelta(hours=3))
STATE = "state.json"
SESSION = range(10, 23)             # ساعات التداول بتوقيت بغداد (لندن ونيويورك)
NEWS_WINDOW = timedelta(minutes=30) # منع الإشارات قبل وبعد الخبر القوي
DAY_LOSS = -2.0                     # حد الخسارة اليومية بوحدة R
NEWS_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
NAMES = {1: "صاعد", -1: "نازل", 0: "متذبذب"}
AI_MODELS = ["gemini-3.8-flash", "gemini-3.5-flash-lite"]   # الثاني احتياط


def notify(msg, title, priority=3):
    print(title, msg, sep="\n")
    body = json.dumps({"topic": os.environ["NTFY_TOPIC"].strip(), "title": title,
                       "message": msg, "priority": priority}).encode()
    urllib.request.urlopen(urllib.request.Request("https://ntfy.sh/", data=body), timeout=30)


def ask_ai(a, price, news, task):
    """رأي الذكاء. يرجع None إذا ماكو مفتاح أو فشل الطلب، والبوت يكمل بدونه."""
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key:
        return None
    data = {"السعر": round(price, 2), "الاتجاهات": {k: NAMES[v] for k, v in a["trends"].items()},
            "RSI": round(a["rsi"]), "MACD": round(a["macd"], 2), "ATR": round(a["atr"], 2),
            "دعم": a["sup"], "مقاومة": a["res"], "قوة الإشارة من 100": a["score"],
            "أسباب": a["why"], "أخبار دولار قوية قادمة (UTC)": (news or [])[:5]}
    prompt = ("أنت محلل ذهب XAU/USD حذر. اكتب بالعربي البسيط بأربعة أسطر كحد أقصى. "
              "اعتمد على البيانات المعطاة فقط ولا تخترع أسعاراً أو أخباراً، ولا تضمن الربح.\n"
              + task + "\nالبيانات: " + json.dumps(data, ensure_ascii=False))
    body = json.dumps({"contents": [{"parts": [{"text": prompt}]}]}).encode()
    for model in AI_MODELS:
        try:
            req = urllib.request.Request(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                data=body, headers={"Content-Type": "application/json", "x-goog-api-key": key})
            with urllib.request.urlopen(req, timeout=45) as r:
                parts = json.load(r)["candidates"][0]["content"]["parts"]
            text = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
            if text:
                return text[:900]
        except Exception as ex:
            print("ai:", model, ex)
    return None


def verdict(text):
    """أول كلمة من رأي الذكاء، حتى نقارن النتائج بعدين."""
    start = text.lstrip(" *#-_:.\"'«\n")
    for word in ("لا تدخل", "انتظر", "ادخل", "أدخل"):
        if start.startswith(word):
            return "ادخل" if word == "أدخل" else word
    return None


def read_gauge(text):
    """يحول رد الذكاء إلى مؤشر. يرجع None إذا الرد مو بالشكل المطلوب."""
    try:
        x = json.loads(re.search(r"\{.*\}", text, re.S).group())
        word, conf = x["direction"].strip(), int(x["confidence"])
        if word not in ("شراء", "بيع", "انتظر"):
            return None
        return {"direction": word, "confidence": min(max(conf, 0), 100), "reason": str(x["reason"])[:300]}
    except (AttributeError, KeyError, TypeError, ValueError):
        return None


def fetch(interval):
    q = urllib.parse.urlencode({"symbol": "XAU/USD", "interval": interval, "outputsize": 5000,
                                "timezone": "UTC", "apikey": os.environ["TD_API_KEY"].strip()})
    with urllib.request.urlopen("https://api.twelvedata.com/time_series?" + q, timeout=60) as r:
        data = json.load(r)
    if "values" not in data:
        raise RuntimeError("Twelve Data: " + str(data.get("message", data)))
    bars = [{"t": datetime.strptime(v["datetime"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc),
             "o": float(v["open"]), "h": float(v["high"]), "l": float(v["low"]),
             "c": float(v["close"])} for v in data["values"]]
    return sorted(bars, key=lambda b: b["t"])


def resample(bars, minutes):
    out = []
    for b in bars:
        ts = int(b["t"].timestamp())
        start = datetime.fromtimestamp(ts - ts % (minutes * 60), timezone.utc)
        if out and out[-1]["t"] == start:
            x = out[-1]
            x["h"], x["l"], x["c"] = max(x["h"], b["h"]), min(x["l"], b["l"]), b["c"]
        else:
            out.append(dict(b, t=start))
    return out


def ema(v, n):
    out, k = [v[0]], 2 / (n + 1)
    for x in v[1:]:
        out.append(out[-1] + k * (x - out[-1]))
    return out


def smooth(v, n):                   # تنعيم Wilder
    out = [v[0]]
    for x in v[1:]:
        out.append(out[-1] + (x - out[-1]) / n)
    return out


class Frame:
    def __init__(self, bars, minutes):
        self.bars, self.len = bars, timedelta(minutes=minutes)
        self.ends = [b["t"] + self.len for b in bars]
        c = [b["c"] for b in bars]
        d = [0.0] + [c[i] - c[i - 1] for i in range(1, len(c))]
        up, dn = smooth([max(x, 0) for x in d], 14), smooth([max(-x, 0) for x in d], 14)
        self.rsi = [100 * u / (u + w) if u + w else 50 for u, w in zip(up, dn)]
        tr = [bars[0]["h"] - bars[0]["l"]] + [
            max(b["h"] - b["l"], abs(b["h"] - c[i]), abs(b["l"] - c[i]))
            for i, b in enumerate(bars[1:])]
        self.atr = smooth(tr, 14)
        self.e20, self.e50, self.e200 = ema(c, 20), ema(c, 50), ema(c, 200)
        macd = [a - b for a, b in zip(ema(c, 12), ema(c, 26))]
        self.hist = [a - b for a, b in zip(macd, ema(macd, 9))]
        # القمم والقيعان: أعلى/أدنى من 3 شموع قبلها وبعدها
        self.highs, self.lows = [], []
        for i in range(3, len(bars) - 3):
            win = bars[i - 3:i + 4]
            if bars[i]["h"] == max(b["h"] for b in win):
                self.highs.append(i)
            if bars[i]["l"] == min(b["l"] for b in win):
                self.lows.append(i)

    def index(self, when):          # آخر شمعة مغلقة
        return bisect_right(self.ends, when) - 1

    def swings(self, i, idx, key, n):
        cut = bisect_right(idx, i - 3)
        return [self.bars[j][key] for j in idx[max(0, cut - n):cut]]

    def trend(self, i):
        c = self.bars[i]["c"]
        s = (1 if c > self.e50[i] else -1) + (1 if self.e20[i] > self.e50[i] else -1)
        s += 1 if self.hist[i] > 0 else -1
        s += 1 if c > self.e200[i] else -1
        h, l = self.swings(i, self.highs, "h", 2), self.swings(i, self.lows, "l", 2)
        if len(h) == 2 and len(l) == 2:
            if h[1] > h[0] and l[1] > l[0]:
                s += 1
            if h[1] < h[0] and l[1] < l[0]:
                s -= 1
        return 1 if s >= 3 else -1 if s <= -3 else 0


def build(m5, h1):
    return {tf: Frame(m5 if tf == "M5" else h1 if tf == "H1" else
                      resample(m5 if m < 60 else h1, m), m)
            for tf, m in MINUTES.items()}


def events_m15(f, i):
    """سحب السيولة والاختراق والشمعة القوية في شمعة M15."""
    b, atr = f.bars[i], f.atr[i - 1]
    prev = f.bars[max(0, i - 30):i]
    top, bottom = max(x["h"] for x in prev), min(x["l"] for x in prev)
    out = []
    if b["h"] > top and b["c"] < top:
        out.append((-1, f"سحب سيولة فوق {top:.2f}"))
    if b["l"] < bottom and b["c"] > bottom:
        out.append((1, f"سحب سيولة تحت {bottom:.2f}"))
    if b["c"] > top:
        out.append((1, f"اختراق للأعلى {top:.2f}"))
    if b["c"] < bottom:
        out.append((-1, f"كسر للأسفل {bottom:.2f}"))
    if b["h"] - b["l"] > 2 * atr:
        out.append((1 if b["c"] > b["o"] else -1, "شمعة قوية (اندفاع سعري)"))
    return out


def analyze(fr, when, price):
    idx = {tf: f.index(when) for tf, f in fr.items()}
    trends = {tf: f.trend(idx[tf]) for tf, f in fr.items()}
    m15, h1 = fr["M15"], fr["H1"]
    i, j = idx["M15"], idx["H1"]
    levels = h1.swings(j, h1.highs, "h", 15) + h1.swings(j, h1.lows, "l", 15)
    sup = max([x for x in levels if x < price], default=None)
    res = min([x for x in levels if x > price], default=None)
    seg = h1.bars[max(0, j - 119):j + 1]
    hi, lo = max(seg, key=lambda b: b["h"]), min(seg, key=lambda b: b["l"])
    rising = hi["t"] > lo["t"]
    size = hi["h"] - lo["l"]
    fib = {p: (hi["h"] - size * p / 100 if rising else lo["l"] + size * p / 100) for p in FIB}
    recent = [e for k in range(i - 2, i + 1) for e in events_m15(m15, k)]

    best = (0, 0, [], False)
    for d in (1, -1):
        score, why = 0, []
        for tf, pts in (("D1", 10), ("H4", 20), ("H1", 20), ("M30", 5), ("M15", 5)):
            if trends[tf] == d:
                score += pts
                why.append(f"اتجاه {tf} {NAMES[d]}")
        if m15.hist[i] * d > 0:
            score += 10
            why.append("MACD موافق")
        if (50 < m15.rsi[i] < 70) if d == 1 else (30 < m15.rsi[i] < 50):
            score += 10
            why.append(f"RSI {m15.rsi[i]:.0f}")
        found = sorted({text for side, text in recent if side == d})
        if found:
            score += 15
            why += found
        near = sup if d == 1 else res
        zone = 0.5 * h1.atr[j]
        if (near and abs(price - near) < zone) or any(abs(price - fib[p]) < zone for p in (38.2, 50, 61.8)):
            score += 5
            why.append("قرب دعم/مقاومة أو فيبوناتشي")
        cross = m15.hist[i] * d > 0 and m15.hist[i - 1] * d <= 0
        if score > best[0]:
            best = (score, d, why, bool(found) or cross)
    score, d, why, trigger = best
    signal = d if score >= MIN_SCORE and trigger and trends["H1"] == d else 0
    return {"signal": signal, "dir": d or 1, "score": score, "why": why, "trends": trends, "sup": sup,
            "res": res, "fib": fib, "recent": recent, "i": i,
            "rsi": m15.rsi[i], "macd": m15.hist[i], "atr": m15.atr[i]}


def plan(fr, a, price):
    d, atr, m15, i = a["signal"], a["atr"], fr["M15"], a["i"]
    last = m15.bars[i - 11:i + 1]
    edge = min(b["l"] for b in last) if d == 1 else max(b["h"] for b in last)
    risk = min(max((price - edge) * d + 0.3 * atr, atr), 3 * atr)
    return {"dir": d, "entry": price, "sl": price - d * risk, "risk": risk, "hit": 0,
            "tp": [price + d * risk * k for k in (1, 2, 3)]}


def follow(pos, bar):
    """يتابع الصفقة على شمعة M5. يرجع قائمة (اسم الحدث, السعر)."""
    d, out = pos["dir"], []
    worst, best = (bar["l"], bar["h"]) if d == 1 else (bar["h"], bar["l"])
    stop = pos["entry"] if pos["hit"] else pos["sl"]     # بعد TP1 الوقف على الدخول
    if (worst - stop) * d <= 0:
        return [("وقف على سعر الدخول" if pos["hit"] else "ضرب وقف الخسارة", stop)]
    while pos["hit"] < 3 and (best - pos["tp"][pos["hit"]]) * d >= 0:
        out.append((f"وصل TP{pos['hit'] + 1}", pos["tp"][pos["hit"]]))
        pos["hit"] += 1
    return out


def closed_by(event, pos):
    return "وقف" in event or pos["hit"] == 3


def result(pos, last_price):         # ثلث الصفقة عند كل هدف
    done = sum((1, 2, 3)[: pos["hit"]]) / 3
    rest = (last_price - pos["entry"]) * pos["dir"] / pos["risk"]
    return done + (3 - pos["hit"]) / 3 * rest - SPREAD / pos["risk"]


def side(d):
    return "BUY شراء" if d == 1 else "SELL بيع"


def report(a, price):
    t = " | ".join(f"{tf} {NAMES[v]}" for tf, v in a["trends"].items())
    fib = "\n".join(f"{p}%: {v:.2f}" for p, v in a["fib"].items())
    sig = side(a["signal"]) if a["signal"] else "WAIT انتظار"
    lv = lambda x: f"{x:.2f}" if x else "-"
    notify(f"{sig} | السعر {price:.2f}\nالقوة {a['score']}/100\n{t}\n"
           f"RSI {a['rsi']:.0f} | MACD {a['macd']:+.2f} | ATR {a['atr']:.2f}\n"
           f"دعم {lv(a['sup'])} | مقاومة {lv(a['res'])}\nفيبوناتشي:\n{fib}", "تحليل الذهب")


def backtest(fr):
    m5, m15 = fr["M5"].bars, fr["M15"]
    times, step = [b["t"] for b in m5], fr["M5"].len     # طول شمعة المتابعة
    res, pos, k, log = [], None, 0, []
    for i in range(250, len(m15.bars)):
        when = m15.ends[i]
        n = bisect_right(times, when - step)
        while pos and k < n:
            for name, price in follow(pos, m5[k]):
                if closed_by(name, pos):
                    res.append(result(pos, price))
                    log.append({"time": pos["opened"], "r": res[-1]})
                    pos = None
                    break
            k += 1
        if not pos:
            price = m15.bars[i]["c"]
            a = analyze(fr, when, price)
            if a["signal"] and not blockers(a, when, log, None):
                pos, k = plan(fr, a, price), n
                pos["opened"] = when.isoformat()
    if not res:
        notify("لا توجد صفقات في فترة الاختبار", "اختبار الاستراتيجية")
        return
    wins = sum(r > 0 for r in res)
    total = peak = drop = 0
    for r in res:                        # أسوأ نزول من أعلى ربح
        total += r
        peak = max(peak, total)
        drop = max(drop, peak - total)
    half = len(res) // 2
    notify(f"من {m15.bars[250]['t']:%d/%m} إلى {m15.bars[-1]['t']:%d/%m} \n"
           f"صفقات: {len(res)}\nرابحة: {100 * wins / len(res):.0f}%\nالمجموع: {sum(res):.1f} R\n"
           f"أسوأ نزول: {drop:.1f} R\nالنصف الأول {sum(res[:half]):.1f} R | النصف الثاني {sum(res[half:]):.1f} R\n"
           "بدون فلتر الأخبار وبدون رأي الذكاء، والماضي ما يضمن المستقبل",
           "اختبار الاستراتيجية")


def long_backtest(m15, h1):
    """اختبار على أشهر: الدخول والمتابعة على شموع M15."""
    fr = build(m15, h1)
    fr["M5"] = fr["M15"]
    backtest(fr)


def get_news():
    req = urllib.request.Request(NEWS_URL, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=20) as r:
        data = json.load(r)
    return [{"title": x["title"], "time": datetime.fromisoformat(x["date"]).astimezone(timezone.utc).isoformat()}
            for x in data if x.get("country") == "USD" and x.get("impact") == "High"]


def blockers(a, when, log, news):
    """أسباب تمنع الدخول. القائمة الفارغة تعني لا يوجد مانع."""
    d, out = a["dir"], []
    local = when.astimezone(BAGHDAD)
    if local.hour not in SESSION:
        out.append("خارج ساعات التداول النشطة (10 صباحاً إلى 11 ليلاً)")
    for n in news or []:
        if abs(datetime.fromisoformat(n["time"]) - when) <= NEWS_WINDOW:
            out.append("خبر دولار قوي قريب: " + n["title"])
            break
    if a["trends"]["H4"] == -d:
        out.append("الصفقة عكس اتجاه H4")
    today = sum(x["r"] for x in log if x["r"] is not None and
                datetime.fromisoformat(x["time"]).astimezone(BAGHDAD).date() == local.date())
    if today <= DAY_LOSS:
        out.append("وصلت حد الخسارة اليومي، توقف لباجر")
    return out


def grade(a, blocks):
    if a["signal"] and not blocks:
        return "قوية" if a["score"] >= STRONG_SCORE and a["trends"]["D1"] != -a["dir"] else "متوسطة"
    return "ضعيفة: لا تدخلها" if a["score"] >= 50 else "انتظار"


def liquidity(fr, when, price):
    """أماكن تجمع أوامر الوقف المحتملة: قمم وقيعان لم تكسر بعد (تقدير)."""
    ups, downs = [], []
    for tf in ("M15", "H1"):
        f = fr[tf]
        i = f.index(when)
        ups += f.swings(i, f.highs, "h", 25)
        downs += f.swings(i, f.lows, "l", 25)
    pick = lambda vals: [v for k, v in enumerate(vals) if k == 0 or abs(v - vals[k - 1]) > 1]
    return {"above": pick(sorted(v for v in ups if v > price))[:3],
            "below": pick(sorted((v for v in downs if v < price), reverse=True))[:3]}


def pending(fr, a):
    """سيناريو أوامر Buy Stop و Sell Stop حول نطاق آخر 20 شمعة M15."""
    m15, i, atr = fr["M15"], a["i"], a["atr"]
    last = m15.bars[i - 19:i + 1]
    out = []
    for d in (1, -1):
        edge = max(b["h"] for b in last) if d == 1 else min(b["l"] for b in last)
        entry, risk = edge + d * 0.1 * atr, 1.5 * atr
        out.append({"dir": d, "entry": entry, "sl": entry - d * risk,
                    "tp": [entry + d * risk * k for k in (1, 2, 3)]})
    return out


def candles(fr, when):
    out = {}
    for tf, f in fr.items():
        i = f.index(when)
        bars = f.bars[max(0, i - 149):i + 2]     # مع الشمعة الحالية غير المغلقة
        out[tf] = [[int(b["t"].timestamp()), round(b["o"], 2), round(b["h"], 2),
                    round(b["l"], 2), round(b["c"], 2)] for b in bars]
    return out


def run(m5, h1, state, now, manual, news=None):
    fr = build(m5, h1)
    price = m5[-1]["c"]
    fresh = now - m5[-1]["t"] < timedelta(minutes=30)     # السوق مفتوح
    a = analyze(fr, now, price)
    pos, log = state.get("pos"), state.get("log", [])
    blocks = blockers(a, now, log, news)
    if pos:
        seen = datetime.fromisoformat(pos["seen"])
        for bar in [b for b in m5 if b["t"] >= seen and b["t"] > datetime.fromisoformat(pos["opened"])]:
            pos["seen"] = bar["t"].isoformat()
            for name, level in follow(pos, bar):
                end = closed_by(name, pos)
                extra = f"\nالنتيجة {result(pos, level):.2f} R" if end else ""
                if name == "وصل TP1":
                    extra += "\nانقل وقف الخسارة إلى سعر الدخول"
                notify(f"{name} عند {level:.2f}{extra}", f"متابعة {side(pos['dir'])}", 4)
                if end:
                    for x in log:
                        if x["time"] == pos["opened"]:
                            x["status"], x["r"] = name, round(result(pos, level), 2)
                    pos = None
                    break
            if not pos:
                break
    ai = state.get("ai")
    warned = state.get("warned", [])
    for x in news or []:                        # تنبيه قبل الخبر القوي
        left = datetime.fromisoformat(x["time"]) - now
        tag = x["time"] + x["title"]
        if timedelta(0) < left <= NEWS_WINDOW and tag not in warned:
            notify(f"{x['title']}\nبعد {int(left.total_seconds() // 60)} دقيقة. لا تدخل صفقة جديدة.",
                   "خبر دولار قوي قريب", 4)
            warned = (warned + [tag])[-20:]
    stamp = fr["M15"].bars[a["i"]]["t"].isoformat()
    new_candle = stamp != state.get("m15")
    if fresh and new_candle:
        now_events = events_m15(fr["M15"], a["i"])
        if now_events:
            notify("\n".join(text for _, text in now_events) + f"\nالسعر {price:.2f}",
                   "تنبيه سيولة - ذهب", 4)
        if a["signal"] and not pos and blocks:
            notify(f"{side(a['signal'])} عند {price:.2f}\nالسبب: " + "، ".join(blocks),
                   "صفقة ضعيفة: لا تدخلها", 2)
        if a["signal"] and not pos and not blocks:
            pos = plan(fr, a, price)
            pos["opened"] = pos["seen"] = m5[-1]["t"].isoformat()
            strong = grade(a, blocks) == "قوية"
            log = (log + [{"time": pos["opened"], "dir": pos["dir"], "entry": price, "sl": pos["sl"],
                           "tp": pos["tp"], "score": a["score"], "why": a["why"],
                           "status": "مفتوحة", "r": None,
                           "grade": grade(a, blocks)}])[-100:]
            tps = "\n".join(f"TP{n}: {v:.2f}" for n, v in enumerate(pos["tp"], 1))
            notify(f"Entry: {price:.2f}\nSL: {pos['sl']:.2f}\n{tps}\nالقوة {a['score']}/100\n"
                   f"السبب: {'، '.join(a['why'])}",
                   ("صفقة قوية: " if strong else "إشارة: ") + side(pos["dir"]), 5 if strong else 4)
            text = ask_ai(a, price, news,
                          f"البوت أعطى إشارة {side(pos['dir'])}، دخول {price:.2f}، وقف {pos['sl']:.2f}، "
                          f"أهداف {[round(v, 2) for v in pos['tp']]}. ابدأ بكلمة: ادخل أو انتظر أو لا تدخل، ثم السبب.")
            if text:
                notify(text, "رأي الذكاء بالإشارة", 4)
                ai = {"time": now.isoformat(), "text": text}
                log[-1]["ai"] = verdict(text)
    gauge = state.get("gauge")
    slot = now.strftime("%Y-%m-%d-%H-") + str(now.minute // 30)     # كل نص ساعة
    local_hour = now.astimezone(BAGHDAD).hour
    if manual or (fresh and local_hour in SESSION and slot != state.get("slot")):
        g = read_gauge(ask_ai(a, price, news,
                              'أعط رأيك بالاتجاه الآن. أجب بكائن JSON فقط بلا أي نص آخر: '
                              '{"direction": "شراء" أو "بيع" أو "انتظر", "confidence": رقم من 0 إلى 100, '
                              '"reason": "سطر واحد"}') or "")
        if g:
            changed = g["direction"] != (gauge or {}).get("direction")
            if changed and g["direction"] != "انتظر" and g["confidence"] >= 60:
                notify(f"{g['direction']} | ثقته {g['confidence']}/100 | السعر {price:.2f}\n{g['reason']}\n"
                       "رأي فقط، مو إشارة دخول من البوت", "مؤشر الذكاء", 4)
            gauge = dict(g, time=now.isoformat(), price=price)
    block = now.astimezone(BAGHDAD).strftime("%Y-%m-%d-") + str(now.astimezone(BAGHDAD).hour // 4)
    if manual or (fresh and block != state.get("block")):
        report(a, price)
        text = ask_ai(a, price, news, "لخص وضع السوق الآن: ماذا أراقب، ومتى لا أدخل.")
        if text:
            notify(text, "تحليل الذكاء")
            ai = {"time": now.isoformat(), "text": text}
    view = state.get("view")
    if manual or fresh or not view or "candles" not in view:     # ما يعرضه التطبيق
        view = {"time": now.isoformat(), "price": price, "dir": a["dir"], "signal": a["signal"],
                "score": a["score"], "grade": grade(a, blocks), "blocks": blocks,
                "why": a["why"], "trends": a["trends"], "rsi": a["rsi"], "macd": a["macd"],
                "atr": a["atr"], "sup": a["sup"], "res": a["res"],
                "ema": {tf: [f.e20[f.index(now)], f.e50[f.index(now)], f.e200[f.index(now)]]
                        for tf, f in fr.items()},
                "fib": [[p, v] for p, v in a["fib"].items()], "liq": liquidity(fr, now, price),
                "pending": pending(fr, a), "candles": candles(fr, now),
                "news": None if news is None else
                        [n for n in news if datetime.fromisoformat(n["time"]) > now - NEWS_WINDOW][:5]}
    return {"view": view, "log": log, "pos": pos, "m15": stamp, "ai": ai, "warned": warned, "gauge": gauge, "slot": slot,
            "block": block if fresh else state.get("block")}


def main():
    try:
        with open(STATE) as fh:
            state = json.load(fh)
    except FileNotFoundError:
        state = {}
    manual = os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
    now = datetime.now(timezone.utc)
    cache = state.get("newscache")
    if not cache or now - datetime.fromisoformat(cache["at"]) > timedelta(hours=1):
        try:
            cache = {"at": now.isoformat(), "items": get_news()}
        except Exception as ex:          # الأخبار اختيارية: البوت يستمر بدونها
            print("news:", ex)
            cache = {"at": now.isoformat(), "items": cache["items"] if cache else None}
    try:
        state = run(fetch("5min"), fetch("1h"), state, now, manual, cache["items"])
        state["newscache"] = cache
        if manual:
            long_backtest(fetch("15min"), fetch("1h"))
    except Exception as ex:
        if manual:
            notify(f"{type(ex).__name__}: {ex}", "خطأ في البوت")
        raise
    with open(STATE, "w") as fh:
        json.dump(state, fh)


if __name__ == "__main__":
    main()
