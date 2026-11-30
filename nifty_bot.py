#!/usr/bin/env python3
"""
NIFTY Option Buying Bot v2  -  server version of "CE/PE Option Buying Helper v14"

Runs on your VPS. Every second it reads NIFTY from NSE, builds 5-minute candles and:
  * BUY CE / BUY PE alerts (with chart picture) on candle close
  * EXIT alerts: stoploss, target, 15:15 square-off
  * TRENDLINE BROKEN alerts (with chart picture)
  * STATUS update every 3 minutes (with chart picture): PCR, market trend,
    support / resistance, psychological levels, VWAP, EMA, RSI
  * Web dashboard with login: http://YOUR_VPS_IP:8080

Indicators (5-min chart, last 200 candles for levels):
  1. VWAP  (NIFTY futures VWAP, shifted onto spot; TWAP for history)
  2. EMA 9 / 21
  3. RSI 14
  4. Support / resistance: swing highs/lows of the last 200 candles,
     previous day high/low/close, psychological round numbers
  5. Auto trendlines (rising support from swing lows, falling resistance from swing highs)
  + PCR from the NSE option chain

Entry rules (BUY CE; BUY PE is the mirror):
  - 10:00-15:00 IST, no open trade, fewer than 2 losing trades today
  - VWAP and EMA 9/21 bullish, and at least 4 of 5 checks bullish
    (VWAP, EMA, RSI > 55, trendline, PCR > 1.20)
  - Trigger on the candle: bounce from support / VWAP / support trendline,
    retest of a broken resistance trendline, or close above resistance
  - Candle is green and closes above the previous candle's high
  - Room to the next resistance is at least the stoploss distance
  SL = below recent low / level (min 1 x ATR), target = 2 x risk

Signals are on the underlying, NOT a guarantee. Not financial advice. Use a stoploss.

  python3 nifty_bot.py            run live (waits for market hours)
  python3 nifty_bot.py --test     send a test Telegram message + chart
  python3 nifty_bot.py --demo     fake data: builds chart.png, runs dashboard
"""
import csv
import datetime as dt
import hmac
import io
import json
import logging
import math
import os
import random
import sys
import threading
import time

import requests

# ============================================================ settings
E = os.getenv
CFG = {
    "TELEGRAM_TOKEN": E("TELEGRAM_TOKEN", ""),
    "TELEGRAM_CHAT_ID": E("TELEGRAM_CHAT_ID", ""),
    "DASH_USER": E("DASH_USER", "admin"),
    "DASH_PASS": E("DASH_PASS", ""),              # dashboard disabled if empty
    "WEB_PORT": int(E("WEB_PORT", "8080")),
    "DATA_DIR": E("DATA_DIR", os.path.dirname(os.path.abspath(__file__))),
    "POLL_SECONDS": float(E("POLL_SECONDS", "1")),
    "STATUS_MINUTES": float(E("STATUS_MINUTES", "3")),   # status update interval
    "FUT_SECONDS": 3,
    "CHAIN_SECONDS": 30,
    "TF_MIN": 5,
    "HIST_CANDLES": 200,     # candles used for support/resistance + trendlines
    "PIVOT_LEN": 5,          # swing strength for support/resistance
    "TL_LEN": 8,             # swing strength for trendlines
    "TL_BUF_ATR": 0.25,
    "RETEST_BARS": 20,
    "RSI_UP": 55, "RSI_DN": 45,
    "PCR_BULL": 1.20, "PCR_BEAR": 1.00,
    "MIN_CHECKS": 4,         # of 5
    "SL_ATR_MIN": 1.0, "SL_BUF_ATR": 0.3, "RR": 2.0,
    "PSY_STEP": 100, "PSY_MAJOR": 500,
    "ENTRY_FROM": dt.time(10, 0), "ENTRY_TO": dt.time(15, 0),
    "SQUARE_OFF": dt.time(15, 15),
    "MAX_LOSSES_DAY": 2,
    "STRIKE_STEP": 50,
}
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
OPEN_T, CLOSE_T = dt.time(9, 15), dt.time(15, 30)
log = logging.getLogger("nifty")


def now_ist():
    return dt.datetime.now(IST).replace(tzinfo=None)


def fmt(x, d=2):
    return "-" if x is None else f"{x:,.{d}f}"


# ============================================================ NSE data
class NSE:
    BASE = "https://www.nseindia.com"
    HEADERS = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://www.nseindia.com/option-chain",
    }

    def __init__(self):
        self.s = requests.Session()
        self.s.headers.update(self.HEADERS)
        self.last_warm = 0
        self.expiry, self.expiry_day = None, None
        self.warm()

    def warm(self):
        try:
            self.s.get(self.BASE, timeout=10)
            self.s.get(self.BASE + "/option-chain", timeout=10)
        except requests.RequestException as e:
            log.warning("NSE warm-up failed: %s", e)
        self.last_warm = time.time()

    def get(self, path, params=None):
        if time.time() - self.last_warm > 240:
            self.warm()
        for attempt in range(3):
            try:
                r = self.s.get(self.BASE + path, params=params, timeout=10)
                if r.status_code in (401, 403):
                    self.warm()
                    continue
                r.raise_for_status()
                return r.json()
            except (requests.RequestException, ValueError):
                time.sleep(1 + attempt)
        log.warning("NSE request failed: %s", path)
        return None

    def spot(self):
        for row in (self.get("/api/allIndices") or {}).get("data", []):
            if row.get("index") == "NIFTY 50":
                return float(row["last"])
        return None

    def futures(self):
        best = None
        for st in (self.get("/api/quote-derivative", {"symbol": "NIFTY"}) or {}).get("stocks", []):
            md = st.get("metadata", {})
            if md.get("instrumentType") != "Index Futures":
                continue
            try:
                exp = dt.datetime.strptime(md["expiryDate"], "%d-%b-%Y")
            except (KeyError, ValueError):
                continue
            if best is None or exp < best[0]:
                best = (exp, st)
        if not best:
            return None
        md = best[1]["metadata"]
        ti = best[1].get("marketDeptOrderBook", {}).get("tradeInfo", {})
        return {"price": float(md.get("lastPrice") or 0),
                "vwap": float(ti["vwap"]) if ti.get("vwap") else None,
                "volume": float(ti.get("tradedVolume") or md.get("numberOfContractsTraded") or 0)}

    def option_chain(self):
        today = now_ist().date()
        rows, spot = None, None
        if self.expiry_day != today:
            info = self.get("/api/option-chain-contract-info", {"symbol": "NIFTY"})
            exps = (info or {}).get("expiryDates") or []
            self.expiry = exps[0] if exps else None
            self.expiry_day = today if self.expiry else None
        if self.expiry:
            d = self.get("/api/option-chain-v3", {"type": "Indices", "symbol": "NIFTY", "expiry": self.expiry})
            rec = (d or {}).get("records", {})
            rows, spot = rec.get("data"), rec.get("underlyingValue")
        if not rows:
            rec = (self.get("/api/option-chain-indices", {"symbol": "NIFTY"}) or {}).get("records", {})
            exps = rec.get("expiryDates") or []
            if exps:
                self.expiry = exps[0]
                rows = [r for r in rec.get("data", []) if r.get("expiryDate") == self.expiry]
                spot = rec.get("underlyingValue")
        if not rows:
            return None
        chain = {}
        for r in rows:
            ce, pe = r.get("CE") or {}, r.get("PE") or {}
            chain[float(r.get("strikePrice", 0))] = {
                "ce_oi": float(ce.get("openInterest") or 0), "ce_ltp": float(ce.get("lastPrice") or 0),
                "pe_oi": float(pe.get("openInterest") or 0), "pe_ltp": float(pe.get("lastPrice") or 0)}
        tce = sum(v["ce_oi"] for v in chain.values())
        tpe = sum(v["pe_oi"] for v in chain.values())
        return {"expiry": self.expiry, "spot": spot, "chain": chain, "pcr": tpe / tce if tce else None}


