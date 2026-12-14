"""Live orders through Zerodha (Kite Connect) or Dhan (DhanHQ v2). REAL MONEY.

Off unless LIVE_BROKER is set and live trading is switched on in the dashboard.
Only index options (NIFTY, BANKNIFTY, FINNIFTY, SENSEX). MCX crude stays off until LIVE_MCX=1 and you have checked
the quantity rules with your broker. Orders are LIMIT orders a little past the latest price, and the bot exits by
sending a sell order: if the bot or the server is down, open positions are NOT protected, so keep the broker app handy.
"""
import csv
import datetime as dt
import hashlib
import io
import json
import logging
import math
import os
import queue
import threading
import time

import requests

log = logging.getLogger("nifty")
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
UA = {"User-Agent": "Mozilla/5.0"}

# underlying -> exchange per broker
KITE_EXCH = {"NIFTY": "NFO", "BANKNIFTY": "NFO", "FINNIFTY": "NFO", "SENSEX": "BFO", "CRUDEOIL": "MCX"}
MCX_FUT = {"CRUDEOIL": "CRUDEOIL", "GOLD": "GOLDM"}   # bot symbol -> MCX futures used for its live price
DHAN_SEG = {"NIFTY": ("NSE", "NSE_FNO"), "BANKNIFTY": ("NSE", "NSE_FNO"), "FINNIFTY": ("NSE", "NSE_FNO"),
            "SENSEX": ("BSE", "BSE_FNO"), "CRUDEOIL": ("MCX", "MCX_COMM")}


def now_ist():
    return dt.datetime.now(IST).replace(tzinfo=None)


def round_tick(px, tick, up):
    n = px / tick
    return round((math.ceil(n - 1e-9) if up else math.floor(n + 1e-9)) * tick, 2)


class BrokerError(Exception):
    pass


# ------------------------------------------------------------ instruments
def pick_contract(rows, spot, side, today, now_t, roll_at=dt.time(13, 0), itm=0):
    """Nearest-expiry contract at the strike closest to spot (itm > 0: that many strikes in the money).
    On expiry day after roll_at, the next expiry."""
    rows = [r for r in rows if r["side"] == side and r["expiry"] >= today]
    exps = sorted({r["expiry"] for r in rows})
    if exps and exps[0] == today and now_t >= roll_at:
        exps = exps[1:]
    if not exps:
        return None
    same = sorted((r for r in rows if r["expiry"] == exps[0]), key=lambda r: r["strike"])
    if not same:
        return None
    i = min(range(len(same)), key=lambda j: (abs(same[j]["strike"] - spot), same[j]["strike"]))
    if itm:                                    # CE in the money = lower strike, PE = higher strike
        i = max(0, min(len(same) - 1, i - itm if side == "CE" else i + itm))
    return same[i]


