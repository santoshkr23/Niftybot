"""IPO panel: open IPOs with live subscription, scored against how past mainboard IPOs with the same demand did.

Everything is worked out from public data (NSE + Yahoo) with fixed rules, no AI:
- current IPOs and their subscription per category (QIB, NII, retail) from NSE
- every past mainboard IPO since HIST_FROM: issue price, final subscription, listing-day gain, return after 1 year
- the verdict compares the open IPO with past IPOs in the same subscription band
Ideas to research, not advice. Past IPOs do not promise future ones.
"""
import datetime as dt
import json
import logging
import html
import os
import re
import statistics as st
import threading
import time

import requests

log = logging.getLogger("nifty")
HIST_FROM = dt.date(2019, 1, 1)
UA = {"User-Agent": "Mozilla/5.0"}
NOTE = ("Ideas to research, not advice. Scores come from how past IPOs with similar demand did; "
        "the past does not promise the future. Read the RHP before applying.")
# QIB subscription bands (times): institutions bid mostly on the LAST day, so judge after 3-4 PM on the closing day
BANDS = [(0, 1, "under 1x"), (1, 5, "1-5x"), (5, 25, "5-25x"), (25, 75, "25-75x"), (75, 1e9, "over 75x")]


def num(x):
    try:
        return float(str(x).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def nse_date(s):
    for fmt in ("%d-%b-%Y", "%d-%B-%Y"):
        try:
            return dt.datetime.strptime(s.strip().title(), fmt).date()
        except (ValueError, AttributeError):
            pass
    return None


def band(qib):
    if qib is None:
        return None
    return next(lbl for lo, hi, lbl in BANDS if lo <= qib < hi)


def subscription(d):
    """{qib, nii, retail, emp, total} times subscribed from an NSE ipo-detail reply."""
    out = {}
    names = (("qib", "Qualified Institutional"), ("nii", "Non Institutional Investors"), ("retail", "Retail Individual"),
             ("emp", "Employee"), ("total", "Total"))
    for row in ((d or {}).get("activeCat") or {}).get("dataList") or []:
        cat, v = row.get("category") or "", num(row.get("noOfTotalMeant"))
        for k, word in names:
            if k not in out and cat.strip().startswith(word) and v is not None:
                out[k] = v                           # the first NII row is the whole NII category
    return out


def issue_info(d):
    """Size in Rs crore, fresh issue / offer for sale, lot size, price band, lead managers from ipo-detail."""
    info = {(x.get("title") or "").strip(): (x.get("value") or "").strip('" ') for x in ((d or {}).get("issueInfo") or {}).get("dataList") or []}
    size_txt = info.get("Issue Size", "")
    amt = re.findall(r"Rs\.?\s*([\d,\.]+)\s*(million|crore|lakh)", size_txt, re.I)
    unit = {"million": 0.1, "crore": 1, "lakh": 0.01}
    size = max((num(a) or 0) * unit[u.lower()] for a, u in amt) if amt else None
    low = size_txt.lower()
    kind = "fresh + OFS" if "fresh" in low and "offer for sale" in low else "fresh issue" if "fresh" in low else \
        "offer for sale only" if "offer for sale" in low else None
    lot = num((re.search(r"(\d[\d,]*)\s*Equity Shares", info.get("Bid Lot", "")) or [None, None])[1])
    return {"size_cr": size, "kind": kind, "lot": int(lot) if lot else None, "band": info.get("Price Range"),
            "managers": info.get("Book Running Lead Managers"), "rhp": info.get("Red Herring Prospectus")}


def yahoo_daily(sym, start):
    r = requests.get("https://query1.finance.yahoo.com/v8/finance/chart/" + sym + ".NS", headers=UA, timeout=20,
                     params={"period1": int(time.mktime((start - dt.timedelta(days=3)).timetuple())),
                             "period2": int(time.time()), "interval": "1d", "events": "split"})
    r.raise_for_status()
    res = r.json()["chart"]["result"][0]
    q = res["indicators"]["quote"][0]
    rows = [(dt.date.fromtimestamp(t), q["open"][i], q["close"][i]) for i, t in enumerate(res.get("timestamp") or [])
            if q["open"][i] and q["close"][i]]
    # Yahoo divides old prices by later splits / bonus issues; the issue price must be divided the same way
    splits = [(dt.date.fromtimestamp(x["date"]), x["numerator"] / x["denominator"])
              for x in ((res.get("events") or {}).get("splits") or {}).values() if x.get("numerator") and x.get("denominator")]
    return rows, splits


def performance(sym, price, listed):
    """Listing-day open and close gain, return after 1 year (or None if not a year yet), return till now (%)."""
    rows, splits = yahoo_daily(sym, listed)
    rows = [x for x in rows if x[0] >= listed]
    if not rows or not price:
        return None
    for day, ratio in splits:
        if day > listed and ratio > 0:
            price /= ratio
    first = rows[0]
    yr = next((x for x in rows if x[0] >= listed + dt.timedelta(days=365)), None)
    return {"open_gain": (first[1] / price - 1) * 100, "list_gain": (first[2] / price - 1) * 100,
            "yr_gain": (yr[2] / price - 1) * 100 if yr else None, "now_gain": (rows[-1][2] / price - 1) * 100,
            "now": rows[-1][2], "now_date": rows[-1][0].isoformat()}


# Grey market premium: UNOFFICIAL (dealers' quotes collected by a public website). Shown for information only,
# never used in the verdict. Read every 15 minutes from one public page (its robots.txt allows it).
GMP_URL = "https://ipowatch.in/ipo-grey-market-premium-latest-ipo-gmp/"
GMP_SITE = "ipowatch.in"
GMP_EVERY = 900
# Telegram: ONE message per IPO, only when it is good on both: "Apply" verdict (official demand) and GMP at least this %
ALERT_GMP_PCT = float(os.environ.get("IPO_ALERT_GMP_PCT", "15"))
ALERT_SME = os.environ.get("IPO_ALERT_SME", "0") == "1"     # SME IPOs are high risk: no alert unless switched on
FINAL_AT = dt.time(15, 30)   # on the last day institutions have mostly bid by now; UPI cut-off is 5 PM
BROWSER = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"}
DROP = {"limited", "ltd", "india", "the", "and", "co", "company", "corporation", "corp", "ipo"}


def name_key(s):
    """Company name -> comparable key: 'TMC Transformers (India) Limited' -> 'tmc transformers'."""
    words = [w for w in re.split(r"[^a-z0-9]+", (s or "").lower().replace("&", " and ")) if w and w not in DROP]
    return " ".join(words[:3])


def parse_gmp(page):
    """[{name, gmp (Rs, None = no quote), pct, band, dates, kind, status, updated}] from the GMP table."""
    out = []
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", page, re.S):
        cells = [html.unescape(re.sub(r"<[^>]+>", "", c)).strip() for c in re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)]
        if len(cells) < 9 or not cells[0]:
            continue
        g = re.search(r"([+\-−]?)\s*₹\s*([\d,\.]+)", cells[1])
        p = re.search(r"([+\-−]?)\s*([\d\.]+)\s*%", cells[4])
        sign = lambda m: -1 if m.group(1) in ("-", "−") else 1
        out.append({"name": cells[0], "gmp": sign(g) * float(g.group(2).replace(",", "")) if g else None,
                    "pct": sign(p) * float(p.group(2)) if p else None, "band": cells[3], "dates": cells[5],
                    "kind": cells[6], "status": cells[7], "updated": cells[8]})
    return out