def load_history():
    """Last ~5 days of 5-min NIFTY candles (Yahoo) merged with our own saved candles."""
    out = {}
    try:
        import yfinance as yf
        df = yf.download("^NSEI", period="5d", interval="5m", progress=False, auto_adjust=False)
        if hasattr(df.columns, "nlevels") and df.columns.nlevels > 1:
            df.columns = df.columns.get_level_values(0)
        for ts, r in df.iterrows():
            t = ts.tz_convert("Asia/Kolkata").tz_localize(None).to_pydatetime()
            if t + dt.timedelta(minutes=CFG["TF_MIN"]) > now_ist():
                continue  # unfinished candle
            out[t] = {"t": t, "o": float(r["Open"]), "h": float(r["High"]),
                      "l": float(r["Low"]), "c": float(r["Close"]), "vw": None}
        log.info("Loaded %d candles from Yahoo", len(out))
    except Exception as e:  # noqa
        log.warning("Yahoo history failed: %s", e)
    path = os.path.join(CFG["DATA_DIR"], "candles.csv")
    if os.path.exists(path):
        with open(path) as f:
            for r in csv.DictReader(f):
                t = dt.datetime.fromisoformat(r["t"])
                out[t] = {"t": t, "o": float(r["o"]), "h": float(r["h"]), "l": float(r["l"]),
                          "c": float(r["c"]), "vw": float(r["vw"]) if r["vw"] else None}
    return [out[k] for k in sorted(out)][-600:]


def save_candle(c):
    path = os.path.join(CFG["DATA_DIR"], "candles.csv")
    new = not os.path.exists(path)
    with open(path, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["t", "o", "h", "l", "c", "vw"])
        w.writerow([c["t"].isoformat(), c["o"], c["h"], c["l"], c["c"], "" if c["vw"] is None else c["vw"]])


# ============================================================ indicators
def ema_s(v, n):
    out, e, k = [None] * len(v), None, 2 / (n + 1)
    for i, x in enumerate(v):
        if i < n - 1:
            continue
        e = sum(v[i - n + 1:i + 1]) / n if e is None else x * k + e * (1 - k)
        out[i] = e
    return out


def rsi_s(v, n=14):
    out = [None] * len(v)
    if len(v) <= n:
        return out
    g = [max(v[i] - v[i - 1], 0) for i in range(1, len(v))]
    l = [max(v[i - 1] - v[i], 0) for i in range(1, len(v))]
    ag, al = sum(g[:n]) / n, sum(l[:n]) / n
    for i in range(n, len(v)):
        if i > n:
            ag = (ag * (n - 1) + g[i - 1]) / n
            al = (al * (n - 1) + l[i - 1]) / n
        out[i] = 100.0 if al == 0 else 100 - 100 / (1 + ag / al)
    return out


def atr_adx_s(cs, n=14):
    """Wilder ATR and ADX / +DI / -DI."""
    N = len(cs)
    atr, adx, pdi, mdi = [None] * N, [None] * N, [None] * N, [None] * N
    if N <= n * 2:
        return atr, adx, pdi, mdi
    tr, pdm, mdm = [0.0], [0.0], [0.0]
    for i in range(1, N):
        c, p = cs[i], cs[i - 1]
        tr.append(max(c["h"] - c["l"], abs(c["h"] - p["c"]), abs(c["l"] - p["c"])))
        up, dn = c["h"] - p["h"], p["l"] - c["l"]
        pdm.append(up if up > dn and up > 0 else 0.0)
        mdm.append(dn if dn > up and dn > 0 else 0.0)
    a, sp, sm = sum(tr[1:n + 1]), sum(pdm[1:n + 1]), sum(mdm[1:n + 1])
    dxs = []
    for i in range(n, N):
        if i > n:
            a, sp, sm = a - a / n + tr[i], sp - sp / n + pdm[i], sm - sm / n + mdm[i]
        atr[i] = a / n
        pdi[i], mdi[i] = (100 * sp / a, 100 * sm / a) if a else (0, 0)
        s = pdi[i] + mdi[i]
        dxs.append(100 * abs(pdi[i] - mdi[i]) / s if s else 0)
        if len(dxs) == n:
            adx[i] = sum(dxs) / n
        elif len(dxs) > n:
            adx[i] = (adx[i - 1] * (n - 1) + dxs[-1]) / n
    return atr, adx, pdi, mdi


def vwap_s(cs):
    """Futures VWAP shifted to spot when we have it, else daily TWAP of hlc3."""
    out, day, s, k = [], None, 0.0, 0
    for c in cs:
        if c["t"].date() != day:
            day, s, k = c["t"].date(), 0.0, 0
        s += (c["h"] + c["l"] + c["c"]) / 3
        k += 1
        out.append(c["vw"] if c.get("vw") else s / k)
    return out


def is_pivot(cs, i, L, key):
    v = cs[i][key]
    win = [cs[j][key] for j in range(i - L, i + L + 1) if j != i]
    return all(v > w for w in win) if key == "h" else all(v < w for w in win)


def tl_value(tl, i):
    return None if tl is None else tl["p1"] + tl["sl"] * (i - tl["b1"])


def find_tl(cs, piv, i, kind, buf):
    """Join newest swing point to the OLDEST earlier point whose line no close has crossed."""
    for a in range(len(piv) - 1):
        b2, p2 = piv[a]
        for b in range(len(piv) - 1, a, -1):
            b1, p1 = piv[b]
            if b2 <= b1 or (kind == "sup" and p2 <= p1) or (kind == "res" and p2 >= p1):
                continue
            sl = (p2 - p1) / (b2 - b1)
            ok = all((cs[k]["c"] >= p1 + sl * (k - b1) - buf) if kind == "sup"
                     else (cs[k]["c"] <= p1 + sl * (k - b1) + buf) for k in range(b1, i + 1))
            if ok:
                return {"b1": b1, "p1": p1, "b2": b2, "sl": sl, "broken": False, "brk": None}
    return None