class Instruments:
    """Option contracts from the broker's public instrument list, refreshed once a day and saved to disk."""

    def __init__(self, data_dir, broker):
        self.path, self.broker = os.path.join(data_dir, f"instruments_{broker}.json"), broker
        self.rows, self.day, self.lock = {}, None, threading.Lock()

    def load(self, fetch=None):
        today = now_ist().date()
        with self.lock:
            if self.day == today and self.rows:
                return self.rows
            if not self.rows:
                try:
                    with open(self.path, encoding="utf-8") as f:
                        d = json.load(f)
                    if d.get("day") == today.isoformat():
                        self.rows, self.day = self.decode(d["rows"]), today
                        return self.rows
                except (OSError, ValueError, KeyError):
                    pass
            rows = (fetch or self.fetch)()
            if sum(len(v) for v in rows.values()) < 500:
                raise BrokerError("instrument list looks incomplete")
            self.rows, self.day = rows, today
            try:
                with open(self.path + ".tmp", "w", encoding="utf-8") as f:
                    json.dump({"day": today.isoformat(), "rows": self.encode(rows)}, f)
                os.replace(self.path + ".tmp", self.path)
            except OSError as e:
                log.warning("instruments not saved: %s", e)
            return rows

    @staticmethod
    def encode(rows):
        return {k: [dict(r, expiry=r["expiry"].isoformat()) for r in v] for k, v in rows.items()}

    @staticmethod
    def decode(rows):
        return {k: [dict(r, expiry=dt.date.fromisoformat(r["expiry"])) for r in v] for k, v in rows.items()}

    def fetch(self):
        out = {k: [] for k in KITE_EXCH}
        for k in MCX_FUT:
            out[k + "_FUT"] = []
        fut_of = {v: k for k, v in MCX_FUT.items()}
        if self.broker == "zerodha":
            for exch in sorted(set(KITE_EXCH.values())):
                r = requests.get(f"https://api.kite.trade/instruments/{exch}", headers=UA, timeout=60)
                r.raise_for_status()
                for x in csv.DictReader(io.StringIO(r.text)):
                    name = x.get("name", "").strip('"')
                    if name in fut_of and exch == "MCX" and x.get("instrument_type") == "FUT" and x.get("expiry"):
                        out[fut_of[name] + "_FUT"].append({"key": x["tradingsymbol"], "exchange": "MCX", "side": "FUT", "strike": 0.0,
                                                    "expiry": dt.date.fromisoformat(x["expiry"]), "lot": int(float(x["lot_size"])),
                                                    "tick": float(x["tick_size"] or 1), "label": x["tradingsymbol"]})
                        continue
                    if name in out and KITE_EXCH[name] == exch and x.get("instrument_type") in ("CE", "PE") and x.get("expiry"):
                        out[name].append({"key": x["tradingsymbol"], "exchange": exch, "side": x["instrument_type"],
                                          "strike": float(x["strike"]), "expiry": dt.date.fromisoformat(x["expiry"]),
                                          "lot": int(float(x["lot_size"])), "tick": float(x["tick_size"] or 0.05),
                                          "label": x["tradingsymbol"]})
        else:
            r = requests.get("https://images.dhan.co/api-data/api-scrip-master.csv", headers=UA, timeout=120)
            r.raise_for_status()
            for x in csv.DictReader(io.StringIO(r.text)):
                sym = x.get("SEM_TRADING_SYMBOL", "")
                name = sym.split("-", 1)[0]
                if name in fut_of and x.get("SEM_EXM_EXCH_ID") == "MCX" and x.get("SEM_INSTRUMENT_NAME") == "FUTCOM":
                    out[fut_of[name] + "_FUT"].append({"key": x["SEM_SMST_SECURITY_ID"], "exchange": "MCX_COMM", "side": "FUT", "strike": 0.0,
                                                "expiry": dt.date.fromisoformat(x["SEM_EXPIRY_DATE"][:10]),
                                                "lot": int(float(x["SEM_LOT_UNITS"])), "tick": 1.0, "label": sym})
                    continue
                if name not in out or x.get("SEM_OPTION_TYPE") not in ("CE", "PE"):
                    continue
                exch, seg = DHAN_SEG[name]
                inst = "OPTFUT" if name == "CRUDEOIL" else "OPTIDX"
                if x.get("SEM_EXM_EXCH_ID") != exch or x.get("SEM_INSTRUMENT_NAME") != inst:
                    continue
                out[name].append({"key": x["SEM_SMST_SECURITY_ID"], "exchange": seg, "side": x["SEM_OPTION_TYPE"],
                                  "strike": float(x["SEM_STRIKE_PRICE"]),
                                  "expiry": dt.date.fromisoformat(x["SEM_EXPIRY_DATE"][:10]),
                                  "lot": int(float(x["SEM_LOT_UNITS"])), "tick": float(x.get("SEM_TICK_SIZE") or 5) / 100
                                  if float(x.get("SEM_TICK_SIZE") or 5) >= 1 else float(x.get("SEM_TICK_SIZE") or 0.05),
                                  "label": x.get("SEM_CUSTOM_SYMBOL") or sym})
        return out


