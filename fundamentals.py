"""Long-term stock check: company results (Yahoo fundamentals) + 50/100/200-day EMA and 52-week range.

Ideas to research, not advice. Yahoo's numbers can be late or missing; every view says how old they are.
"""
import datetime as dt
import json
import logging
import os
import threading
import time
from urllib.parse import quote

import requests

log = logging.getLogger("nifty")
UA = {"User-Agent": "Mozilla/5.0"}
URL = "https://query1.finance.yahoo.com/ws/fundamentals-timeseries/v1/finance/timeseries/"
TYPES = ("quarterlyNetIncome", "quarterlyTotalRevenue", "annualNetIncome", "annualTotalRevenue",
         "annualStockholdersEquity", "annualTotalDebt", "annualOrdinarySharesNumber", "quarterlyOrdinarySharesNumber")
KEEP_HOURS = 12          # a stock fetched within this many hours is not fetched again
RUN_AT = dt.time(17, 0)  # every day after this time (IST, after the 16:15 price scan) all results are fetched again
OLD_RESULTS = 200        # latest quarter older than this many days = data out of date
FINANCE = ("BANK", "FINANCE", "FINANCIAL", "FINSERV", "CAPITAL", "INSURANCE", "CREDIT", "HOUSING")

# pass marks (change here)
ROE_MIN, DE_MAX, GROWTH_MIN, PE_MAX, NEAR_HIGH, STRETCH = 15, 0.5, 10, 60, 0.75, 0.15
NOTE = "Ideas to research, not advice. Results from Yahoo, can be late or missing. Check the annual report before investing."


def fetch(sym):
    """Raw series {type: [(date, value), ...]} for an NSE symbol."""
    now = int(time.time())
    r = requests.get(URL + quote(sym + ".NS", safe=""), headers=UA, timeout=20,
                     params={"type": ",".join(TYPES), "period1": now - 6 * 365 * 86400, "period2": now})
    r.raise_for_status()
    out, fx = {}, {"INR": 1.0, None: 1.0}
    for x in r.json()["timeseries"]["result"] or []:
        t = (x.get("meta") or {}).get("type", [None])[0]
        rows = []
        for y in x.get(t) or []:
            if not (y and y.get("reportedValue")):
                continue
            cur = y.get("currencyCode")
            if cur not in fx:                        # some companies (INFY, WIT) report in US dollars
                fx[cur] = fx_rate(cur)
            if "Shares" in (t or ""):
                rows.append((y["asOfDate"], y["reportedValue"]["raw"]))
            elif fx[cur]:
                rows.append((y["asOfDate"], y["reportedValue"]["raw"] * fx[cur]))
        if t:
            out[t] = sorted(rows)
    return out


def fx_rate(cur):
    """Rupees per unit of `cur` (latest), or None when unknown."""
    try:
        r = requests.get("https://query1.finance.yahoo.com/v8/finance/chart/" + quote(f"{cur}INR=X", safe=""),
                         params={"range": "5d", "interval": "1d"}, headers=UA, timeout=20)
        r.raise_for_status()
        return float(r.json()["chart"]["result"][0]["meta"]["regularMarketPrice"])
    except Exception as e:  # noqa
        log.info("fx %s: %s", cur, e)
        return None


def cagr(a, b, years):
    if not a or not b or a <= 0 or b <= 0 or years <= 0:
        return None
    return ((b / a) ** (1 / years) - 1) * 100