def trendlines(cs, start, atr):
    """Replay the last N candles like the Pine script. Returns (sup, res, events on last bar)."""
    L = CFG["TL_LEN"]
    lows, highs, sup, res, ev = [], [], None, None, []
    for i in range(start, len(cs)):
        buf = (atr[i] or 0) * CFG["TL_BUF_ATR"]
        j = i - L
        if j - L >= start:
            if is_pivot(cs, j, L, "l"):
                lows = ([(j, cs[j]["l"])] + lows)[:5]
                t = find_tl(cs, lows, i, "sup", buf)
                if t and (sup is None or (t["b1"], t["b2"]) != (sup["b1"], sup["b2"])):
                    sup = t
            if is_pivot(cs, j, L, "h"):
                highs = ([(j, cs[j]["h"])] + highs)[:5]
                t = find_tl(cs, highs, i, "res", buf)
                if t and (res is None or (t["b1"], t["b2"]) != (res["b1"], res["b2"])):
                    res = t
        if sup and not sup["broken"] and cs[i]["c"] < tl_value(sup, i) - buf:
            sup["broken"], sup["brk"] = True, i
            if i == len(cs) - 1:
                ev.append("sup")
        if res and not res["broken"] and cs[i]["c"] > tl_value(res, i) + buf:
            res["broken"], res["brk"] = True, i
            if i == len(cs) - 1:
                ev.append("res")
    return sup, res, ev


def candle_pattern(cs):
    if len(cs) < 3:
        return "-"
    c1, c0 = cs[-1], cs[-2]
    body = lambda c: abs(c["c"] - c["o"])
    r = c1["h"] - c1["l"]
    if r <= 0:
        return "-"
    up, lo = c1["h"] - max(c1["o"], c1["c"]), min(c1["o"], c1["c"]) - c1["l"]
    if c0["c"] < c0["o"] and c1["c"] > c1["o"] and c1["o"] <= c0["c"] and c1["c"] >= c0["o"] and body(c1) > body(c0):
        return "Bullish Engulfing"
    if c0["c"] > c0["o"] and c1["c"] < c1["o"] and c1["o"] >= c0["c"] and c1["c"] <= c0["o"] and body(c1) > body(c0):
        return "Bearish Engulfing"
    if lo >= 2 * body(c1) and lo >= 0.55 * r and up <= 0.15 * r:
        return "Hammer"
    if up >= 2 * body(c1) and up >= 0.55 * r and lo <= 0.15 * r:
        return "Shooting Star"
    if body(c1) <= 0.1 * r:
        return "Doji"
    if body(c1) >= 0.9 * r:
        return "Bullish Marubozu" if c1["c"] > c1["o"] else "Bearish Marubozu"
    return "Green candle" if c1["c"] > c1["o"] else "Red candle"


def nearest(levels, price, gap):
    above = [x for x in levels if x is not None and x > price + gap]
    below = [x for x in levels if x is not None and x < price - gap]
    return (max(below) if below else None), (min(above) if above else None)