# ------------------------------------------------------------ brokers
class Dhan:
    name, BASE = "Dhan", "https://api.dhan.co/v2"

    def __init__(self, client_id, token):
        self.cid, self.token = client_id, token

    def h(self):
        if not (self.cid and self.token):
            raise BrokerError("DHAN_CLIENT_ID / DHAN_ACCESS_TOKEN not set")
        return {"access-token": self.token, "client-id": self.cid, "Content-Type": "application/json", "Accept": "application/json"}

    def call(self, method, path, **kw):
        r = requests.request(method, self.BASE + path, headers=self.h(), timeout=15, **kw)
        try:
            d = r.json()
        except ValueError:
            d = {}
        if not r.ok:
            raise BrokerError(f"Dhan {r.status_code}: {d.get('errorMessage') or d.get('remarks') or r.text[:150]}")
        return d

    def check(self):
        d = self.call("GET", "/fundlimit")
        return f"available ₹{float(d.get('availabelBalance') or d.get('availableBalance') or 0):,.0f}"

    def ltp(self, inst):
        d = self.call("POST", "/marketfeed/ltp", json={inst["exchange"]: [int(inst["key"])]})
        try:
            return float(d["data"][inst["exchange"]][str(inst["key"])]["last_price"])
        except (KeyError, TypeError, ValueError):
            raise BrokerError("Dhan: no price in reply")

    def place(self, inst, side, qty, price, tag):
        d = self.call("POST", "/orders", json={
            "dhanClientId": self.cid, "correlationId": tag[:25], "transactionType": side, "exchangeSegment": inst["exchange"],
            "productType": "INTRADAY", "orderType": "LIMIT", "validity": "DAY", "securityId": str(inst["key"]),
            "quantity": int(qty), "price": float(price), "disclosedQuantity": 0, "triggerPrice": 0, "afterMarketOrder": False})
        if not d.get("orderId"):
            raise BrokerError(f"Dhan: no order id ({d})")
        return str(d["orderId"])

    def status(self, oid):
        d = self.call("GET", f"/orders/{oid}")
        d = d[0] if isinstance(d, list) and d else d
        st = str(d.get("orderStatus", "")).upper()
        state = {"TRADED": "done", "REJECTED": "rejected", "CANCELLED": "cancelled", "EXPIRED": "cancelled"}.get(st, "open")
        return {"state": state, "filled": int(d.get("filledQty") or 0), "avg": float(d.get("averageTradedPrice") or 0),
                "msg": d.get("omsErrorDescription") or st}

    def cancel(self, oid):
        self.call("DELETE", f"/orders/{oid}")


class Kite:
    name, BASE = "Zerodha", "https://api.kite.trade"

    def __init__(self, api_key, api_secret, token_file):
        self.key, self.secret, self.token_file = api_key, api_secret, token_file

    def token(self):
        try:
            with open(self.token_file, encoding="utf-8") as f:
                d = json.load(f)
        except (OSError, ValueError):
            return None
        # Kite tokens stop working at about 06:00 the next morning
        made = dt.datetime.fromisoformat(d["at"])
        cutoff = dt.datetime.combine(made.date() + dt.timedelta(days=1 if made.time() >= dt.time(6) else 0), dt.time(6))
        return d["token"] if now_ist() < cutoff else None

    def login_url(self):
        return f"https://kite.zerodha.com/connect/login?v=3&api_key={self.key}"

    def finish_login(self, request_token):
        """Exchange the request token for today's access token (needs KITE_API_SECRET)."""
        chk = hashlib.sha256((self.key + request_token + self.secret).encode()).hexdigest()
        r = requests.post(self.BASE + "/session/token", data={"api_key": self.key, "request_token": request_token, "checksum": chk},
                          headers={"X-Kite-Version": "3"}, timeout=15)
        d = r.json() if r.content else {}
        if not r.ok or not (d.get("data") or {}).get("access_token"):
            raise BrokerError(f"Zerodha login failed: {d.get('message') or r.status_code}")
        tmp = self.token_file + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"token": d["data"]["access_token"], "at": now_ist().isoformat(timespec="seconds")}, f)
        os.replace(tmp, self.token_file)

    def h(self):
        tok = self.token()
        if not (self.key and tok):
            raise BrokerError("Zerodha: log in from the dashboard first (the login lasts until about 06:00)")
        return {"X-Kite-Version": "3", "Authorization": f"token {self.key}:{tok}"}

    def call(self, method, path, **kw):
        r = requests.request(method, self.BASE + path, headers=self.h(), timeout=15, **kw)
        try:
            d = r.json()
        except ValueError:
            d = {}
        if not r.ok or d.get("status") == "error":
            raise BrokerError(f"Zerodha {r.status_code}: {d.get('message') or r.text[:150]}")
        return d.get("data")

    def check(self):
        d = self.call("GET", "/user/margins")
        return f"available ₹{float(((d or {}).get('equity') or {}).get('net') or 0):,.0f}"

    def ltp(self, inst):
        k = f"{inst['exchange']}:{inst['key']}"
        d = self.call("GET", "/quote/ltp", params={"i": k})
        try:
            return float(d[k]["last_price"])
        except (KeyError, TypeError, ValueError):
            raise BrokerError("Zerodha: no price in reply")

    def place(self, inst, side, qty, price, tag):
        d = self.call("POST", "/orders/regular", data={
            "tradingsymbol": inst["key"], "exchange": inst["exchange"], "transaction_type": side, "order_type": "LIMIT",
            "quantity": int(qty), "price": float(price), "product": "MIS", "validity": "DAY", "tag": tag[:20]})
        if not (d or {}).get("order_id"):
            raise BrokerError(f"Zerodha: no order id ({d})")
        return str(d["order_id"])

    def status(self, oid):
        d = self.call("GET", f"/orders/{oid}") or [{}]
        x = d[-1]
        st = str(x.get("status", "")).upper()
        state = {"COMPLETE": "done", "REJECTED": "rejected", "CANCELLED": "cancelled"}.get(st, "open")
        return {"state": state, "filled": int(x.get("filled_quantity") or 0), "avg": float(x.get("average_price") or 0),
                "msg": x.get("status_message") or st}

    def cancel(self, oid):
        self.call("DELETE", f"/orders/regular/{oid}")


