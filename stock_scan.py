"""Long-term chart-pattern screener: NIFTY 200 + defence stocks, finished DAILY candles only.

It lists stocks whose daily chart matches fixed rules, as ideas to research. It knows nothing about
company results, valuation or your finances, and it is not investment advice.
"""
import csv
import datetime as dt
import html
import io
import json
import logging
import os
import threading
import time
from urllib.parse import quote

import requests

log = logging.getLogger("nifty")
HERE = os.path.dirname(os.path.abspath(__file__))
UA = {"User-Agent": "Mozilla/5.0"}
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
HOSTS = ("https://nsearchives.nseindia.com/content/indices/", "https://www.niftyindices.com/IndexConstituent/")
LISTS = {"nifty200": ("ind_nifty200list.csv", 150), "defence": ("ind_niftyindiadefence_list.csv", 10)}
# listed defence names outside the NIFTY India Defence index (change with DEFENCE_EXTRA)
DEFENCE_EXTRA = "AVANTEL,CYIENTDLM,DCXINDIA,IDEAFORGE,KRISHNADEF,NIBE,PREMEXPLN,ROSSTECH"

FRESH = 5            # the breakout must be at most this many sessions old
MAX_EXT = 0.08       # skip when price is already this far above the breakout level
MIN_SCORE = 4        # trend score needed, out of 6
PIV = 10             # swing strength


# ------------------------------------------------------------ data
def parse_list(text):
    return {r["Symbol"].strip(): r["Company Name"].strip()
            for r in csv.DictReader(io.StringIO(text.lstrip("﻿"))) if r.get("Symbol") and r.get("Company Name")}


def load_lists(data_dir):
    """Official NSE lists -> last saved copy -> copy shipped with the bot."""
    cache = os.path.join(data_dir, "stock_lists_cache.json")
    out = {}
    for path in (os.path.join(HERE, "stock_lists.json"), cache):
        try:
            with open(path, encoding="utf-8") as f:
                out.update(json.load(f))
        except (OSError, ValueError):
            pass
    for key, (fname, least) in LISTS.items():
        for host in HOSTS:
            try:
                r = requests.get(host + fname, headers=UA, timeout=20)
                rows = parse_list(r.text) if r.ok else {}
                if len(rows) >= least:               # ignore block pages and half files
                    out[key] = rows
                    break
            except (requests.RequestException, csv.Error) as e:
                log.debug("stock list %s: %s", fname, e)
    write_json(cache, out)
    return {k: dict(out.get(k) or {}) for k in LISTS}


def write_json(path, obj):
    try:
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False)
        os.replace(path + ".tmp", path)
    except OSError as e:
        log.error("could not save %s: %s", path, e)


def daily(ticker, rng="2y", now=None):
    """Finished daily candles from Yahoo (adjusted for splits)."""
    now = now or dt.datetime.now(IST).replace(tzinfo=None)
    r = requests.get("https://query1.finance.yahoo.com/v8/finance/chart/" + quote(ticker, safe=""),
                     params={"range": rng, "interval": "1d"}, headers=UA, timeout=20)
    r.raise_for_status()
    d = (r.json()["chart"]["result"] or [{}])[0]
    q, out, meta = d["indicators"]["quote"][0], {}, d.get("meta") or {}
    # for hours after the close Yahoo leaves today's candle empty, but "meta" already has the final price
    mt = meta.get("regularMarketTime")
    mt = dt.datetime.fromtimestamp(mt, IST) if mt else None
    for k, ts in enumerate(d.get("timestamp") or []):
        v = [q[x][k] for x in ("open", "high", "low", "close")]
        day = dt.datetime.fromtimestamp(ts, IST).date()
        if None in v and mt and mt.date() == day and mt.time() >= dt.time(15, 25):
            px = meta.get("regularMarketPrice")
            hi, lo = meta.get("regularMarketDayHigh"), meta.get("regularMarketDayLow")
            if px and hi and lo:
                op = v[0] or (out[max(out)]["c"] if out else px)
                v = [min(max(op, lo), hi), hi, lo, px]
        if None in v or (day == now.date() and now.time() < dt.time(15, 45)):
            continue
        out[day] = {"t": day, "o": v[0], "h": v[1], "l": v[2], "c": v[3], "v": q["volume"][k] or 0}
    return [out[k] for k in sorted(out)]


