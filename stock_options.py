"""Stock option ideas (paper test): 50-day average + daily MACD + volume, checked against news and results dates.

Uses finished daily candles and NSE's end-of-day F&O file, so every idea is a plan for the NEXT trading day.
Each alerted idea is tracked automatically. Nothing here places orders, and it is not investment advice.
"""
import csv
import datetime as dt
import html
import io
import json
import logging
import math
import os
import threading
import time
import zipfile

import requests

from stock_scan import UA, daily, write_json

log = logging.getLogger("nifty")
esc = html.escape
BHAV = "https://nsearchives.nseindia.com/content/fo/BhavCopy_NSE_FO_0_0_0_{:%Y%m%d}_F_0000.csv.zip"

CROSS_DAYS = 3       # the MACD cross must be at most this many sessions old
SL_ATR, RR = 1.5, 2.0
HOLD = 10            # sessions, then exit at the close
GAP_ATR = 0.5        # skip when the stock opens further than this past the entry price
MIN_DTE = 20         # days to expiry: HOLD ends well before expiry week (physical settlement)
MIN_VOL, MIN_OI = 100, 100       # contracts traded today, open interest in lots
MAX_AWAY = 0.04      # strike at most 4% from the entry price
RESULT_DAYS = 16     # no idea when results are due in this many days
RATE = 0.065
SPREAD = 0.01        # assumed cost on each side of an option trade
COST = 60            # brokerage + taxes per trade, Rs
BACKTEST = {"CE": "1,470 trades in about 5 years, 34% won, average -1.3% per option",
            "PE": "509 trades in about 5 years, 26% won, average -16.4% per option"}


# ------------------------------------------------------------ indicators and option maths
def ema(x, n):
    out, k, e = [], 2 / (n + 1), x[0]
    for v in x:
        e = v * k + e * (1 - k)
        out.append(e)
    return out


def macd(c):
    """(MACD line, signal line) 12/26/9"""
    line = [p - q for p, q in zip(ema(c, 12), ema(c, 26))]
    return line, ema(line, 9)


def atr14(b):
    a = sum(x["h"] - x["l"] for x in b[:14]) / 14
    for p, x in zip(b[13:], b[14:]):
        a = (a * 13 + max(x["h"], p["c"]) - min(x["l"], p["c"])) / 14
    return a