def summary(raw, today=None):
    """Numbers from the raw series (no price needed). Crore = 1e7."""
    today = today or dt.date.today()
    q, qr = raw.get("quarterlyNetIncome", []), dict(raw.get("quarterlyTotalRevenue", []))
    an, ar = raw.get("annualNetIncome", []), raw.get("annualTotalRevenue", [])
    eq, debt = raw.get("annualStockholdersEquity", []), dict(raw.get("annualTotalDebt", []))
    shares = (raw.get("quarterlyOrdinarySharesNumber") or raw.get("annualOrdinarySharesNumber") or [(None, None)])[-1][1]
    quarters = [{"date": d, "profit": v / 1e7, "sales": (qr.get(d) or 0) / 1e7 or None} for d, v in q[-8:]]
    # same quarter a year earlier (about 365 days back); Yahoo sometimes skips it, then the quarter before is used
    yoy, basis = None, None
    if quarters:
        d1 = dt.date.fromisoformat(quarters[-1]["date"])
        prev = [x for x in quarters if abs((d1 - dt.date.fromisoformat(x["date"])).days - 365) <= 20]
        qoq = [x for x in quarters[:-1] if 70 <= (d1 - dt.date.fromisoformat(x["date"])).days <= 110]
        base, basis = (prev[0], "same quarter last year") if prev else (qoq[-1], "previous quarter") if qoq else (None, None)
        if base and base["profit"]:
            yoy = (quarters[-1]["profit"] - base["profit"]) / abs(base["profit"]) * 100
        else:
            basis = None
    last4 = quarters[-4:]
    consecutive = len(last4) == 4 and all(
        70 <= (dt.date.fromisoformat(y["date"]) - dt.date.fromisoformat(x["date"])).days <= 110 for x, y in zip(last4, last4[1:]))
    ttm = sum(x["profit"] for x in last4) if consecutive else (an[-1][1] / 1e7 if an else None)
    yrs = lambda s: (dt.date.fromisoformat(s[-1][0]) - dt.date.fromisoformat(s[0][0])).days / 365.25 if len(s) >= 2 else 0
    roe = an[-1][1] / eq[-1][1] * 100 if an and eq and eq[-1][1] > 0 else None
    de = debt.get(eq[-1][0]) / eq[-1][1] if eq and eq[-1][1] > 0 and debt.get(eq[-1][0]) is not None else None
    age = (today - dt.date.fromisoformat(quarters[-1]["date"])).days if quarters else None
    return {"quarters": quarters, "q_yoy": yoy, "q_basis": basis, "ttm": ttm, "shares": shares, "roe": roe, "de": de,
            "profit_cagr": cagr(an[0][1], an[-1][1], yrs(an)) if an else None,
            "sales_cagr": cagr(ar[0][1], ar[-1][1], yrs(ar)) if ar else None,
            "years": round(yrs(an)) if an else 0, "pos4": len(last4) == 4 and all(x["profit"] > 0 for x in last4),
            "latest": quarters[-1]["date"] if quarters else None, "age": age,
            "fy": an[-1][0] if an else None}


def ema(x, n):
    if len(x) < n:
        return None
    k, e = 2 / (n + 1), sum(x[:n]) / n
    for v in x[n:]:
        e += k * (v - e)
    return e


def view(sym, name, tech, fund):
    """Checks, score and plain-words verdict for one stock. tech = stock_scan row (price, emas, 52w), fund = summary()."""
    price = tech.get("price")
    e50, e100, e200 = (tech.get(k) for k in ("e50", "e100", "e200"))
    e50, e200 = e50 or tech.get("s50"), e200 or tech.get("s200")     # older scans only have simple averages
    finance = any(w in (name or "").upper() for w in FINANCE)
    pe = price * fund["shares"] / (fund["ttm"] * 1e7) if fund and price and fund.get("shares") and fund.get("ttm") and fund["ttm"] > 0 else None
    checks = []                                      # (label, True/False/None = not known or not used)
    if fund:
        checks += [(f"Return on equity ≥ {ROE_MIN}%", None if fund["roe"] is None else fund["roe"] >= ROE_MIN),
                   (f"Debt ≤ {DE_MAX}× equity", None if finance or fund["de"] is None else fund["de"] <= DE_MAX),
                   (f"Profit growth ≥ {GROWTH_MIN}% a year", None if fund["profit_cagr"] is None else fund["profit_cagr"] >= GROWTH_MIN),
                   (f"Sales growth ≥ {GROWTH_MIN}% a year", None if fund["sales_cagr"] is None else fund["sales_cagr"] >= GROWTH_MIN),
                   (f"Latest quarter profit up vs {fund.get('q_basis') or 'last year'}", None if fund["q_yoy"] is None else fund["q_yoy"] > 0),
                   ("Profit in each of the last 4 quarters", fund["pos4"] if len(fund["quarters"]) >= 4 else None),
                   (f"P/E ≤ {PE_MAX}", None if pe is None else pe <= PE_MAX)]
    known = [v for _, v in checks if v is not None]
    fscore, fmax = sum(known), len(known)
    tchecks = [("Price above 200-day EMA", None if not (price and e200) else price > e200),
               ("50-day EMA above 200-day EMA", None if not (e50 and e200) else e50 > e200),
               ("Within 25% of 52-week high", None if not (price and tech.get("hi52")) else price >= tech["hi52"] * NEAR_HIGH)]
    tscore = sum(v for _, v in tchecks if v)
    good = fmax >= 4 and fscore >= 0.7 * fmax
    old = fund and fund["age"] is not None and fund["age"] > OLD_RESULTS
    if not fund:
        verdict, cls = "No results data", "mu"
    elif good and tchecks[0][1]:
        verdict, cls = "Good long-term candidate", "up"
    elif good:
        verdict, cls = "Good company, weak chart: wait", "or"
    else:
        verdict, cls = "Weak results: avoid for long term", "dn"
    # where to buy: near the 50/100-day EMA, not far above it
    zone = None
    if price and e50:
        gap = price / e50 - 1
        if gap > STRETCH:
            zone = f"Stretched {gap * 100:.0f}% above the 50-day EMA: wait for a dip towards ₹{e50:,.0f}"
        elif gap > 0.05:
            zone = f"{gap * 100:.0f}% above the 50-day EMA, uptrend: buy in parts, more near ₹{e50:,.0f}"
        elif gap >= -0.03:
            zone = "Near the 50-day EMA: reasonable entry area"
        elif e100 and price >= e100 * 0.97:
            zone = "Near the 100-day EMA: dip-buy area if results stay good"
        elif e200 and price >= e200:
            zone = "Between the 100- and 200-day EMA: wait for it to turn up"
        else:
            zone = "Below the 200-day EMA: downtrend, wait"
    return {"sym": sym, "name": name, "price": price, "date": tech.get("date"), "e50": e50, "e100": e100, "e200": e200,
            "hi52": tech.get("hi52"), "lo52": tech.get("lo52"),
            "from_high": (price / tech["hi52"] - 1) * 100 if price and tech.get("hi52") else None,
            "pe": pe, "fund": fund, "checks": checks + tchecks, "fscore": fscore, "fmax": fmax, "tscore": tscore,
            "verdict": verdict, "cls": cls, "zone": zone, "old": bool(old), "finance": finance,
            "rank": (cls == "up") * 100 + (fscore / fmax * 50 if fmax else 0) + tscore * 5 - (20 if old else 0)}