def fetch_gmp():
    r = requests.get(GMP_URL, headers=BROWSER, timeout=20)
    r.raise_for_status()
    return parse_gmp(r.text)


def match_gmp(name, rows):
    """GMP row for an NSE company name: same first words."""
    k = name_key(name)
    if not k:
        return None
    for r in rows:
        rk = name_key(r["name"])
        if rk and (rk == k or k.startswith(rk) or rk.startswith(k) or rk.split()[:2] == k.split()[:2]):
            return r
    return None


def stats(rows, key):
    v = [r[key] for r in rows if r.get(key) is not None]
    if not v:
        return None
    return {"n": len(v), "median": st.median(v), "avg": sum(v) / len(v), "pos": 100 * sum(x > 0 for x in v) / len(v),
            "big": 100 * sum(x >= 25 for x in v) / len(v), "worst": min(v), "best": max(v)}


def band_table(hist):
    """Past mainboard IPOs grouped by QIB subscription band."""
    out = []
    for lo, hi, lbl in BANDS:
        rows = [r for r in hist if r.get("qib") is not None and lo <= r["qib"] < hi]
        out.append({"band": lbl, "list": stats(rows, "list_gain"), "yr": stats(rows, "yr_gain")})
    return out


def verdict(ipo, hist, now):
    """Plain-words verdict for one open (or just closed) IPO."""
    sub, last_day = ipo["sub"], ipo["end"]
    qib, total, retail = sub.get("qib"), sub.get("total"), sub.get("retail")
    same = [r for r in hist if band(r.get("qib")) == band(qib)] if qib is not None else []
    today = now.date()
    final = today > last_day or (today == last_day and now.time() >= FINAL_AT)
    ls, ys = stats(same, "list_gain"), stats(same, "yr_gain")
    if not final or (ls and ls["n"] < 10):           # partial numbers, or too few past IPOs to compare with
        ls = ys = None
    why, flags = [], []
    if ipo["sme"]:
        flags.append("SME IPO: very small company, big lot (₹1 lakh+), thin trading after listing. High risk")
    if ipo.get("kind") == "offer for sale only":
        flags.append("Only an offer for sale: the money goes to the old owners, not into the company")
    if ipo.get("size_cr") and ipo["size_cr"] >= 5000:
        flags.append(f"Very large issue (₹{ipo['size_cr']:,.0f} cr): big IPOs usually list with smaller gains")
    if ls:
        why.append(f"Past mainboard IPOs with QIB {band(qib)} ({ls['n']}): listed up {ls['pos']:.0f}% of the time, "
                   f"median listing gain {ls['median']:+.0f}%, worst {ls['worst']:+.0f}%")
    if ys:
        why.append(f"After 1 year: up {ys['pos']:.0f}% of the time, median {ys['median']:+.0f}% ({ys['n']} IPOs)")
    if not final:
        top = stats([r for r in hist if (r.get("qib") or 0) >= 75], "list_gain")
        why.append("Institutions (QIB) bid mostly on the last day: decide on the closing day after 3:30 PM")
        if top:
            why.append(f"What to look for: past IPOs with QIB over 75x listed up {top['pos']:.0f}% of the time "
                       f"(median {top['median']:+.0f}%); with QIB under 5x most listed flat or lower")
    if qib is None:
        v, cls = "No subscription data yet", "mu"
    elif not final:
        v, cls = f"Wait: decide on the last day ({last_day:%d %b}) after 3:30 PM", "or"
    elif qib < 1 or (total or 0) < 1:
        v, cls = "Avoid: weak demand", "dn"
    elif ls and ls["pos"] >= 75 and qib >= 25 and (retail or 0) >= 2:
        if ys and ys["median"] > 10 and ys["pos"] >= 60:
            v, cls = "Apply: strong demand, good listing and 1-year record", "up"
        else:
            v, cls = "Apply for listing gain (consider selling on listing day)", "up"
    elif ls and ls["pos"] >= 60 and qib >= 5:
        v, cls = "Apply small: decent demand", "or"
    else:
        v, cls = "Avoid or apply small: demand only average", "or"
    if ipo["sme"] and cls == "up":
        v += " (SME: high risk)"
    g = ipo.get("gmp")
    if g and g.get("pct") is not None and final:       # unofficial: only warns when it disagrees with the official demand
        if g["pct"] >= 20 and (qib or 0) < 5:
            flags.append(f"GMP looks high ({g['pct']:+.0f}%) but institutions bid weakly (QIB {qib:.1f}x): "
                         "a GMP like this often falls before listing")
        elif g["pct"] <= 0 and cls == "up":
            flags.append(f"Strong demand but GMP is {g['pct']:+.0f}%: grey market expects a weak listing, be careful")
    score = None if (qib is None or not final) else min(100, round((ls["pos"] if ls else 50) * 0.5 + min(qib, 100) * 0.3 + min(retail or 0, 50) * 0.4))
    return dict(ipo, verdict=v, cls=cls, why=why, flags=flags, score=score, final=final,
                band=band(qib), list_stats=ls, yr_stats=ys)