# ------------------------------------------------------------ patterns
def sma(x, n, end=None):
    end = len(x) if end is None else end
    return sum(x[end - n:end]) / n if end >= n else None


def pivots(b, key, upto):
    """Swing points confirmed before index `upto`."""
    out = []
    for i in range(PIV, upto - PIV):
        win = [b[j][key] for j in range(i - PIV, i + PIV + 1) if j != i]
        if (b[i][key] > max(win)) if key == "h" else (b[i][key] < min(win)):
            out.append(i)
    return out


def patterns(b):
    """[(name, breakout level)] that broke out in the last FRESH sessions. Shapes use only older candles."""
    n = len(b)
    end = n - FRESH                                  # the shape must be complete before the breakout
    price = b[-1]["c"]
    if end < 252:
        return []
    out = []

    def hit(name, level):
        # below the level when the shape completed, above it now, and not far above it
        if b[end - 1]["c"] <= level < price <= level * (1 + MAX_EXT):
            out.append((name, level))

    hit("52-week high breakout", max(x["h"] for x in b[end - 252:end]))

    for w, width in ((120, 0.20), (80, 0.16), (50, 0.12)):        # the longest base wins
        win = b[end - w:end]
        hi, lo = max(x["h"] for x in win), min(x["l"] for x in win)
        if hi / lo - 1 <= width:
            hit(f"Flat base breakout ({w} days)", hi)
            break

    s0 = end - 250
    highs = [i for i in pivots(b, "h", end) if i >= s0]
    lows = [i for i in pivots(b, "l", end) if i >= s0]

    for a in highs:                                  # cup: rounded fall and recovery to the old high
        rim, span = b[a]["h"], end - a
        if span < 60:
            continue
        low_i = min(range(a, end), key=lambda k: b[k]["l"])
        low = b[low_i]["l"]
        depth = 1 - low / rim
        right = max(x["h"] for x in b[low_i:end])
        in_base = sum(1 for x in b[a:end] if x["c"] < low + (rim - low) / 3)
        if (0.12 <= depth <= 0.35 and 0.25 <= (low_i - a) / span <= 0.75 and 0.95 * rim <= right <= 1.02 * rim
                and in_base >= 0.2 * span):
            hit("Cup breakout", max(rim, right))
            break

    if len(lows) >= 2:                               # double bottom: the last two swing lows
        i, j = lows[-2], lows[-1]
        neck = max(x["h"] for x in b[i:j + 1])
        base = min(b[i]["l"], b[j]["l"])
        if (20 <= j - i <= 130 and abs(b[i]["l"] / b[j]["l"] - 1) <= 0.03 and neck >= base * 1.10
                and min(x["c"] for x in b[j:end]) >= base):
            hit("Double bottom breakout", neck)

    rh, rl = [i for i in highs if i >= end - 130], [i for i in lows if i >= end - 130]
    if len(rh) >= 2 and len(rl) >= 2:                # ascending triangle: flat highs, rising lows
        tops = [b[i]["h"] for i in rh[-2:]]
        if max(tops) / min(tops) - 1 <= 0.02 and b[rl[-1]]["l"] >= b[rl[-2]]["l"] * 1.02:
            hit("Ascending triangle breakout", max(tops))

    best = None                                      # falling trendline, oldest start that no close has crossed
    for x in range(len(highs) - 1):
        for y in range(len(highs) - 1, x, -1):
            i, j = highs[x], highs[y]
            if b[j]["h"] >= b[i]["h"] or j - i < 30 or end - i < 60:
                continue
            sl = (b[j]["h"] - b[i]["h"]) / (j - i)
            if all(b[k]["c"] <= (b[i]["h"] + sl * (k - i)) * 1.005 for k in range(i, end)):
                best = b[i]["h"] + sl * (n - 1 - i)
                break
        if best:
            break
    if best:
        hit("Falling trendline breakout", best)
    return out