# ============================================================ analysis
def analyze(cs, pcr=None):
    """Everything the bot knows about the last CLOSED candle."""
    n = len(cs)
    if n < 30:
        return None
    i = n - 1
    cl = [c["c"] for c in cs]
    e9, e21, rsi = ema_s(cl, 9), ema_s(cl, 21), rsi_s(cl)
    atr, adx, pdi, mdi = atr_adx_s(cs)
    vw = vwap_s(cs)
    start = max(0, n - CFG["HIST_CANDLES"])
    c, p = cs[i], cs[i - 1]
    A = atr[i] or (c["h"] - c["l"]) or 1
    price = c["c"]

    # previous day
    today = c["t"].date()
    prev = [x for x in cs if x["t"].date() < today]
    pday = prev[-1]["t"].date() if prev else None
    pc = [x for x in prev if x["t"].date() == pday]
    pdh = max(x["h"] for x in pc) if pc else None
    pdl = min(x["l"] for x in pc) if pc else None
    pdc = pc[-1]["c"] if pc else None

    # psychological levels
    st, mj = CFG["PSY_STEP"], CFG["PSY_MAJOR"]
    psy_below = math.floor(price / st) * st
    psy = [psy_below + k * st for k in range(-2, 4)]
    psy_major = [x for x in psy if x % mj == 0]

    # swing support / resistance from last 200 candles
    L = CFG["PIVOT_LEN"]
    swings = []
    for j in range(start + L, n - L):
        if is_pivot(cs, j, L, "h"):
            swings.append(("H", j, cs[j]["h"]))
        if is_pivot(cs, j, L, "l"):
            swings.append(("L", j, cs[j]["l"]))
    levels = [s[2] for s in swings] + [pdh, pdl, pdc] + psy
    gap = price * 0.0001
    sup, res = nearest(levels, price, gap)
    psup, pres = nearest(levels, p["c"], gap)

    # trendlines
    stl, rtl, tl_ev = trendlines(cs, start, atr)
    sv, rv = tl_value(stl, i), tl_value(rtl, i)
    tlbuf = A * CFG["TL_BUF_ATR"]
    tl_up = (sv is not None and not stl["broken"] and price > sv) or (rv is not None and rtl["broken"] and price > rv)
    tl_dn = (rv is not None and not rtl["broken"] and price < rv) or (sv is not None and stl["broken"] and price < sv)
    s_tl = 1 if tl_up and not tl_dn else -1 if tl_dn and not tl_up else 0

    # the 5 checks (+1 bullish / -1 bearish / 0 neutral)
    chk = {
        "VWAP": (1 if price > vw[i] else -1 if price < vw[i] else 0, f"{fmt(vw[i])}"),
        "EMA 9/21": (1 if (e9[i] or 0) > (e21[i] or 0) else -1, f"{fmt(e9[i])} / {fmt(e21[i])}"),
        "RSI": (1 if (rsi[i] or 50) > CFG["RSI_UP"] else -1 if (rsi[i] or 50) < CFG["RSI_DN"] else 0, fmt(rsi[i], 1)),
        "Trendline": (s_tl, ("Sup " + fmt(sv) + (" BROKEN" if stl and stl["broken"] else "") if sv else "Sup -")
                      + " | " + ("Res " + fmt(rv) + (" BROKEN" if rtl and rtl["broken"] else "") if rv else "Res -")),
        "PCR": (0 if pcr is None else 1 if pcr > CFG["PCR_BULL"] else -1 if pcr < CFG["PCR_BEAR"] else 0,
                "-" if pcr is None else f"{pcr:.2f}"),
    }
    score = sum(v[0] for v in chk.values())

    # market trend
    e21_up = e21[i] is not None and e21[i - 5] is not None and e21[i] > e21[i - 5]
    e21_dn = e21[i] is not None and e21[i - 5] is not None and e21[i] < e21[i - 5]
    adxv = adx[i] or 0
    if adxv >= 22 and pdi[i] > mdi[i] and e21_up and price > vw[i]:
        trend = "📈 TRENDING UP"
    elif adxv >= 22 and mdi[i] > pdi[i] and e21_dn and price < vw[i]:
        trend = "📉 TRENDING DOWN"
    elif adxv < 18:
        trend = "↔ SIDEWAYS / RANGE"
    else:
        trend = "〰 WEAK " + ("BULLISH" if score > 0 else "BEARISH" if score < 0 else "MIXED")
    bias = "BULLISH (CE side)" if score >= 3 else "BEARISH (PE side)" if score <= -3 else "NEUTRAL (wait)"

    # entry triggers
    green, red = c["c"] > c["o"], c["c"] < c["o"]
    trig_ce, trig_pe, lvl_ce, lvl_pe = None, None, None, None
    if green:
        if psup and c["l"] <= psup + 0.25 * A and c["c"] > psup:
            trig_ce, lvl_ce = "Support bounce", psup
        elif c["l"] <= vw[i] + tlbuf and c["c"] > vw[i] and p["c"] > vw[i - 1]:
            trig_ce, lvl_ce = "VWAP bounce", vw[i]
        elif sv and not stl["broken"] and c["l"] <= sv + tlbuf and c["c"] > sv:
            trig_ce, lvl_ce = "Trendline bounce", sv
        elif rv and rtl["broken"] and i - rtl["brk"] <= CFG["RETEST_BARS"] and i > rtl["brk"] and c["l"] <= rv + tlbuf and c["c"] > rv:
            trig_ce, lvl_ce = "Trendline break-retest", rv
        elif pres and p["c"] <= pres < c["c"]:
            trig_ce, lvl_ce = "Resistance breakout", pres
        elif "res" in tl_ev:
            trig_ce, lvl_ce = "Trendline breakout", rv
    if red:
        if pres and c["h"] >= pres - 0.25 * A and c["c"] < pres:
            trig_pe, lvl_pe = "Resistance rejection", pres
        elif c["h"] >= vw[i] - tlbuf and c["c"] < vw[i] and p["c"] < vw[i - 1]:
            trig_pe, lvl_pe = "VWAP rejection", vw[i]
        elif rv and not rtl["broken"] and c["h"] >= rv - tlbuf and c["c"] < rv:
            trig_pe, lvl_pe = "Trendline rejection", rv
        elif sv and stl["broken"] and i - stl["brk"] <= CFG["RETEST_BARS"] and i > stl["brk"] and c["h"] >= sv - tlbuf and c["c"] < sv:
            trig_pe, lvl_pe = "Trendline break-retest", sv
        elif psup and p["c"] >= psup > c["c"]:
            trig_pe, lvl_pe = "Support breakdown", psup
        elif "sup" in tl_ev:
            trig_pe, lvl_pe = "Trendline breakdown", sv

    def tag(name, lvl):  # name the level type, e.g. "Support bounce (Psy 26,000)"
        if lvl is None:
            return name
        if any(abs(lvl - x) < 0.01 for x in psy):
            return f"{name} (Psychological {lvl:,.0f})"
        if lvl in (pdh, pdl, pdc):
            return f"{name} ({'PDH' if lvl == pdh else 'PDL' if lvl == pdl else 'PDC'} {lvl:,.0f})"
        return f"{name} ({lvl:,.0f})"
    if trig_ce:
        trig_ce = tag(trig_ce, lvl_ce) if "Support" in trig_ce or "Resistance" in trig_ce else trig_ce
    if trig_pe:
        trig_pe = tag(trig_pe, lvl_pe) if "Support" in trig_pe or "Resistance" in trig_pe else trig_pe
    near_psy = min(psy, key=lambda x: abs(x - price))

    low3, high3 = min(x["l"] for x in cs[-3:]), max(x["h"] for x in cs[-3:])
    sl_ce = min(min(low3, lvl_ce or low3) - A * CFG["SL_BUF_ATR"], price - A * CFG["SL_ATR_MIN"])
    sl_pe = max(max(high3, lvl_pe or high3) + A * CFG["SL_BUF_ATR"], price + A * CFG["SL_ATR_MIN"])
    risk_ce, risk_pe = price - sl_ce, sl_pe - price
    room_ce = (res is None or res - price >= risk_ce) and (rv is None or rtl["broken"] or rv <= price or rv - price >= risk_ce)
    room_pe = (sup is None or price - sup >= risk_pe) and (sv is None or stl["broken"] or sv >= price or price - sv >= risk_pe)
    bulls = sum(1 for v in chk.values() if v[0] == 1)
    bears = sum(1 for v in chk.values() if v[0] == -1)
    setup_ce = (trig_ce and c["c"] > p["h"] and chk["VWAP"][0] == 1 and chk["EMA 9/21"][0] == 1
                and bulls >= CFG["MIN_CHECKS"] and room_ce)
    setup_pe = (trig_pe and c["c"] < p["l"] and chk["VWAP"][0] == -1 and chk["EMA 9/21"][0] == -1
                and bears >= CFG["MIN_CHECKS"] and room_pe)

    return {
        "t": c["t"], "price": price, "i": i, "atr": A, "pdh": pdh, "pdl": pdl, "pdc": pdc,
        "e9": e9, "e21": e21, "rsi": rsi, "vw": vw, "adx": adxv,
        "sup": sup, "res": res, "swings": swings, "near_psy": near_psy, "psy": psy, "psy_major": psy_major,
        "stl": stl, "rtl": rtl, "tl_events": tl_ev, "chk": chk, "score": score,
        "trend": trend, "bias": bias, "pattern": candle_pattern(cs), "pcr": pcr,
        "setup_ce": bool(setup_ce), "setup_pe": bool(setup_pe),
        "trig_ce": trig_ce, "trig_pe": trig_pe,
        "sl_ce": sl_ce, "sl_pe": sl_pe, "tgt_ce": price + risk_ce * CFG["RR"], "tgt_pe": price - risk_pe * CFG["RR"],
    }