# ------------------------------------------------------------ the live desk
class LiveDesk:
    """Places and tracks real orders. All broker calls run on one worker thread, so the price loop never waits."""

    def __init__(self, cfg, data_dir, send, broker=None, instruments=None, sleep=time.sleep):
        self.cfg, self.send, self.sleep = cfg, send, sleep
        self.path = os.path.join(data_dir, "live.json")
        self.lock = threading.RLock()
        self.q = queue.Queue()
        name = (cfg.get("LIVE_BROKER") or "").lower()
        if broker is not None:
            self.broker = broker
        elif name == "dhan":
            self.broker = Dhan(cfg.get("DHAN_CLIENT_ID", ""), cfg.get("DHAN_ACCESS_TOKEN", ""))
        elif name in ("zerodha", "kite"):
            self.broker = Kite(cfg.get("KITE_API_KEY", ""), cfg.get("KITE_API_SECRET", ""), os.path.join(data_dir, "kite_token.json"))
        else:
            self.broker = None
        self.inst = instruments or (Instruments(data_dir, "zerodha" if isinstance(self.broker, Kite) else "dhan")
                                    if self.broker else None)
        self.state = {"on": False, "auto": False, "positions": [], "log": [], "pending": None}
        try:
            with open(self.path, encoding="utf-8") as f:
                self.state.update(json.load(f))
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as e:
            bad = f"{self.path}.bad-{int(time.time())}"
            try:
                os.replace(self.path, bad)
            except OSError:
                pass
            self.state["on"] = False                  # never trade live from a damaged file
            log.error("live file damaged (%s), kept as %s; live trading is OFF", e, bad)
        self.status_text, self.status_t = "not checked", 0
        threading.Thread(target=self.worker, daemon=True).start()

    # ---- state
    def save(self):
        with self.lock:
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.state, f, indent=1, default=str)
            os.replace(tmp, self.path)

    def note(self, text, alert=True):
        with self.lock:
            self.state["log"] = ([{"t": now_ist().isoformat(timespec="seconds"), "text": text}] + self.state["log"])[:60]
            self.save()
        log.info("LIVE: %s", text)
        if alert:
            self.send(text)

    def enabled(self):
        return bool(self.broker) and self.state["on"]

    def set(self, on=None, auto=None, who="dashboard"):
        if not self.broker:
            raise BrokerError("No broker set up: add LIVE_BROKER and its keys to nifty-bot.env")
        with self.lock:
            if on is not None:
                self.state["on"] = bool(on)
                if not on:
                    self.state["auto"], self.state["pending"] = False, None
            if auto is not None:
                if auto and not self.state["on"]:
                    raise BrokerError("Turn live trading on first")
                self.state["auto"] = bool(auto)
            self.save()
        st = self.state
        self.note(f"🔴 <b>LIVE TRADING {'ON' if st['on'] else 'OFF'}</b>"
                  + (f" ({'AUTO: BUY calls place real orders' if st['auto'] else 'MANUAL: press Place LIVE order on the dashboard'})"
                     if st["on"] else "") + f" ({who})")

    def open_positions(self, sym=None):
        with self.lock:
            return [p for p in self.state["positions"] if p["status"] == "open" and (sym is None or p["sym"] == sym)]

    def today_stats(self):
        day = now_ist().date().isoformat()
        with self.lock:
            rows = [p for p in self.state["positions"] if p["t"][:10] == day]
        done = [p for p in rows if p["status"] == "closed"]
        return {"trades": len(rows), "pnl": sum(p.get("pnl", 0) for p in done), "losses": sum(1 for p in done if p.get("pnl", 0) < 0)}

    def blocked(self, bot_name):
        """Reason a new live entry isn't allowed, or None."""
        c, t = self.cfg, self.today_stats()
        if not self.enabled():
            return "live trading is off"
        if bot_name not in KITE_EXCH:
            return f"live trading is not set up for {bot_name} (paper only)"
        if bot_name == "CRUDEOIL" and not c.get("LIVE_MCX"):
            return "live crude is off (LIVE_MCX=0)"
        if self.open_positions(bot_name):
            return "already holding a live position here"
        if t["trades"] >= c["LIVE_MAX_TRADES_DAY"]:
            return f"{t['trades']} live trades today (LIVE_MAX_TRADES_DAY)"
        if c["LIVE_MAX_LOSS_DAY"] and -t["pnl"] >= c["LIVE_MAX_LOSS_DAY"]:
            return f"₹{-t['pnl']:,.0f} lost live today (LIVE_MAX_LOSS_DAY)"
        return None

    # ---- called by the bot (price thread): never waits for the broker
    def on_signal(self, bot, tr):
        why = self.blocked(bot.name)
        if why:
            if why != "live trading is off":
                self.note(f"LIVE: {bot.name} {tr['side']} not placed: {why}")
            return
        sig = {"sym": bot.name, "side": tr["side"], "t": tr["t"].isoformat(), "spot": tr["entry"], "sl": tr["sl"],
               "tgt": tr["tgt"], "why": tr["why"], "until": (now_ist() + dt.timedelta(seconds=self.cfg["LIVE_CONFIRM_SECONDS"])).isoformat()}
        if self.state["auto"]:
            self.q.put(("enter", sig, bot))
        else:
            with self.lock:
                self.state["pending"] = sig
                self.save()
            self.note(f"🔴 LIVE: {bot.name} BUY {tr['side']} ready. Press <b>Place LIVE order</b> on the dashboard within "
                      f"{self.cfg['LIVE_CONFIRM_SECONDS']} seconds, or it is skipped.")

    def place_pending(self, bot_lookup):
        with self.lock:
            sig = self.state["pending"]
            self.state["pending"] = None
            self.save()
        if not sig:
            raise BrokerError("Nothing to place")
        if now_ist() > dt.datetime.fromisoformat(sig["until"]):
            raise BrokerError("Too late: the signal has expired")
        b = bot_lookup(sig["sym"])
        if not b or not b.trade or b.trade["t"].isoformat() != sig["t"]:
            raise BrokerError("The bot's trade has already closed")
        why = self.blocked(sig["sym"])
        if why:
            raise BrokerError(why)
        self.q.put(("enter", sig, b))

    def on_exit(self, bot_name, why):
        for p in self.open_positions(bot_name):
            self.q.put(("exit", p["id"], why))

    def exit_now(self, pid, why="Exit pressed on the dashboard"):
        if not any(p["id"] == pid for p in self.open_positions()):
            raise BrokerError("No such open live position")
        self.q.put(("exit", pid, why))

    def exit_all(self, why="EXIT ALL pressed"):
        ps = self.open_positions()
        for p in ps:
            self.q.put(("exit", p["id"], why))
        return len(ps)

    # ---- worker thread
    def worker(self):
        while True:
            job = self.q.get()
            try:
                if job[0] == "enter":
                    self.enter(job[1], job[2])
                elif job[0] == "exit":
                    self.exit(job[1], job[2])
            except Exception as e:  # noqa
                self.note(f"⚠️ LIVE error ({job[0]}): {e}" + ("\nCheck your broker app NOW." if job[0] == "exit" else ""))
            finally:
                self.q.task_done()

    def fill(self, oid, wait):
        """Poll an order until done or `wait` seconds; cancel what's left. Returns (filled qty, avg price, last status)."""
        st = {"state": "open", "filled": 0, "avg": 0, "msg": ""}
        for _ in range(max(1, int(wait))):
            st = self.broker.status(oid)
            if st["state"] != "open":
                return st["filled"], st["avg"], st
            self.sleep(1)
        try:
            self.broker.cancel(oid)
        except BrokerError as e:
            log.warning("cancel %s: %s", oid, e)
        st = self.broker.status(oid)
        return st["filled"], st["avg"], st

    def enter(self, sig, bot):
        c = self.cfg
        if bot.trade is None or bot.trade["t"].isoformat() != sig["t"]:
            self.note(f"LIVE: {sig['sym']} not placed: the bot's trade already closed")
            return
        why = self.blocked(sig["sym"])
        if why:
            self.note(f"LIVE: {sig['sym']} not placed: {why}")
            return
        n = now_ist()
        inst = pick_contract(self.inst.load().get(sig["sym"], []), sig["spot"], sig["side"], n.date(), n.time(),
                             itm=int(self.cfg.get("ITM_STEPS", 0) or 0))
        if not inst:
            raise BrokerError(f"no {sig['sym']} {sig['side']} contract found")
        ltp = self.broker.ltp(inst)
        if ltp <= 0:
            raise BrokerError("no price for the option")
        qty = int(c["LIVE_LOTS"]) * inst["lot"]
        price = round_tick(ltp * (1 + c["LIVE_SLIP_PCT"] / 100), inst["tick"], up=True)
        if price * qty > c["LIVE_MAX_ORDER_RS"]:
            self.note(f"LIVE: {sig['sym']} not placed: ₹{price * qty:,.0f} is above LIVE_MAX_ORDER_RS ₹{c['LIVE_MAX_ORDER_RS']:,.0f}")
            return
        pid = f"{sig['sym']}-{int(time.time() * 1000)}"
        oid = self.broker.place(inst, "BUY", qty, price, pid)
        got, avg, st = self.fill(oid, c["LIVE_FILL_SECONDS"])
        if got <= 0:
            self.note(f"⚠️ LIVE: {inst['label']} BUY not filled ({st['msg']}). Cancelled, no position.")
            return
        p = {"id": pid, "sym": sig["sym"], "side": sig["side"], "inst": dict(inst, expiry=inst["expiry"].isoformat()), "qty": got,
             "avg_in": avg or price, "t": now_ist().isoformat(timespec="seconds"), "status": "open", "order_in": oid,
             "spot": sig["spot"], "sl": sig["sl"], "tgt": sig["tgt"], "bot_t": sig["t"], "why": sig["why"]}
        with self.lock:
            self.state["positions"].append(p)
            self.save()
        self.note(f"🔴 <b>LIVE BOUGHT</b> {got} × {inst['label']} at ₹{p['avg_in']:,.2f}"
                  + (f" (only {got} of {qty} filled)" if got < qty else "")
                  + f"\nThe bot exits it with the paper trade: spot SL {sig['sl']:,.2f}, target {sig['tgt']:,.2f}")

    def exit(self, pid, why):
        c = self.cfg
        with self.lock:
            p = next((x for x in self.state["positions"] if x["id"] == pid and x["status"] == "open"), None)
        if not p:
            return
        inst = dict(p["inst"], expiry=dt.date.fromisoformat(p["inst"]["expiry"]))
        left, got_val = p["qty"], 0.0
        for attempt in range(1, c["LIVE_EXIT_TRIES"] + 1):
            ltp = self.broker.ltp(inst)
            price = max(inst["tick"], round_tick(ltp * (1 - attempt * c["LIVE_SLIP_PCT"] / 100), inst["tick"], up=False))
            oid = self.broker.place(inst, "SELL", left, price, pid)
            got, avg, st = self.fill(oid, c["LIVE_FILL_SECONDS"])
            got_val += got * (avg or price)
            left -= got
            if left <= 0:
                break
        sold = p["qty"] - left
        with self.lock:
            if left <= 0:
                avg_out = got_val / p["qty"]
                p.update(status="closed", avg_out=avg_out, t_out=now_ist().isoformat(timespec="seconds"), exit_why=why,
                         pnl=(avg_out - p["avg_in"]) * p["qty"])
            else:
                p.update(qty=left, sold_part=sold)
            self.save()
        if left <= 0:
            self.note(f"🔴 <b>LIVE SOLD</b> {p['qty']} × {inst['label']} at ₹{p['avg_out']:,.2f} ({why})\n"
                      f"Result about <b>₹{p['pnl']:+,.0f}</b> before charges")
        else:
            self.note(f"🚨 <b>LIVE EXIT NOT FILLED</b>: {left} × {inst['label']} still open after {c['LIVE_EXIT_TRIES']} tries "
                      f"({why}). <b>Exit it in your broker app NOW.</b>")

    # ---- MCX crude futures price (for the crude chart; works with live trading off)
    def mcx_contract(self, sym="CRUDEOIL"):
        """Front-month MCX futures (crude: CRUDEOIL, gold: GOLDM); moves to the next month 2 days before expiry."""
        today = now_ist().date()
        rows = sorted((r for r in self.inst.load().get(sym + "_FUT", []) if (r["expiry"] - today).days >= 2),
                      key=lambda r: r["expiry"])
        if not rows:
            raise BrokerError(f"no MCX {MCX_FUT.get(sym, sym)} futures contract found")
        return rows[0]

    def mcx_ltp(self, sym="CRUDEOIL"):
        if not self.broker:
            raise BrokerError("no broker")
        c = self.mcx_contract(sym)
        return self.broker.ltp(c), c["label"]

    # ---- after a restart: hand open positions back to their bots
    def restore(self, bots):
        today = now_ist().date().isoformat()
        for p in self.open_positions():
            b = bots.get(p["sym"])
            if p["t"][:10] != today:
                self.note(f"🚨 LIVE position from {p['t'][:10]} still marked open: {p['qty']} × {p['inst']['label']}. "
                          "Intraday positions are usually closed by the broker; check your broker app and press Exit or Forget.")
                continue
            if b and b.trade is None:
                t = dt.datetime.fromisoformat(p["bot_t"])
                tr = {"side": p["side"], "t": t, "entry": p["spot"], "open": True, "sl": p["sl"], "tgt": p["tgt"],
                      "why": p["why"], "rs": 0}
                tr.update(b.saved_rules(p["rules"]) if p.get("rules") else b.default_rules(tr))
                b.trades.append(tr)
                b.trade = tr
            self.note(f"🔴 LIVE position restored after a restart: {p['qty']} × {p['inst']['label']}. The bot manages its exit again.")

    def keep(self, sym, bot_t, sl, rules):
        """The bot moved its stop or changed an exit rule: remember it, for a restart."""
        with self.lock:
            ch = False
            for p in self.open_positions(sym):
                if p["bot_t"] == bot_t and (p["sl"] != sl or p.get("rules") != rules):
                    p["sl"], p["rules"], ch = sl, rules, True
            if ch:
                self.save()

    def forget(self, pid):
        """Stop tracking a position the user closed in the broker app."""
        with self.lock:
            p = next((x for x in self.state["positions"] if x["id"] == pid and x["status"] == "open"), None)
            if not p:
                raise BrokerError("No such open live position")
            p.update(status="closed", exit_why="Closed in the broker app (forgotten)", t_out=now_ist().isoformat(timespec="seconds"),
                     pnl=0.0, avg_out=None)
            self.save()
        self.note(f"LIVE: stopped tracking {p['inst']['label']} (you closed it in the broker app)")

    def view(self):
        if self.broker and time.time() - self.status_t > 60:
            self.status_t = time.time()
            try:
                self.status_text = "connected, " + self.broker.check()
            except Exception as e:  # noqa
                self.status_text = f"not connected: {e}"
        with self.lock:
            s = json.loads(json.dumps(self.state, default=str))
        pend = s["pending"]
        if pend and now_ist() > dt.datetime.fromisoformat(pend["until"]):
            pend = None
        return {"broker": self.broker.name if self.broker else None, "status": self.status_text, "on": s["on"], "auto": s["auto"],
                "pending": pend, "open": [p for p in s["positions"] if p["status"] == "open"],
                "closed": [p for p in s["positions"] if p["status"] == "closed"][-10:][::-1], "today": self.today_stats(),
                "log": s["log"][:12], "mcx": bool(self.cfg.get("LIVE_MCX")),
                "login": self.broker.login_url() if isinstance(self.broker, Kite) else None,
                "kite_ok": bool(self.broker.token()) if isinstance(self.broker, Kite) else None}