def norm(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def price(spot, strike, days, iv, side):
    """Black-Scholes option price."""
    t = max(days, 0.01) / 365
    d1 = (math.log(spot / strike) + (RATE + iv * iv / 2) * t) / (iv * math.sqrt(t))
    d2 = d1 - iv * math.sqrt(t)
    k = strike * math.exp(-RATE * t)
    return spot * norm(d1) - k * norm(d2) if side == "CE" else k * norm(-d2) - spot * norm(-d1)


def implied_vol(prem, spot, strike, days, side):
    """IV that matches the real premium, or None when no sensible value does."""
    lo, hi = 0.08, 1.5
    if not price(spot, strike, days, lo, side) < prem < price(spot, strike, days, hi, side):
        return None
    for _ in range(50):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if price(spot, strike, days, mid, side) < prem else (lo, mid)
    return (lo + hi) / 2


def signal(b, vol_min=1.5, pe=False):
    """Daily setup on the last candle, or None. All three must agree: 50-day average, fresh MACD cross, volume."""
    if len(b) < 120:
        return None
    c = [x["c"] for x in b]
    s50, s50_old = sum(c[-50:]) / 50, sum(c[-55:-5]) / 50
    line, sig = macd(c)
    h = [p - q for p, q in zip(line, sig)]
    avg = sum(x["v"] for x in b[-21:-1]) / 20
    x = b[-1]
    if not avg or x["v"] < vol_min * avg:
        return None
    for side, d in (("CE", 1), ("PE", -1)):
        if side == "PE" and not pe:
            continue
        n = len(h)
        cross = any(h[j] * d > 0 >= h[j - 1] * d for j in range(n - CROSS_DAYS, n))
        if ((c[-1] - s50) * d > 0 and (s50 - s50_old) * d > 0 and h[-1] * d > 0 and (h[-1] - h[-2]) * d > 0
                and cross and (c[-1] - x["o"]) * d > 0):
            a, entry = atr14(b), x["h"] if d == 1 else x["l"]
            return {"side": side, "date": x["t"].isoformat(), "close": c[-1], "s50": s50, "macd": line[-1],
                    "macd_sig": sig[-1], "vol": x["v"] / avg, "atr": a, "entry": entry,
                    "limit": entry + d * GAP_ATR * a, "sl": entry - d * SL_ATR * a, "tgt": entry + d * SL_ATR * RR * a}
    return None


# ------------------------------------------------------------ NSE data
def parse_bhav(data):
    """NSE F&O end-of-day zip -> {symbol: [stock option rows]}"""
    out = {}
    with zipfile.ZipFile(io.BytesIO(data)) as z, z.open(z.namelist()[0]) as f:
        for r in csv.DictReader(io.TextIOWrapper(f, "utf-8-sig")):
            if r.get("FinInstrmTp") != "STO":
                continue
            try:
                lot = int(float(r["NewBrdLotQty"]))
                out.setdefault(r["TckrSymb"], []).append({
                    "expiry": dt.date.fromisoformat(r["XpryDt"]), "strike": float(r["StrkPric"]), "side": r["OptnTp"],
                    "close": float(r["ClsPric"] or 0), "spot": float(r["UndrlygPric"] or 0), "lot": lot,
                    "oi": float(r["OpnIntrst"] or 0) / lot, "vol": float(r["TtlTradgVol"] or 0)})
            except (ValueError, KeyError, ZeroDivisionError):
                continue
    return out


def fetch_bhav(day):
    """That day's F&O file, or None when NSE hasn't published it yet."""
    r = requests.get(BHAV.format(day), headers=UA, timeout=60)
    if not r.ok or r.content[:2] != b"PK":
        return None
    out = parse_bhav(r.content)
    return out if len(out) >= 100 else None


def results_due(nse):
    """symbol -> next results date from NSE's calendar, or None when it can't be checked."""
    rows = nse.get("/api/event-calendar", {"index": "equities"}) if nse else None
    if not isinstance(rows, list) or not rows:
        return None
    out = {}
    for r in rows:
        if "result" in f"{r.get('purpose')} {r.get('bm_desc')}".lower():
            try:
                d = dt.datetime.strptime(r["date"], "%d-%b-%Y").date()
            except (KeyError, ValueError, TypeError):
                continue
            out[r.get("symbol")] = min(d, out.get(r.get("symbol"), d))
    return out


def pick_option(rows, s, max_risk):
    """(option plan, None) or (None, reason). Nearest liquid strike, in the first expiry with enough time left."""
    day, side = dt.date.fromisoformat(s["date"]), s["side"]
    rows = [r for r in rows if r["side"] == side]
    exps = sorted({r["expiry"] for r in rows if (r["expiry"] - day).days >= MIN_DTE})
    if not exps:
        return None, "no suitable expiry"
    rows = [r for r in rows if r["expiry"] == exps[0] and r["close"] >= 1 and r["vol"] >= MIN_VOL and r["oi"] >= MIN_OI
            and abs(r["strike"] / s["entry"] - 1) <= MAX_AWAY]
    if not rows:
        return None, "option not traded enough"
    if abs(rows[0]["spot"] / s["close"] - 1) > 0.02:
        return None, "stock prices don't match"         # split or bad data: strikes would be wrong
    r = min(rows, key=lambda r: (abs(r["strike"] - s["entry"]), -r["vol"]))
    dte = (r["expiry"] - day).days
    iv = implied_vol(r["close"], r["spot"], r["strike"], dte, side)
    if not iv:
        return None, "option price looks wrong"
    at = lambda spot, days: price(spot, r["strike"], dte - days, iv, side)
    prem, p_sl, p_tgt = at(s["entry"], 1), at(s["sl"], 4), at(s["tgt"], 4)      # SL / target about 3 days after entry
    risk = (prem * (1 + SPREAD) - p_sl * (1 - SPREAD)) * r["lot"] + COST
    if risk > max_risk:
        return None, "risk above OPT_MAX_RISK"
    return {"strike": r["strike"], "expiry": r["expiry"].isoformat(), "lot": r["lot"], "last": r["close"], "iv": iv,
            "oi": r["oi"], "opt_vol": r["vol"], "prem": prem, "prem_sl": p_sl, "prem_tgt": p_tgt, "cost": prem * r["lot"],
            "risk": risk, "reward": (p_tgt * (1 - SPREAD) - prem * (1 + SPREAD)) * r["lot"] - COST}, None


# ------------------------------------------------------------ tracking
def follow(x, b):
    """Move one tracked idea forward using the daily candles after x['seen'] (the stop counts first if both are hit)."""
    d = 1 if x["side"] == "CE" else -1
    ref = next((k for k in b if k["t"].isoformat() == x["date"]), None)
    if ref is None or abs(ref["c"] / x["close"] - 1) > 0.01:
        # split / bonus / demerger: Yahoo rescaled its prices, so the saved levels no longer fit
        x.update(status="void", why="Stock price was adjusted or is missing")
        return
    for k in [k for k in b if k["t"].isoformat() > x["seen"]]:
        day = k["t"].isoformat()
        if x["status"] == "waiting":
            reach = k["h"] if d == 1 else k["l"]
            if (k["o"] - x["limit"]) * d > 0 or (reach - x["entry"]) * d < 0:
                x.update(status="skipped", seen=day, why="Opened too far past the entry price"
                         if (k["o"] - x["limit"]) * d > 0 else "Entry price not reached")
                return
            x.update(status="open", in_date=day, held=0, px_in=k["o"] if (k["o"] - x["entry"]) * d > 0 else x["entry"])
        x["held"] += 1
        x["seen"], x["last_px"] = day, k["c"]
        adverse, good = (k["l"], k["h"]) if d == 1 else (k["h"], k["l"])
        gap = day != x["in_date"]                       # on the entry day the open came before the entry
        out = why = None
        if (adverse - x["sl"]) * d <= 0:
            out, why = (min(x["sl"], k["o"]) if d == 1 else max(x["sl"], k["o"])) if gap else x["sl"], "Stoploss hit"
        elif (good - x["tgt"]) * d >= 0:
            out, why = x["tgt"], "Target hit"
        elif x["held"] >= HOLD:
            out, why = k["c"], f"Exit after {HOLD} sessions"
        if out is not None:
            x.update(status="closed", px_out=out, out_date=day, why=why, pnl=option_pnl(x, out, day))
            return


def option_pnl(x, spot, day):
    """Estimated Rs for 1 lot: includes time decay, spread and charges, but assumes IV doesn't change."""
    exp, d0, d1 = (dt.date.fromisoformat(v) for v in (x["expiry"], x["in_date"], day))
    p0 = price(x["px_in"], x["strike"], (exp - d0).days, x["iv"], x["side"]) * (1 + SPREAD)
    p1 = price(spot, x["strike"], (exp - d1).days - 0.5, x["iv"], x["side"]) * (1 - SPREAD)
    return (p1 - p0) * x["lot"] - COST


NOTE = ("<i>PAPER TEST ONLY, not advice. These rules lost money in the backtest. Premiums are estimates, so check the live "
        "price and spread. Exit well before expiry: stock options are settled in shares.</i>")


def idea_id(x):
    return x.get("id") or f"{x['sym']}-{x['date']}"


class OptionScanner:
    def __init__(self, data_dir, nse=None, news=None, pe=False, max_risk=10000, vol_min=1.5, top=3):
        self.path = os.path.join(data_dir, "stock_options.json")
        self.nse, self.news = nse, news                 # news(symbol, company) -> (score, headlines) or None
        self.pe, self.max_risk, self.vol_min, self.top = pe, max_risk, vol_min, top
        self.busy, self.lock = threading.Lock(), threading.RLock()
        self.state = {"date": None, "ideas": [], "skipped": {}, "results_ok": True, "checked": 0, "log": [], "sent": None}
        try:
            with open(self.path, encoding="utf-8") as f:
                self.state.update(json.load(f))
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as e:
            bad = f"{self.path}.bad-{int(time.time())}"
            try:
                os.replace(self.path, bad)              # keep the tracked results, never overwrite them
            except OSError:
                pass
            log.error("option ideas file damaged (%s) - kept as %s", e, bad)

    def scan(self, names=None, pause=0.25):
        """Check every F&O stock. False = data isn't ready, try again later. names: symbol -> company."""
        if not self.busy.acquire(blocking=False):
            return False
        try:
            names = names or {}
            idx = daily("^NSEI")
            day = idx[-1]["t"] if idx else None
            if not day:
                return False
            if self.state["date"] == day.isoformat():
                return True
            chain = fetch_bhav(day)
            if not chain:
                log.info("option scan: NSE F&O file for %s isn't ready", day)
                return False
            due = results_due(self.nse)
            with self.lock:
                tracked = [dict(x) for x in self.state["log"]]
            active = {x["sym"] for x in tracked if x["status"] in ("waiting", "open")}
            found, skipped, checked = [], {}, 0

            def skip(sym, why):
                skipped.setdefault(why, []).append(sym)

            for sym in sorted(set(chain) | active):
                b = None
                for attempt in range(2):
                    try:
                        b = daily(sym + ".NS")
                        break
                    except Exception as e:  # noqa
                        log.debug("option scan %s: %s", sym, e)
                        time.sleep(2 * (1 - attempt))
                time.sleep(pause)
                if not b or b[-1]["t"] != day:
                    continue                            # no price for this day
                checked += 1
                for x in tracked:
                    if x["sym"] == sym and x["status"] in ("waiting", "open"):
                        follow(x, b)
                if sym not in chain or any(x["sym"] == sym and x["status"] in ("waiting", "open") for x in tracked):
                    continue                            # one idea per stock at a time
                s = signal(b, self.vol_min, self.pe)
                if not s:
                    continue
                r_day = (due or {}).get(sym)
                if r_day and 0 <= (r_day - day).days <= RESULT_DAYS:
                    skip(sym, "results due soon")
                    continue
                opt, why = pick_option(chain[sym], s, self.max_risk)
                if not opt:
                    skip(sym, why)
                    continue
                found.append(dict(s, **opt, sym=sym, name=names.get(sym, sym)))
            if checked < 0.7 * len(chain):              # Yahoo problem: change nothing
                log.warning("option scan incomplete: %d of %d", checked, len(chain))
                return False
            found.sort(key=lambda x: -x["vol"])
            ideas = []
            for x in found:
                if len(ideas) >= self.top:
                    skip(x["sym"], f"more than {self.top} matches")
                    continue
                n = self.check_news(x["sym"], x["name"])
                if n and n[0] * (1 if x["side"] == "CE" else -1) <= -2:
                    skip(x["sym"], "news points the other way")
                    continue
                ideas.append(dict(x, news=None if n is None else {"score": n[0], "items": n[1][:2]}))
            with self.lock:
                done = {idea_id(x): x for x in self.state["log"] if x.get("manual")}
                tracked = [done.get(idea_id(x), x) for x in tracked]
                self.state.update(date=day.isoformat(), ideas=ideas, skipped=skipped, checked=checked,
                                  results_ok=due is not None, log=tracked)
                write_json(self.path, self.state)
            return True
        except Exception as e:  # noqa
            log.warning("option scan failed: %s", e)
            return False
        finally:
            self.busy.release()

    def check_news(self, sym, name):
        try:
            return self.news(sym, name) if self.news else None
        except Exception as e:  # noqa
            log.warning("news %s: %s", sym, e)
            return None

    # ---- messages
    def idea_text(self, x):
        up = x["side"] == "CE"
        day = dt.date.fromisoformat(x["expiry"])
        out = [f"{'🟢' if up else '🔴'} <b>{esc(x['sym'])} {x['strike']:g} {x['side']}</b>  {day:%d %b %Y}  (lot {x['lot']})",
               f"Buy only if the stock trades {'above' if up else 'below'} <b>₹{x['entry']:,.2f}</b>. Skip if it opens "
               f"{'above' if up else 'below'} ₹{x['limit']:,.2f}",
               f"Stock: SL <b>₹{x['sl']:,.2f}</b> | Target <b>₹{x['tgt']:,.2f}</b> | exit after {HOLD} sessions",
               f"Option (estimates): entry ₹{x['prem']:,.1f} | SL ₹{x['prem_sl']:,.1f} | target ₹{x['prem_tgt']:,.1f}",
               f"1 lot costs about ₹{x['cost']:,.0f} | loss at SL about ₹{x['risk']:,.0f} (a gap can lose more, up to the "
               f"full cost) | gain at target about ₹{x['reward']:,.0f}",
               f"50-day avg ₹{x['s50']:,.2f} ({'above' if up else 'below'}, {'rising' if up else 'falling'}) | daily MACD "
               f"{x['macd']:.2f} vs signal {x['macd_sig']:.2f} (fresh {'bullish' if up else 'bearish'} cross) | "
               f"volume {x['vol']:.1f}x average",
               f"Option close ₹{x['last']:,.2f} | {x['opt_vol']:,.0f} contracts traded | open interest {x['oi']:,.0f} lots | "
               f"IV {x['iv'] * 100:.0f}%"]
        n = x["news"]
        if n is None:
            out.append("📰 ⚠️ News could not be checked. Check it yourself")
        elif not n["items"]:
            out.append("📰 No recent news found")
        else:
            mood = "positive" if n["score"] >= 2 else "negative" if n["score"] <= -2 else "mixed or neutral"
            out.append(f"📰 News: {mood} (rough headline check)")
            out += [f"• {esc(t[:110])}" for t in n["items"]]
        return "\n".join(out)

    def message(self):
        with self.lock:
            s = json.loads(json.dumps(self.state))
        if not s["date"]:
            return "Option scan is running, try again in about 5 minutes." if self.busy.locked() else \
                "No option scan yet. It runs in the evening, after NSE publishes its F&O file."
        out = [f"🎯 <b>Stock option ideas: PAPER TEST</b>\nBased on {s['date']} closing prices, for the next trading day only"]
        out += [self.idea_text(x) for x in s["ideas"]]
        if not s["ideas"]:
            out.append(f"No stock passed every check ({s['checked']} checked).")
        if s["skipped"]:
            out.append("Skipped: " + "; ".join(f"{esc(k)}: {esc(', '.join(v[:5]))}{' and more' if len(v) > 5 else ''}"
                                               for k, v in s["skipped"].items()))
        if s["ideas"]:
            out.append("📅 No results date announced in the next 16 days for these stocks. Companies can still announce one, "
                       "so check again before entry." if s["results_ok"] else
                       "⚠️ Results dates could not be checked. Check them before any trade.")
            out += [f"Backtest {k} (estimated option prices): {BACKTEST[k]}" for k in sorted({x["side"] for x in s["ideas"]})]
        return "\n\n".join(out + ["Results so far: /optresults", NOTE])

    def manual(self, iid, price_fn):
        """Sell an open idea at the stock's latest price, or cancel one waiting for entry.
        Returns the Telegram text, or None when there's nothing to do."""
        with self.lock:
            x = next((y for y in self.state["log"] if idea_id(y) == iid), None)
            status = x and x["status"]
        if status not in ("open", "waiting"):
            return None
        spot = price_fn(x["sym"]) if status == "open" else None     # may raise: then nothing changes
        today = dt.datetime.now(dt.timezone(dt.timedelta(hours=5, minutes=30))).date().isoformat()
        with self.lock:
            if x["status"] != status:
                return None                         # changed meanwhile
            label = f"{esc(x['sym'])} {x['strike']:g} {x['side']}"
            if status == "waiting":
                x.update(status="skipped", why="Cancelled manually", manual=True)
                msg = f"🗑 <b>Option idea cancelled</b>: {label} (paper)"
            else:
                day = max(today, x["in_date"])
                x.update(status="closed", px_out=spot, out_date=day, why="Sold manually", manual=True,
                         pnl=option_pnl(x, spot, day))
                msg = (f"📝 <b>Option idea sold manually</b>: {label} at stock price ₹{spot:,.2f}\n"
                       f"P&amp;L about <b>₹{x['pnl']:+,.0f}</b> for 1 lot (paper, estimated)")
            write_json(self.path, self.state)
        return msg

    def stats(self):
        with self.lock:
            rows = [dict(x, id=idea_id(x)) for x in self.state["log"]]
        done = [x for x in rows if x["status"] == "closed"]
        for x in rows:
            if x["status"] == "open":
                x["pnl"] = option_pnl(x, x["last_px"], x["seen"])
        wins = [x for x in done if x["pnl"] > 0]
        return {"n": len(done), "wins": len(wins), "win_pct": 100 * len(wins) / len(done) if done else None,
                "pnl": sum(x["pnl"] for x in done), "open": [x for x in rows if x["status"] == "open"],
                "waiting": [x for x in rows if x["status"] == "waiting"],
                "recent": sorted(done, key=lambda x: x["out_date"], reverse=True)[:8],
                "skipped": sum(1 for x in rows if x["status"] == "skipped"),
                "void": sum(1 for x in rows if x["status"] == "void")}

    def results_message(self):
        t = self.stats()
        label = lambda x: f"{esc(x['sym'])} {x['strike']:g} {x['side']}"
        out = ["🎯 <b>Stock option paper results</b> (1 lot each, estimated)",
               f"Closed: {t['n']} | wins: {'-' if t['win_pct'] is None else format(t['win_pct'], '.0f') + '%'} | "
               f"total ₹{t['pnl']:+,.0f}",
               f"Open: {len(t['open'])} | waiting for entry: {len(t['waiting'])} | not entered: {t['skipped']}"
               + (f" | cancelled, price adjusted: {t['void']}" if t["void"] else "")]
        out += [f"📌 {label(x)}: ₹{x['pnl']:+,.0f} so far" for x in t["open"][:10]]
        out += [f"{'✅' if x['pnl'] > 0 else '❌'} {x['out_date']} {label(x)}: ₹{x['pnl']:+,.0f} ({esc(x['why'])})"
                for x in t["recent"]]
        if t["n"] < 30:
            out.append("Fewer than 30 closed trades is too few to judge.")
        return "\n".join(out + ["<i>Includes time decay, spread and charges, but assumes IV doesn't change. "
                                "Updated once a day.</i>"])

    def view(self):
        with self.lock:
            s = json.loads(json.dumps(self.state))
        return {"on": True, "date": s["date"], "busy": self.busy.locked(), "ideas": s["ideas"], "skipped": s["skipped"],
                "checked": s["checked"], "results_ok": s["results_ok"], "backtest": BACKTEST, "hold": HOLD, "stats": self.stats()}

    def alert(self):
        """Message for a new scan (once). Only alerted ideas are tracked."""
        with self.lock:
            s = self.state
            if not s["date"] or s["sent"] == s["date"]:
                return None
            s["log"] = s["log"] + [dict({k: v for k, v in x.items() if k != "news"}, status="waiting", seen=x["date"],
                                        id=f"{x['sym']}-{x['date']}")
                                   for x in s["ideas"]]
            s["sent"] = s["date"]
            write_json(self.path, s)
            # no idea today: no message (/options still shows the result)
            return self.message() if s["ideas"] else None

    def loop(self, send, at, now_fn, names_fn, paused=lambda: False):
        """Scan at startup, then every evening. Retries every 20 minutes until NSE's file is ready."""
        next_try, retry = 0, True
        while True:
            n = now_fn()
            market = n.weekday() < 5 and dt.time(9) <= n.time() < dt.time(15, 45)
            due = n.weekday() < 5 and n.time() >= at and self.state["date"] != n.date().isoformat()
            # after a failed evening or a restart, catch up at any time, but not in market hours (the plan would be late)
            if not market and (due or retry) and time.time() >= next_try:
                next_try = time.time() + 1200
                try:
                    retry = not self.scan(names_fn())
                    n = now_fn()
                    # while paused the day's ideas are neither sent nor tracked
                    if not retry and not paused() and not (n.weekday() < 5 and dt.time(9) <= n.time() < dt.time(15, 45)):
                        msg = self.alert()
                        if msg:
                            send(msg)
                except Exception as e:  # noqa
                    retry = True
                    log.warning("option loop: %s", e)
            time.sleep(30)