# ============================================================ chart picture
def draw_chart(cs, a, trades, title="NIFTY 5-min", show=110):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    n = len(cs)
    s0 = max(0, n - show)
    xs = list(range(s0, n))
    bg, fg, grid = "#0f1218", "#d0d4dc", "#232833"
    fig, (ax, ax2) = plt.subplots(2, 1, figsize=(13, 7.5), sharex=True,
                                  gridspec_kw={"height_ratios": [4, 1]}, facecolor=bg)
    for x in (ax, ax2):
        x.set_facecolor(bg)
        x.tick_params(colors=fg, labelsize=8)
        x.grid(color=grid, lw=0.6)
        for sp in x.spines.values():
            sp.set_color(grid)
    for k in xs:
        c = cs[k]
        col = "#26a69a" if c["c"] >= c["o"] else "#ef5350"
        ax.vlines(k, c["l"], c["h"], color=col, lw=0.8)
        ax.add_patch(plt.Rectangle((k - 0.35, min(c["o"], c["c"])), 0.7, max(abs(c["c"] - c["o"]), 0.01), color=col))
    vline = [a["vw"][k] if k == s0 or cs[k]["t"].date() == cs[k - 1]["t"].date() else float("nan") for k in xs]
    ax.plot(xs, vline, color="#ff9800", lw=1.6, label="VWAP")  # gap at each new day
    ax.plot(xs, [a["e9"][k] for k in xs], color="#00bcd4", lw=1.1, label="EMA 9")
    ax.plot(xs, [a["e21"][k] for k in xs], color="#ab47bc", lw=1.1, label="EMA 21")
    lo = min(cs[k]["l"] for k in xs)
    hi = max(cs[k]["h"] for k in xs)
    pad = (hi - lo) * 0.08
    ax.set_ylim(lo - pad, hi + pad)
    right = n + 6

    used = []   # label positions, so labels at the same price don't overlap

    def hline(y, color, text, ls="-", lw=1.2):
        if y is None or not (lo - pad <= y <= hi + pad):
            return
        ax.hlines(y, s0, right, colors=color, linestyles=ls, lw=lw)
        step = (hi - lo + 2 * pad) * 0.03
        ty = y
        while any(abs(ty - u) < step for u in used):
            ty -= step
        used.append(ty)
        ax.text(right, ty, f" {text} {y:,.0f}", color=color, fontsize=8, va="center")

    hline(a["res"], "#ff1744", "RESISTANCE", lw=2)
    hline(a["sup"], "#00e676", "SUPPORT", lw=2)
    for y in a["psy"]:
        major = y in a["psy_major"]
        hline(y, "#ffd54f", "Psy" + (" ★" if major else ""), ls=":", lw=1.6 if major else 0.9)
    for y, nm, col in ((a["pdh"], "PDH", "#e57373"), (a["pdl"], "PDL", "#81c784"), (a["pdc"], "PDC", "#9e9e9e")):
        hline(y, col, nm, ls="--", lw=0.9)
    for kind, tl, col in (("sup", a["stl"], "#00c853"), ("res", a["rtl"], "#ff1744")):
        if tl:
            x0 = max(tl["b1"], s0)
            ax.plot([x0, n - 1], [tl_value(tl, x0), tl_value(tl, n - 1)],
                    color="#ff9800" if tl["broken"] else col, lw=2, ls="--" if tl["broken"] else "-",
                    label=("Support TL" if kind == "sup" else "Resistance TL") + (" (broken)" if tl["broken"] else ""))
    for tr in trades:
        k = tr.get("i")
        if k is None or k < s0:
            continue
        up = tr["side"] == "CE"
        y = cs[k]["l"] - pad * 0.3 if up else cs[k]["h"] + pad * 0.3
        ax.annotate("BUY CE" if up else "BUY PE", (k, y), color="white", fontsize=8, ha="center",
                    va="top" if up else "bottom", fontweight="bold",
                    bbox=dict(boxstyle="round,pad=0.25", fc="#00c853" if up else "#d50000", ec="none"))
        if tr.get("open"):
            hline(tr["sl"], "#ff5252", "SL", ls="--")
            hline(tr["tgt"], "#69f0ae", "TARGET", ls="--")
    ax.legend(loc="upper left", fontsize=8, facecolor=bg, edgecolor=grid, labelcolor=fg)
    chk = " | ".join(f"{k} {'▲' if v[0] > 0 else '▼' if v[0] < 0 else '•'}" for k, v in a["chk"].items())
    trend_plain = "".join(ch for ch in a["trend"] if ord(ch) < 0x2190).strip()
    ax.set_title(f"{title}   {a['price']:,.2f}   {trend_plain}   PCR {fmt(a['pcr'])}\n{chk}",
                 color=fg, fontsize=10, loc="left")
    ax2.plot(xs, [a["rsi"][k] for k in xs], color="#7e57c2", lw=1.2)
    for y, col in ((70, "#ef5350"), (CFG["RSI_UP"], "#555"), (CFG["RSI_DN"], "#555"), (30, "#26a69a")):
        ax2.axhline(y, color=col, lw=0.7, ls=":")
    ax2.set_ylim(10, 90)
    ax2.set_ylabel("RSI 14", color=fg, fontsize=8)
    ticks = xs[::12]
    ax2.set_xticks(ticks)
    ax2.set_xticklabels([cs[k]["t"].strftime("%d %H:%M") for k in ticks], fontsize=7)
    ax2.set_xlim(s0 - 1, right + 10)
    fig.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=110, facecolor=bg)
    plt.close(fig)
    return buf.getvalue()


# ============================================================ Telegram
def tg_text(text):
    print("\n" + text.replace("<b>", "").replace("</b>", "") + "\n")
    tok, chat = CFG["TELEGRAM_TOKEN"], CFG["TELEGRAM_CHAT_ID"]
    if tok and chat:
        try:
            requests.post(f"https://api.telegram.org/bot{tok}/sendMessage",
                          data={"chat_id": chat, "text": text, "parse_mode": "HTML"}, timeout=15)
        except requests.RequestException as e:
            log.error("Telegram: %s", e)


def tg_photo(png, caption):
    tok, chat = CFG["TELEGRAM_TOKEN"], CFG["TELEGRAM_CHAT_ID"]
    print("\n" + caption.replace("<b>", "").replace("</b>", "") + "\n")
    if not (tok and chat):
        return
    try:
        cap = caption if len(caption) <= 1000 else caption[:990] + "…"
        requests.post(f"https://api.telegram.org/bot{tok}/sendPhoto",
                      data={"chat_id": chat, "caption": cap, "parse_mode": "HTML"},
                      files={"photo": ("chart.png", png, "image/png")}, timeout=30)
    except requests.RequestException as e:
        log.error("Telegram photo: %s", e)


def arrow(v):
    return "🟢" if v > 0 else "🔴" if v < 0 else "⚪"


def status_text(a, spot=None):
    px = spot or a["price"]
    lines = [f"<b>NIFTY {px:,.2f}</b>   ⏰ {now_ist():%H:%M} IST",
             f"Trend: <b>{a['trend']}</b>  (ADX {a['adx']:.0f})",
             f"Bias: <b>{a['bias']}</b>  score {a['score']:+d}/5",
             f"PCR: <b>{fmt(a['pcr'])}</b> " + ("bullish" if a["chk"]["PCR"][0] > 0 else "bearish" if a["chk"]["PCR"][0] < 0 else "neutral"),
             f"Resistance: <b>{fmt(a['res'], 0)}</b>   Support: <b>{fmt(a['sup'], 0)}</b>",
             f"Nearest psychological level: <b>{a['near_psy']:,.0f}</b> ({px - a['near_psy']:+,.0f} pts)",
             "Psychological: " + ", ".join(f"{x:,.0f}{'★' if x in a['psy_major'] else ''}"
                                           for x in a["psy"] if abs(x - px) <= 2 * CFG["PSY_STEP"]),
             f"PDH {fmt(a['pdh'], 0)} | PDL {fmt(a['pdl'], 0)} | PDC {fmt(a['pdc'], 0)}"]
    lines += [f"{arrow(v[0])} {k}: {v[1]}" for k, v in a["chk"].items()]
    lines.append(f"5-min candle: {a['pattern']}")
    return "\n".join(lines)