def check(b, idx=None):
    """Trend score (0-6), patterns and key levels for one stock. idx = NIFTY candles for relative strength."""
    if len(b) < 260:
        return None
    c = [x["c"] for x in b]
    price, s50, s200, s200_old = c[-1], sma(c, 50), sma(c, 200), sma(c, 200, len(c) - 20)
    hi52 = max(x["h"] for x in b[-252:])
    rs = None
    if idx:
        by = {x["t"]: x["c"] for x in idx}
        d0, d1 = b[-126]["t"], b[-1]["t"]
        if d0 in by and d1 in by:
            rs = (price / c[-126] - by[d1] / by[d0]) * 100
    avg_v = sum(x["v"] for x in b[-50 - FRESH:-FRESH]) / 50
    vol = max(x["v"] for x in b[-FRESH:] if x["c"] >= x["o"]) / avg_v \
        if avg_v and any(x["c"] >= x["o"] for x in b[-FRESH:]) else 0
    tests = {"above 200-day avg": price > s200, "50-day above 200-day avg": s50 > s200,
             "200-day avg rising": s200 > s200_old, "within 25% of 52-week high": price >= hi52 * 0.75,
             "stronger than NIFTY (6 months)": rs is not None and rs > 0, "high volume": vol >= 1.5}
    pats = patterns(b)
    return {"price": price, "date": b[-1]["t"].isoformat(), "score": sum(tests.values()), "patterns": pats,
            "level": max(p[1] for p in pats) if pats else None, "support": min(x["l"] for x in b[-20:]),
            "s50": s50, "s200": s200, "hi52": hi52, "rs": rs, "vol": vol,
            "yes": [k for k, v in tests.items() if v], "no": [k for k, v in tests.items() if not v],
            "pick": bool(pats) and sum(tests.values()) >= MIN_SCORE}


# ------------------------------------------------------------ scanner + messages
NOTE = "<i>Chart screen only, not advice. Check results, debt and valuation before investing.</i>"
esc = html.escape