class FundStore:
    """Results for every scanned stock, saved to disk and refreshed weekly in the background."""

    def __init__(self, data_dir):
        self.path = os.path.join(data_dir, "fundamentals.json")
        self.lock, self.busy = threading.Lock(), False
        self.data, self.fail = {}, {}                # sym -> {"at": epoch, "d": summary}; sym -> epoch of last failure
        try:
            with open(self.path, encoding="utf-8") as f:
                self.data = json.load(f)
        except (OSError, ValueError):
            pass
        self.run = self.data.pop("_run", None)       # date of the last full daily refresh

    def save(self):
        with self.lock:
            blob = json.dumps(dict(self.data, _run=self.run))
        tmp = self.path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(blob)
            os.replace(tmp, self.path)
        except OSError as e:
            log.warning("fundamentals save: %s", e)

    def fresh(self, sym):
        x = self.data.get(sym)
        return x and time.time() - x["at"] < KEEP_HOURS * 3600

    def get(self, sym, fetch_now=True):
        """Summary for one stock (fetched now when missing or old). None when Yahoo has nothing."""
        if not self.fresh(sym) and fetch_now and time.time() - self.fail.get(sym, 0) > 600:
            try:
                s = summary(fetch(sym))
                with self.lock:
                    self.data[sym] = {"at": time.time(), "d": s if s["quarters"] or s["fy"] else None}
                self.save()
            except Exception as e:  # noqa
                self.fail[sym] = time.time()
                log.info("fundamentals %s: %s", sym, e)
        x = self.data.get(sym)
        if x and x["d"]:                             # the age of the latest quarter changes every day
            x["d"]["age"] = (dt.date.today() - dt.date.fromisoformat(x["d"]["latest"])).days if x["d"]["latest"] else None
        return x["d"] if x else None

    def refresh(self, syms, pause=0.6):
        """Fetch every stock not fetched in the last KEEP_HOURS hours."""
        if self.busy:
            return
        self.busy = True
        try:
            for s in syms:
                if not self.fresh(s):
                    self.get(s)
                    time.sleep(pause)
        finally:
            self.busy = False

    def due(self, now, syms):
        """Fetch now? Every day after RUN_AT, and at once when some stock has no results yet."""
        missing = any(s not in self.data for s in syms)
        return missing or (now.time() >= RUN_AT and self.run != now.date().isoformat())

    def loop(self, names_fn, now_fn):
        while True:
            try:
                syms, now = names_fn(), now_fn()
                if syms and self.due(now, syms):
                    self.refresh(syms)
                    if now.time() >= RUN_AT and all(self.data.get(s) for s in syms if s not in self.fail):
                        self.run = now.date().isoformat()
                        self.save()
                        log.info("fundamentals: daily refresh done for %d stocks", len(syms))
            except Exception as e:  # noqa
                log.warning("fundamentals loop: %s", e)
            time.sleep(600)

    def status(self, syms):
        have = sum(1 for s in syms if self.data.get(s))
        at = max((self.data[s]["at"] for s in syms if self.data.get(s)), default=None)
        return {"have": have, "total": len(syms), "busy": self.busy,
                "fund_at": time.strftime("%d %b %H:%M", time.localtime(at)) if at else None}