# ============================================================ bot
class Bot:
    def __init__(self, demo=False):
        self.demo = demo
        self.cs = []
        self.a = None
        self.trades = []           # history (for markers)
        self.trade = None          # open trade
        self.losses = 0
        self.day = None
        self.pcr = None
        self.chain, self.expiry = {}, None
        self.spot = None
        self.cur = None            # forming candle
        self.lock = threading.Lock()
        self.png = None
        self.last_status = 0

    # ---- candle close
    def on_close(self, notify=True, draw=True):
        a = analyze(self.cs, self.pcr)
        if not a:
            return
        c = self.cs[-1]
        if self.day != c["t"].date():
            self.day, self.losses = c["t"].date(), 0
        events = []
        if "sup" in a["tl_events"]:
            events.append(f"⚠️ <b>SUPPORT TRENDLINE BROKEN</b> at {c['c']:,.2f} (line {fmt(tl_value(a['stl'], a['i']))})\nCE side weak - watch for PE on retest")
        if "res" in a["tl_events"]:
            events.append(f"⚠️ <b>RESISTANCE TRENDLINE BROKEN</b> at {c['c']:,.2f} (line {fmt(tl_value(a['rtl'], a['i']))})\nPE side weak - watch for CE on retest")
        t = c["t"].time()
        entry_time = CFG["ENTRY_FROM"] <= t < CFG["ENTRY_TO"] or self.demo
        if self.trade is None and entry_time and self.losses < CFG["MAX_LOSSES_DAY"]:
            for side in ("CE", "PE"):
                if a["setup_" + side.lower()]:
                    self.trade = {"side": side, "i": a["i"], "t": c["t"], "entry": c["c"], "open": True,
                                  "sl": a["sl_" + side.lower()], "tgt": a["tgt_" + side.lower()],
                                  "why": a["trig_" + side.lower()]}
                    self.trades.append(self.trade)
                    events.append(self.entry_msg(a))
                    break
        if self.trade and (t >= CFG["SQUARE_OFF"] and not self.demo):
            events.append(self.close_trade(c["c"], "Square-off time"))
        with self.lock:
            self.a = a
            if draw or (notify and events):
                self.png = draw_chart(self.cs, a, self.trades)
        for e in events:
            if notify:
                tg_photo(self.png, e)

    def entry_msg(self, a):
        tr = self.trade
        side = tr["side"]
        atm = round(a["price"] / CFG["STRIKE_STEP"]) * CFG["STRIKE_STEP"]
        ltp = (self.chain.get(float(atm)) or {}).get("ce_ltp" if side == "CE" else "pe_ltp")
        head = "🟢 <b>BUY CE (Call)</b>" if side == "CE" else "🔴 <b>BUY PE (Put)</b>"
        return "\n".join([
            f"{head} — NIFTY {a['price']:,.2f}",
            f"Option: {atm:.0f} {side}" + (f" @ ₹{ltp:.2f}" if ltp else "") + (f"  exp {self.expiry}" if self.expiry else ""),
            f"Setup: {tr['why']} + close beyond prev candle",
            f"SL (spot): <b>{tr['sl']:,.2f}</b>   Target (spot): <b>{tr['tgt']:,.2f}</b>",
            f"Trend: {a['trend']}   PCR {fmt(a['pcr'])}",
            *[f"{arrow(v[0])} {k}: {v[1]}" for k, v in a["chk"].items()],
            f"S {fmt(a['sup'], 0)} | R {fmt(a['res'], 0)}   Candle: {a['pattern']}",
            "<i>Not advice. Respect your stoploss.</i>"])

    def close_trade(self, px, why):
        tr = self.trade
        pts = (px - tr["entry"]) if tr["side"] == "CE" else (tr["entry"] - px)
        if pts < 0:
            self.losses += 1
        tr["open"], self.trade = False, None
        icon = "✅" if pts >= 0 else "❌"
        return f"{icon} <b>EXIT {tr['side']}</b> — {why}\nNIFTY {px:,.2f}   Result {pts:+.1f} pts (spot)"

    def on_tick(self, px):
        """Check SL / target on every price tick."""
        tr = self.trade
        if not tr:
            return
        msg = None
        if tr["side"] == "CE":
            if px <= tr["sl"]:
                msg = self.close_trade(tr["sl"], "Stoploss hit")
            elif px >= tr["tgt"]:
                msg = self.close_trade(tr["tgt"], "Target hit 🎯")
        else:
            if px >= tr["sl"]:
                msg = self.close_trade(tr["sl"], "Stoploss hit")
            elif px <= tr["tgt"]:
                msg = self.close_trade(tr["tgt"], "Target hit 🎯")
        if msg:
            tg_text(msg)

    def send_status(self):
        if not self.a:
            return
        with self.lock:
            png = self.png
        tg_photo(png, "📊 <b>3-MIN UPDATE</b>\n" + status_text(self.a, self.spot)
                 + (f"\n📌 In trade: {self.trade['side']} from {self.trade['entry']:,.2f} | SL {self.trade['sl']:,.2f} | T {self.trade['tgt']:,.2f}"
                    if self.trade else ""))

    # ---- dashboard data
    def state_json(self):
        with self.lock:
            a, cs = self.a, list(self.cs[-CFG["HIST_CANDLES"]:])
            cur = dict(self.cur) if self.cur else None
        if not a:
            return {"ready": False}
        off = len(self.cs) - len(cs)
        ts = lambda t: int((t - dt.datetime(1970, 1, 1)).total_seconds())
        ser = lambda arr: [{"time": ts(c["t"]), "value": round(arr[k + off], 2)}
                           for k, c in enumerate(cs) if arr[k + off] is not None]
        candles = [{"time": ts(c["t"]), "open": c["o"], "high": c["h"], "low": c["l"], "close": c["c"]} for c in cs]
        if cur and (not cs or cur["t"] > cs[-1]["t"]):
            candles.append({"time": ts(cur["t"]), "open": cur["o"], "high": cur["h"], "low": cur["l"], "close": cur["c"]})
        tls = []
        n = len(self.cs)
        for kind, tl in (("sup", a["stl"]), ("res", a["rtl"])):
            if tl and tl["b1"] >= off:
                tls.append({"kind": kind, "broken": tl["broken"],
                            "points": [{"time": ts(self.cs[tl["b1"]]["t"]), "value": round(tl["p1"], 2)},
                                       {"time": ts(self.cs[n - 1]["t"]), "value": round(tl_value(tl, n - 1), 2)}]})
        markers = [{"time": ts(tr["t"]), "position": "belowBar" if tr["side"] == "CE" else "aboveBar",
                    "color": "#00c853" if tr["side"] == "CE" else "#ff1744",
                    "shape": "arrowUp" if tr["side"] == "CE" else "arrowDown", "text": "BUY " + tr["side"]}
                   for tr in self.trades if tr["t"] >= cs[0]["t"]]
        return {
            "ready": True, "candles": candles, "vwap": ser(a["vw"]), "ema9": ser(a["e9"]),
            "ema21": ser(a["e21"]), "rsi": ser(a["rsi"]), "trendlines": tls, "markers": markers,
            "levels": {"support": a["sup"], "resistance": a["res"], "pdh": a["pdh"], "pdl": a["pdl"],
                       "pdc": a["pdc"], "psy": a["psy"], "psy_major": a["psy_major"]},
            "status": {"spot": self.spot or a["price"], "trend": a["trend"], "bias": a["bias"],
                       "score": a["score"], "pcr": a["pcr"], "adx": round(a["adx"], 1),
                       "pattern": a["pattern"], "updated": now_ist().strftime("%d-%b %H:%M:%S"),
                       "checks": [{"name": k, "dir": v[0], "text": v[1]} for k, v in a["chk"].items()],
                       "trade": None if not self.trade else {k: self.trade[k] for k in ("side", "entry", "sl", "tgt", "why")}},
        }

    # ---- live loop
    def run_live(self):
        nse = NSE()
        self.cs = load_history()
        if self.cs:
            self.on_close(notify=False)
        tf = CFG["TF_MIN"]
        while True:
            wait_for_market()
            tg_text(f"📡 NIFTY bot started {now_ist():%d-%b %H:%M} IST — {len(self.cs)} candles loaded")
            last_fut = last_chain = 0
            basis = None
            while True:
                t0 = time.time()
                now = now_ist()
                if now.time() >= CLOSE_T or now.weekday() >= 5:
                    break
                if t0 - last_chain >= CFG["CHAIN_SECONDS"]:
                    oc = nse.option_chain()
                    if oc:
                        self.pcr, self.chain, self.expiry = oc["pcr"], oc["chain"], oc["expiry"]
                    last_chain = t0
                px = nse.spot()
                if t0 - last_fut >= CFG["FUT_SECONDS"]:
                    fut = nse.futures()
                    if fut and fut["price"] and fut["vwap"] and px:
                        basis = (fut["price"] - px, fut["vwap"])
                    last_fut = t0
                if px:
                    self.spot = px
                    start = dt.datetime.combine(now.date(), OPEN_T)
                    b = start + dt.timedelta(minutes=int((now - start).total_seconds() // (tf * 60)) * tf)
                    if self.cs and b <= self.cs[-1]["t"]:
                        pass  # history already has this candle
                    elif self.cur is None or b > self.cur["t"]:
                        if self.cur:
                            done = dict(self.cur)
                            self.cs.append(done)
                            self.cs = self.cs[-600:]
                            save_candle(done)
                            self.on_close()
                        self.cur = {"t": b, "o": px, "h": px, "l": px, "c": px, "vw": None}
                    else:
                        self.cur["h"], self.cur["l"], self.cur["c"] = max(self.cur["h"], px), min(self.cur["l"], px), px
                    if self.cur and basis:
                        self.cur["vw"] = basis[1] - basis[0]       # futures VWAP moved onto spot
                    self.on_tick(px)
                if t0 - self.last_status >= CFG["STATUS_MINUTES"] * 60 and self.a:
                    self.send_status()
                    self.last_status = t0
                time.sleep(max(0.0, CFG["POLL_SECONDS"] - (time.time() - t0)))
            if self.cur:
                self.cs.append(self.cur)
                save_candle(self.cur)
                self.cur = None
                self.on_close()
            if self.trade:
                tg_text(self.close_trade(self.spot or self.cs[-1]["c"], "Market closed"))
            tg_text(f"🔔 Market closed {now_ist():%d-%b}. Bot sleeping till next session.")

    # ---- demo with fake data
    def run_demo(self, candles=260):
        random.seed(7)
        t = dt.datetime.combine(now_ist().date() - dt.timedelta(days=4), OPEN_T)
        px, drift = 26000.0, 0.0
        for k in range(candles):
            if k % 25 == 0:
                drift = random.choice([-6, -3, 0, 3, 6])
            o = px
            c = o + drift + random.gauss(0, 12)
            h = max(o, c) + abs(random.gauss(0, 7))
            l = min(o, c) - abs(random.gauss(0, 7))
            self.cs.append({"t": t, "o": o, "h": h, "l": l, "c": c, "vw": None})
            px = c
            t += dt.timedelta(minutes=5)
            if t.time() >= CLOSE_T:
                t = dt.datetime.combine(t.date() + dt.timedelta(days=1), OPEN_T)
            self.pcr = 1.0 + 0.4 * math.sin(k / 15)
            if len(self.cs) >= 30:
                self.on_tick(c)
                last = k >= candles - 60
                self.on_close(notify=last, draw=(k == candles - 1))
        self.spot = self.cs[-1]["c"]


def wait_for_market():
    while True:
        n = now_ist()
        if n.weekday() < 5 and OPEN_T <= n.time() < CLOSE_T:
            return
        nxt = dt.datetime.combine(n.date(), OPEN_T)
        if n.time() >= OPEN_T or n.weekday() >= 5:
            nxt += dt.timedelta(days=1)
            while nxt.weekday() >= 5:
                nxt += dt.timedelta(days=1)
        log.info("Market closed. Waiting until %s IST", nxt)
        time.sleep(min(600, max(5, (nxt - n).total_seconds())))


# ============================================================ web dashboard
PAGE = r"""<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>NIFTY Bot</title>
<script src="https://unpkg.com/lightweight-charts@4.2.0/dist/lightweight-charts.standalone.production.js"></script>
<style>body{margin:0;background:#0f1218;color:#d0d4dc;font:14px system-ui,sans-serif}
header{display:flex;flex-wrap:wrap;gap:14px;align-items:center;padding:10px 14px;border-bottom:1px solid #232833}
.big{font-size:22px;font-weight:700}.pill{padding:3px 10px;border-radius:12px;background:#232833}
#chart{height:62vh}#rsi{height:16vh}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:8px;padding:10px 14px}
.card{background:#171b23;border:1px solid #232833;border-radius:8px;padding:8px 10px}.k{color:#8a93a5;font-size:12px}
.up{color:#26a69a}.dn{color:#ef5350}.nt{color:#ffd54f}a{color:#8a93a5}</style></head><body>
<header><span class="big" id="spot">NIFTY</span><span class="pill" id="trend"></span><span class="pill" id="bias"></span>
<span class="pill" id="pcr"></span><span class="k" id="upd"></span><span style="flex:1"></span><a href="/logout">Logout</a></header>
<div id="chart"></div><div id="rsi"></div><div class="grid" id="cards"></div>
<script>
const opt={layout:{background:{color:'#0f1218'},textColor:'#d0d4dc'},grid:{vertLines:{color:'#1c212b'},horzLines:{color:'#1c212b'}},
 timeScale:{timeVisible:true,secondsVisible:false},rightPriceScale:{borderColor:'#232833'}};
const ch=LightweightCharts.createChart(document.getElementById('chart'),opt);
const rc=LightweightCharts.createChart(document.getElementById('rsi'),opt);
const cs=ch.addCandlestickSeries({upColor:'#26a69a',downColor:'#ef5350',borderVisible:false,wickUpColor:'#26a69a',wickDownColor:'#ef5350'});
const vw=ch.addLineSeries({color:'#ff9800',lineWidth:2,title:'VWAP',priceLineVisible:false});
const e9=ch.addLineSeries({color:'#00bcd4',lineWidth:1,title:'EMA9',priceLineVisible:false});
const e21=ch.addLineSeries({color:'#ab47bc',lineWidth:1,title:'EMA21',priceLineVisible:false});
const rs=rc.addLineSeries({color:'#7e57c2',lineWidth:1,title:'RSI'});
[70,55,45,30].forEach(v=>rs.createPriceLine({price:v,color:'#444',lineStyle:2,lineWidth:1,axisLabelVisible:false}));
let tlS=[],pl=[],first=true;
ch.timeScale().subscribeVisibleLogicalRangeChange(r=>{if(r)rc.timeScale().setVisibleLogicalRange(r)});
function cls(d){return d>0?'up':d<0?'dn':'nt'}
function f(x){return x==null?'-':Number(x).toLocaleString('en-IN',{maximumFractionDigits:2})}
async function load(){
 const r=await fetch('/api/state');if(r.status==401){location='/login';return}
 const d=await r.json();if(!d.ready)return;
 cs.setData(d.candles);vw.setData(d.vwap);e9.setData(d.ema9);e21.setData(d.ema21);rs.setData(d.rsi);cs.setMarkers(d.markers);
 pl.forEach(p=>cs.removePriceLine(p));pl=[];const L=d.levels;
 const add=(p,c,t,s,w)=>{if(p!=null)pl.push(cs.createPriceLine({price:p,color:c,title:t,lineStyle:s,lineWidth:w}))};
 add(L.resistance,'#ff1744','RESISTANCE',0,2);add(L.support,'#00e676','SUPPORT',0,2);
 add(L.pdh,'#e57373','PDH',2,1);add(L.pdl,'#81c784','PDL',2,1);add(L.pdc,'#9e9e9e','PDC',2,1);
 L.psy.forEach(p=>add(p,'#ffd54f',L.psy_major.includes(p)?'PSY ★':'PSY',1,L.psy_major.includes(p)?2:1));
 const tr=d.status.trade;if(tr){add(tr.sl,'#ff5252','SL',2,2);add(tr.tgt,'#69f0ae','TARGET',2,2);add(tr.entry,'#2196f3','ENTRY',0,1)}
 tlS.forEach(s=>ch.removeSeries(s));tlS=[];
 d.trendlines.forEach(t=>{const s=ch.addLineSeries({color:t.broken?'#ff9800':(t.kind=='sup'?'#00c853':'#ff1744'),lineWidth:2,
  lineStyle:t.broken?2:0,priceLineVisible:false,lastValueVisible:false});s.setData(t.points);tlS.push(s)});
 if(first){ch.timeScale().fitContent();first=false}
 const S=d.status;document.getElementById('spot').textContent='NIFTY '+f(S.spot);
 document.getElementById('trend').textContent=S.trend+'  ADX '+S.adx;document.getElementById('bias').textContent=S.bias+' ('+(S.score>0?'+':'')+S.score+'/5)';
 document.getElementById('pcr').textContent='PCR '+f(S.pcr);document.getElementById('upd').textContent='updated '+S.updated;
 let h=S.checks.map(c=>`<div class="card"><div class="k">${c.name}</div><div class="${cls(c.dir)}">${c.dir>0?'▲':c.dir<0?'▼':'•'} ${c.text}</div></div>`).join('');
 h+=`<div class="card"><div class="k">Support / Resistance</div><span class="up">${f(L.support)}</span> / <span class="dn">${f(L.resistance)}</span></div>`;
 h+=`<div class="card"><div class="k">Psychological</div>${L.psy.map(f).join(', ')}</div>`;
 h+=`<div class="card"><div class="k">5-min candle</div>${S.pattern}</div>`;
 h+=`<div class="card"><div class="k">Trade</div>${tr?`<b class="${tr.side=='CE'?'up':'dn'}">${tr.side}</b> ${f(tr.entry)} SL ${f(tr.sl)} T ${f(tr.tgt)}`:'No open trade'}</div>`;
 document.getElementById('cards').innerHTML=h;}
load();setInterval(load,3000);
</script></body></html>"""

LOGIN = """<!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1"><title>Login</title>
<style>body{background:#0f1218;color:#d0d4dc;font:15px system-ui;display:grid;place-items:center;height:100vh;margin:0}
form{background:#171b23;padding:24px;border-radius:10px;border:1px solid #232833;display:grid;gap:10px;width:260px}
input,button{padding:9px;border-radius:6px;border:1px solid #333;background:#0f1218;color:#fff}button{background:#2962ff;border:0}</style></head>
<body><form method="post"><b>NIFTY Bot</b>{err}<input name="u" placeholder="User"><input name="p" type="password" placeholder="Password"><button>Login</button></form></body></html>"""


def start_web(bot):
    if not CFG["DASH_PASS"]:
        log.warning("DASH_PASS not set - web dashboard disabled")
        return
    from flask import Flask, Response, jsonify, redirect, request, session
    app = Flask(__name__)
    app.secret_key = E("DASH_SECRET") or os.urandom(24)
    fails = {}

    def ok():
        return session.get("ok") is True

    @app.route("/login", methods=["GET", "POST"])
    def login():
        err = ""
        if request.method == "POST":
            ip = request.remote_addr
            if fails.get(ip, (0, 0))[0] >= 5 and time.time() - fails[ip][1] < 600:
                return LOGIN.replace("{err}", "<span style='color:#ef5350'>Too many tries, wait 10 min</span>"), 429
            if hmac.compare_digest(request.form.get("u", ""), CFG["DASH_USER"]) and \
                    hmac.compare_digest(request.form.get("p", ""), CFG["DASH_PASS"]):
                session["ok"] = True
                fails.pop(ip, None)
                return redirect("/")
            fails[ip] = (fails.get(ip, (0, 0))[0] + 1, time.time())
            err = "<span style='color:#ef5350'>Wrong user or password</span>"
        return LOGIN.replace("{err}", err)

    @app.route("/logout")
    def logout():
        session.clear()
        return redirect("/login")

    @app.route("/")
    def home():
        return PAGE if ok() else redirect("/login")

    @app.route("/api/state")
    def api():
        if not ok():
            return jsonify({"error": "login"}), 401
        return jsonify(bot.state_json())

    @app.route("/chart.png")
    def png():
        if not ok():
            return redirect("/login")
        with bot.lock:
            data = bot.png
        return Response(data or b"", mimetype="image/png")

    th = threading.Thread(target=lambda: app.run(host="0.0.0.0", port=CFG["WEB_PORT"], threaded=True,
                                                 use_reloader=False), daemon=True)
    th.start()
    log.info("Dashboard on http://0.0.0.0:%d", CFG["WEB_PORT"])
    return app


# ============================================================ main
if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if "--test" in sys.argv:
        b = Bot(demo=True)
        b.run_demo(candles=120)
        tg_photo(b.png, "✅ <b>Test from NIFTY bot</b> (fake data)\n" + status_text(b.a))
    elif "--demo" in sys.argv:
        b = Bot(demo=True)
        b.run_demo()
        with open(os.path.join(CFG["DATA_DIR"], "chart.png"), "wb") as f:
            f.write(b.png)
        print("chart.png written.", "Trades:", [(t["side"], t["why"]) for t in b.trades])
        if CFG["DASH_PASS"]:
            start_web(b)
            print(f"Dashboard: http://localhost:{CFG['WEB_PORT']}  (Ctrl+C to stop)")
            while True:
                time.sleep(60)
    else:
        bot = Bot()
        start_web(bot)
        try:
            bot.run_live()
        except KeyboardInterrupt:
            print("Stopped.")