class StockScanner:
    def __init__(self, data_dir, extra=DEFENCE_EXTRA, top=10):
        self.dir, self.top = data_dir, top
        self.extra = [x.strip().upper() for x in extra.split(",") if x.strip()]
        self.path = os.path.join(data_dir, "stock_scan.json")
        self.busy = threading.Lock()
        self.state = {"date": None, "rows": {}, "sent": {}, "sent_date": None, "failed": []}
        try:
            with open(self.path, encoding="utf-8") as f:
                self.state.update(json.load(f))
        except (OSError, ValueError):
            pass

    def scan(self, pause=0.25):
        """Scan every stock. Returns False if one is already running or the data is not good enough."""
        if not self.busy.acquire(blocking=False):
            return False
        try:
            lists = load_lists(self.dir)
            names = dict(lists["nifty200"])
            names.update(lists["defence"])
            defence = set(lists["defence"]) | set(self.extra)
            for x in self.extra:
                names.setdefault(x, x)
            idx = daily("^NSEI")
            if not idx or not names:
                return False
            rows, failed = {}, []
            for sym, name in names.items():
                for attempt in range(2):
                    try:
                        b = daily(sym + ".NS")
                        # an old price (suspended stock, Yahoo gap) must not look like a fresh breakout
                        r = check(b, idx) if b and b[-1]["t"] == idx[-1]["t"] else None
                        if r:
                            rows[sym] = dict(r, name=name, defence=sym in defence, n200=sym in lists["nifty200"])
                        else:
                            failed.append(sym)       # new listing (under about 1 year) or no recent price
                        break
                    except Exception as e:  # noqa
                        if attempt:
                            failed.append(sym)
                            log.warning("stock %s: %s", sym, e)
                        else:
                            time.sleep(2)
                time.sleep(pause)
            if len(rows) < 0.7 * len(names):         # Yahoo problem: keep the previous scan
                log.warning("stock scan incomplete: %d of %d", len(rows), len(names))
                return False
            self.state = dict(self.state, date=idx[-1]["t"].isoformat(), rows=rows, failed=failed)
            write_json(self.path, self.state)
            return True
        except Exception as e:  # noqa
            log.warning("stock scan failed: %s", e)
            return False
        finally:
            self.busy.release()

    def picks(self, defence=False):
        rows = [(s, r) for s, r in self.state["rows"].items() if r["pick"] and (r["defence"] if defence else r["n200"])]
        return sorted(rows, key=lambda x: (-x[1]["score"], -len(x[1]["patterns"]), -(x[1]["rs"] or 0)))

    @staticmethod
    def line(sym, r):
        pats = " + ".join(p[0] for p in r["patterns"])
        rs = "" if r["rs"] is None else f" | vs NIFTY 6m {r['rs']:+.0f}%"
        return (f"📈 <b>{esc(sym)}</b> ₹{r['price']:,.2f}{' 🛡' if r['defence'] else ''}\n{esc(pats)}\n"
                f"Breakout level ₹{r['level']:,.2f} | 20-day low ₹{r['support']:,.2f}\nTrend {r['score']}/6{rs}")

    def none_yet(self):
        return "Stock scan is still running, try again in about 5 minutes." if self.busy.locked() else \
            "No stock scan yet. It runs when the bot starts and after the market closes."

    def stocks_msg(self):
        if not self.state["rows"]:
            return self.none_yet()
        p = self.picks()
        body = [self.line(s, r) for s, r in p[:self.top]] or ["No NIFTY 200 stock matches the rules right now."]
        head = f"🔎 <b>NIFTY 200 long-term chart setups</b> ({self.state['date']})\n{len(p)} match, showing {min(len(p), self.top)}"
        return "\n\n".join([head] + body + ["Details and chart: /stock SYMBOL", NOTE])

    def defence_msg(self):
        """Every defence stock, so nothing is hidden when there is no breakout."""
        if not self.state["rows"]:
            return self.none_yet()
        rows = sorted(((s, r) for s, r in self.state["rows"].items() if r["defence"]),
                      key=lambda x: (not x[1]["pick"], -x[1]["score"], -(x[1]["rs"] or 0)))
        out = [f"🛡 <b>Defence stocks: long-term charts</b> ({self.state['date']})"]
        for s, r in rows:
            what = " + ".join(p[0] for p in r["patterns"]) or \
                ("uptrend, no fresh breakout" if r["score"] >= MIN_SCORE else "weak or mixed trend")
            out.append(f"{'📈' if r['pick'] else '▫️'} <b>{esc(s)}</b> ₹{r['price']:,.0f}  {r['score']}/6  {esc(what)}")
        missing = [x for x in self.state["failed"] if x in set(self.extra) | self.defence_names()]
        if missing:
            out.append("Not scanned (new listing or no recent data): " + esc(", ".join(missing)))
        return "\n".join(out + ["", "Details and chart: /stock SYMBOL", NOTE])

    def defence_names(self):
        try:
            with open(os.path.join(self.dir, "stock_lists_cache.json"), encoding="utf-8") as f:
                return set(json.load(f).get("defence") or {})
        except (OSError, ValueError):
            return set()

    def stock_msg(self, sym):
        r = self.state["rows"].get(sym)
        if not r:
            return (f"{esc(sym)} is not in the scan. Use the NSE symbol of a NIFTY 200 or defence stock, e.g. /stock HAL"
                    if self.state["rows"] else self.none_yet())
        pats = "\n".join(f"• {esc(n)} (level ₹{lv:,.2f})" for n, lv in r["patterns"]) or "• No fresh breakout pattern"
        return "\n".join([
            f"{'📈' if r['pick'] else '▫️'} <b>{esc(sym)}</b> {esc(r['name'])}{' 🛡' if r['defence'] else ''}",
            f"₹{r['price']:,.2f} on {r['date']}   Trend {r['score']}/6", pats,
            f"50-day avg ₹{r['s50']:,.2f} | 200-day avg ₹{r['s200']:,.2f}",
            f"52-week high ₹{r['hi52']:,.2f} | 20-day low ₹{r['support']:,.2f}",
            "✅ " + (", ".join(r["yes"]) or "none"), "❌ " + (", ".join(r["no"]) or "none"), NOTE])

    def chart(self, sym):
        """Daily chart PNG: candles, 50/200-day averages, breakout levels, volume."""
        r = self.state["rows"].get(sym)
        if not r:
            return None
        import matplotlib
        matplotlib.use("Agg")
        from matplotlib.figure import Figure         # no pyplot: safe outside the main thread
        b = daily(sym + ".NS")
        c = [x["c"] for x in b]
        show = min(250, len(b))
        off = len(b) - show
        xs, v = range(show), b[off:]
        fig = Figure(figsize=(11, 6.5), facecolor="#0f1218")
        ax, ax2 = fig.subplots(2, 1, sharex=True, gridspec_kw={"height_ratios": [4, 1], "hspace": 0.05})
        col = ["#26a69a" if x["c"] >= x["o"] else "#ef5350" for x in v]
        ax.vlines(xs, [x["l"] for x in v], [x["h"] for x in v], colors=col, lw=0.7)
        ax.bar(xs, [max(abs(x["c"] - x["o"]), x["c"] * 0.0005) for x in v], bottom=[min(x["o"], x["c"]) for x in v],
               color=col, width=0.7)
        for w, cl in ((50, "#00bcd4"), (200, "#ff9800")):
            pts = [(k, sma(c, w, off + k + 1)) for k in xs]
            ax.plot([k for k, y in pts if y], [y for _, y in pts if y], color=cl, lw=1.3, label=f"{w}-day avg")
        for name, lv in r["patterns"]:
            ax.axhline(lv, color="#76ff03", lw=1.2, ls="--", label=f"{name}: {lv:,.0f}")
        ax2.bar(xs, [x["v"] for x in v], color=col, width=0.7)
        ticks = list(xs)[::30]
        ax2.set_xticks(ticks)
        ax2.set_xticklabels([v[k]["t"].strftime("%d %b %y") for k in ticks], fontsize=8)
        ax2.set_yticks([])
        ax2.set_ylabel("Volume", color="#c9ced8", fontsize=8)
        for z in (ax, ax2):
            z.set_facecolor("#0f1218")
            z.tick_params(colors="#c9ced8", labelsize=8)
            z.grid(color="#222833", lw=0.5)
            for sp in z.spines.values():
                sp.set_color("#2a2f3a")
        ax.yaxis.tick_right()
        ax.set_title(f"{sym}  daily  {v[-1]['t']:%d %b %Y}  {c[-1]:,.2f}  Trend {r['score']}/6",
                     color="#ffffff", fontsize=11, loc="left", parse_math=False)
        ax.legend(loc="upper left", fontsize=8, facecolor="#171b23", edgecolor="#2a2f3a", labelcolor="#d0d4dc")
        f = io.BytesIO()
        fig.savefig(f, format="png", dpi=110, facecolor=fig.get_facecolor(), bbox_inches="tight")
        return f.getvalue()

    def alert(self):
        """New setups since the last alert (None when there is nothing new). A setup repeats only after 30 days."""
        st = self.state
        if not st["rows"] or st["sent_date"] == st["date"]:
            return None
        day = dt.date.fromisoformat(st["date"])
        sent = {k: d for k, d in st["sent"].items() if (day - dt.date.fromisoformat(d)).days <= 30}
        new = []
        for s, r in self.picks() + [x for x in self.picks(True) if not x[1]["n200"]]:
            keys = [f"{s}|{p[0].split(' (')[0]}" for p in r["patterns"]]
            if any(k not in sent for k in keys):
                new.append((s, r, keys))
        # defence first, then by score, so a busy day cannot push defence stocks off the list
        new.sort(key=lambda x: (not x[1]["defence"], -x[1]["score"], -(x[1]["rs"] or 0)))
        show = new[:self.top]
        for _, _, keys in show:
            sent.update({k: st["date"] for k in keys})
        st["sent"], st["sent_date"] = sent, st["date"]
        write_json(self.path, st)
        if not show:
            return None
        more = f"\n{len(new) - len(show)} more: /stocks and /defence" if len(new) > len(show) else ""
        return "\n\n".join([f"🔔 <b>New long-term chart setups</b> ({st['date']}), NIFTY 200 + defence 🛡{more}"]
                           + [self.line(s, r) for s, r, _ in show] + ["Details and chart: /stock SYMBOL", NOTE])

    def loop(self, send, at, now_fn):
        """Scan at startup, then after each market close. Retries every 30 minutes if the data isn't ready."""
        last_try = 0
        while True:
            n = now_fn()
            due = n.weekday() < 5 and n.time() >= at and self.state["date"] != n.date().isoformat()
            first = not self.state["rows"]
            if (due or first) and time.time() - last_try >= 1800 and (first or n.hour < 20):
                last_try = time.time()
                if self.scan():
                    # alert only on today's closing prices: no alerts on holidays or after a daytime restart
                    if self.state["date"] == n.date().isoformat() and n.time() >= at:
                        msg = self.alert()
                        if msg:
                            send(msg)
            time.sleep(30)