class IPOStore:
    """Open IPOs (refreshed every 15 minutes in market hours) and the past-IPO history (refreshed daily)."""

    def __init__(self, data_dir, nse):
        self.nse, self.path = nse, os.path.join(data_dir, "ipo.json")
        self.lock, self.busy = threading.Lock(), False
        self.state = {"hist": {}, "open": [], "open_at": None, "hist_at": None, "now_day": None, "gmp": [], "gmp_at": None,
                      "gmp_error": None}
        try:
            with open(self.path, encoding="utf-8") as f:
                self.state.update(json.load(f))
        except (OSError, ValueError):
            pass

    def save(self):
        with self.lock:
            blob = json.dumps(self.state, default=str)
        tmp = self.path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(blob)
            os.replace(tmp, self.path)
        except OSError as e:
            log.warning("ipo save: %s", e)

    def detail(self, sym, series):
        return self.nse.get("/api/ipo-detail", {"symbol": sym, "series": series})

    def refresh_open(self):
        cur = self.nse.get("/api/ipo-current-issue")
        if cur is None:
            return False
        rows = []
        for x in cur:
            sym, series = x.get("symbol"), x.get("series") or "EQ"
            d = self.detail(sym, series)
            time.sleep(0.4)
            pr = [num(p) for p in re.findall(r"\d[\d,]*(?:\.\d+)?", x.get("issuePrice") or "")]
            rows.append(dict(issue_info(d), sym=sym, name=x.get("companyName"), sme=series == "SME",
                             start=nse_date(x.get("issueStartDate") or ""), end=nse_date(x.get("issueEndDate") or ""),
                             price_lo=min(pr) if pr else None, price_hi=max(pr) if pr else None,
                             sub=subscription(d) or {"total": num(x.get("noOfTime"))}))
        with self.lock:
            self.state["open"], self.state["open_at"] = rows, time.strftime("%d %b %H:%M")
        self.save()
        return True

    def refresh_gmp(self):
        try:
            rows = fetch_gmp()
            if not rows:
                raise ValueError("no GMP table found (the page may have changed)")
            with self.lock:
                self.state["gmp"], self.state["gmp_at"], self.state["gmp_error"] = rows, time.strftime("%d %b %H:%M"), None
        except Exception as e:  # noqa
            log.info("gmp: %s", e)
            self.state["gmp_error"] = f"{type(e).__name__}: {str(e)[:80]}"
        self.save()

    def refresh_hist(self, pause=0.4):
        """Add newly listed mainboard IPOs; update today's price of IPOs from the last 2 years once a day."""
        past = self.nse.get("/api/public-past-issues")
        if not past:
            return False
        hist, today = self.state["hist"], dt.date.today()
        for x in past:
            if x.get("securityType") != "Equity":
                continue
            listed, price, sym = nse_date(x.get("listingDate") or ""), num(x.get("issuePrice")), x.get("symbol")
            if not (listed and price and sym) or listed < HIST_FROM or listed > today:
                continue
            h = hist.get(sym)
            recent = (today - listed).days < 730
            if h and (h.get("perf") is not None or h.get("tries", 0) >= 3) and not (recent and self.state.get("now_day") != today.isoformat()):
                continue
            try:
                if not h or "sub" not in h:
                    d = self.detail(sym, "EQ")
                    time.sleep(pause)
                    h = dict(issue_info(d), sym=sym, name=x.get("company") or x.get("companyName"), price=price,
                             listed=listed.isoformat(), sub=subscription(d))
                h["perf"] = performance(sym, price, listed)
                time.sleep(pause)
            except Exception as e:  # noqa
                h = h or {"sym": sym, "name": x.get("company"), "price": price, "listed": listed.isoformat(), "sub": {}}
                h["tries"] = h.get("tries", 0) + 1
                log.info("ipo history %s: %s", sym, e)
            hist[sym] = h
        with self.lock:
            self.state["hist_at"], self.state["now_day"] = time.strftime("%d %b %H:%M"), today.isoformat()
        self.save()
        return True

    def rows(self):
        """Flat history rows used for the stats."""
        out = []
        for h in self.state["hist"].values():
            p = h.get("perf")
            if p:
                out.append({"sym": h["sym"], "name": h.get("name"), "listed": h["listed"], "price": h["price"],
                            "qib": h["sub"].get("qib"), "total": h["sub"].get("total"), "retail": h["sub"].get("retail"),
                            "size_cr": h.get("size_cr"), "kind": h.get("kind"), **p})
        return out

    def view(self, now=None):
        now = now or dt.datetime.now()
        today = now.date()
        hist = self.rows()
        opn = []
        for x in self.state["open"]:
            x = dict(x, start=dt.date.fromisoformat(str(x["start"])) if x.get("start") else None,
                     end=dt.date.fromisoformat(str(x["end"])) if x.get("end") else today)
            g = match_gmp(x.get("name"), self.state.get("gmp") or [])
            if g and g.get("gmp") is not None and x.get("price_hi"):
                g = dict(g, est=x["price_hi"] + g["gmp"])          # expected listing price if the GMP holds
            opn.append(verdict(dict(x, gmp=g), hist, now))
        opn.sort(key=lambda v: (v["sme"], -(v["score"] or 0)))
        recent = sorted(hist, key=lambda r: r["listed"], reverse=True)[:25]
        best_yr = sorted([r for r in hist if r.get("yr_gain") is not None], key=lambda r: -r["yr_gain"])[:10]
        return {"open": opn, "bands": band_table(hist), "recent": recent, "best_yr": best_yr, "n_hist": len(hist),
                "all_list": stats(hist, "list_gain"), "all_yr": stats(hist, "yr_gain"),
                "open_at": self.state["open_at"], "hist_at": self.state["hist_at"], "busy": self.busy, "note": NOTE,
                "gmp_at": self.state.get("gmp_at"), "gmp_error": self.state.get("gmp_error"), "gmp_site": GMP_SITE}

    def alerts(self, now):
        """Telegram text for IPOs that just became good on both counts (each IPO once). Nothing else is ever sent."""
        sent = self.state.setdefault("alerted", [])
        out = []
        for o in self.view(now)["open"]:
            g = o.get("gmp") or {}
            good = o["final"] and o["cls"] == "up" and (g.get("pct") if g.get("pct") is not None else -1e9) >= ALERT_GMP_PCT \
                and (ALERT_SME or not o["sme"])
            if not good or o["sym"] in sent or o["end"] < now.date():
                continue
            sent.append(o["sym"])
            s = o["sub"]
            lot = f"{o['lot']} shares, about ₹{o['lot'] * o['price_hi']:,.0f}" if o.get("lot") and o.get("price_hi") else "-"
            lines = [f"🟢 <b>IPO worth applying: {html.escape(o['name'] or o['sym'])}</b> ({o['sym']})",
                     o["verdict"],
                     f"Price ₹{o['price_lo']:,.0f} - ₹{o['price_hi']:,.0f} · 1 lot {lot}",
                     f"Subscribed: QIB {s.get('qib', 0):.1f}x · NII {s.get('nii', 0):.1f}x · "
                     f"Retail {s.get('retail', 0):.1f}x · Total {s.get('total', 0):.1f}x",
                     f"GMP (unofficial, {GMP_SITE}): ₹{g['gmp']:+,.0f} ({g['pct']:+.0f}%), "
                     f"listing estimate ₹{g.get('est') or 0:,.0f}"]
            lines += [f"• {html.escape(w)}" for w in o["why"]] + [f"⚠️ {html.escape(w)}" for w in o["flags"]]
            if o["end"] == now.date():
                lines.append("⏰ Last day today: apply before 5 PM (UPI mandate cut-off).")
            lines.append("<i>Not advice. Read the RHP. Past IPOs do not promise the future.</i>")
            out.append("\n".join(lines))
        if out:
            self.save()
        return out

    def loop(self, now_fn, send=None):
        last_open = last_hist = last_gmp = 0
        while True:
            try:
                n = now_fn()
                market = n.weekday() < 5 and dt.time(9, 30) <= n.time() <= dt.time(18, 0)
                if time.time() - last_open > (900 if market else 6 * 3600):
                    last_open = time.time()
                    self.refresh_open()
                if time.time() - last_gmp > GMP_EVERY and dt.time(7, 0) <= n.time() <= dt.time(23, 0):
                    last_gmp = time.time()
                    self.refresh_gmp()
                if send:
                    for msg in self.alerts(n):
                        send(msg)
                if (not self.state["hist"] or self.state.get("now_day") != n.date().isoformat() and n.time() >= dt.time(17, 30)) \
                        and time.time() - last_hist > 3600:
                    last_hist = time.time()
                    self.busy = True
                    try:
                        self.refresh_hist()
                    finally:
                        self.busy = False
            except Exception as e:  # noqa
                log.warning("ipo loop: %s", e)
            time.sleep(60)
