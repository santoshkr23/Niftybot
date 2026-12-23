"""Live orders through Zerodha (Kite Connect) or Dhan (DhanHQ v2). REAL MONEY.

Off unless LIVE_BROKER is set and live trading is switched on in the dashboard.
Only index options (NIFTY, BANKNIFTY, FINNIFTY, SENSEX). MCX crude stays off until LIVE_MCX=1 and you have checked
the quantity rules with your broker. Orders are LIMIT orders a little past the latest price. The bot exits by sending a
sell order and keeps trying until it is sold. A backup stop-loss order waits at the broker in case the bot or the server
goes down, but a fast market can jump past it, so keep the broker app handy.
"""
import base64
import csv
import datetime as dt
import hashlib
import io
import json
import logging
import math
import os
import queue
import socket
import threading
import time

import requests
# Brokers only accept orders from the static IP you registered (an IPv4 number). Many VPS also have IPv6, and
# then requests may leave over IPv6 and the broker answers "Invalid IP". So connect over IPv4 only (FORCE_IPV4=0 turns it off).
if os.environ.get("FORCE_IPV4", "1") != "0":
    try:
        import urllib3.util.connection as _u3
        _u3.allowed_gai_family = lambda: socket.AF_INET
    except Exception as _e:  # noqa  # never stop the bot over this
        logging.getLogger(__name__).warning("could not force IPv4: %s", _e)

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


LIVE_CAN = (1, 2, 5, 6, 7, 9, 10, 11, 12)      # strategies that may trade real money: they BUY options on an index.
# Not S3 (MCX crude / gold) and not S8 (sells options: big margin, unlimited loss).
LIVE_FUND_BUFFER = 0.03          # share of the account kept free for charges when sizing an order
LIVE_MAX_LOTS = 10               # most lots per real order that the Live page allows
LOTS_OFF = "real money is blocked for this index (0 lots on the Live page)"
# real-money day limits that can be changed on the Live page (they win over nifty-bot.env)
LIVE_LIMITS = {"LIVE_MAX_LOSS_DAY": ("Max loss a day (₹, all symbols)", 0, 10_000_000),
               "LIVE_MAX_LOSSES_ALL": ("Max losing trades a day (all symbols)", 0, 100),
               "LIVE_MAX_LOSSES_SYM": ("Max losing trades a day (per symbol)", 0, 50),
               "LIVE_DAY_TARGET": ("Day profit target (₹, stop after it)", 0, 10_000_000),
               "LIVE_MAX_TRADES_DAY": ("Max real trades a day", 0, 100)}
TOO_EARLY = "no new real buys before"
LIVE_START = (2, 6)              # the ones that do until you change it on the dashboard


_PUBLIC_IP = {}


def public_ip():
    """This server's public IPv4 as the internet sees it (cached 10 minutes)."""
    if time.time() - _PUBLIC_IP.get("at", 0) > 600:
        try:
            _PUBLIC_IP.update(ip=requests.get("https://api.ipify.org", timeout=5).text.strip()[:45], at=time.time())
        except Exception:  # noqa
            return "unknown"
    return _PUBLIC_IP["ip"]


class BrokerError(Exception):
    """sure=True: the broker answered and refused, so nothing was placed. Otherwise an order may still have gone through."""
    def __init__(self, msg, sure=False):
        super().__init__(msg)
        self.sure = sure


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

    def __init__(self, client_id, token, token_file=None):
        """token: from nifty-bot.env. Dhan tokens last 24 hours; renewed ones are kept in token_file until you put a
        different token in nifty-bot.env."""
        self.cid, self.token, self.token_file = client_id, token, token_file
        self.src = hashlib.sha256(token.encode()).hexdigest()
        self.until = self.jwt_end(token)
        if token and token_file:
            try:
                with open(token_file, encoding="utf-8") as f:
                    d = json.load(f)
                if d.get("src") == self.src and d.get("token"):
                    self.token, self.until = d["token"], self.jwt_end(d["token"])
            except (OSError, ValueError, AttributeError):
                pass

    @staticmethod
    def jwt_end(token):
        """When a token stops working (IST), read from the token itself; None if it can't be read."""
        try:
            p = token.split(".")[1]
            exp = json.loads(base64.urlsafe_b64decode(p + "=" * (-len(p) % 4)))["exp"]
            return dt.datetime.fromtimestamp(float(exp), IST).replace(tzinfo=None)
        except (IndexError, KeyError, TypeError, ValueError, OverflowError, OSError):
            return None

    def renew(self):
        """A new token for another 24 hours (only works while the current one is still active)."""
        r = requests.request("GET", self.BASE + "/RenewToken", headers=dict(self.h(), dhanClientId=self.cid), timeout=15)
        try:
            d = r.json()
        except ValueError:
            d = {}
        tok = d.get("accessToken") if isinstance(d, dict) else None
        if not r.ok or not tok:                        # never put the reply in the message: it could hold a token
            raise BrokerError(f"Dhan did not renew the token ({r.status_code})")
        self.token, self.until = tok, self.jwt_end(tok)
        if self.token_file:
            tmp = self.token_file + ".tmp"
            with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
                json.dump({"src": self.src, "token": tok}, f)
            os.replace(tmp, self.token_file)

    def keep_alive(self):
        """Renew in good time: outside market hours once 4 hours are used, in market hours only when it is about to end."""
        n = now_ist()
        if not self.until or n >= self.until:
            return False
        left = self.until - n
        market = n.weekday() < 5 and dt.time(9) <= n.time() < dt.time(15, 40)
        if left > (dt.timedelta(hours=1) if market else dt.timedelta(hours=20)):
            return False
        self.renew()
        return True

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
            d = d if isinstance(d, dict) else {}
            msg = f"Dhan {r.status_code}: {d.get('errorMessage') or d.get('remarks') or r.text[:150]}"
            if "invalid ip" in msg.lower():
                msg += (f". Dhan sees this server as {public_ip()}: that exact number must be the Primary IP in web.dhan.co"
                        " > DhanHQ Trading APIs > Static IP Setting, and the token must be made after saving it")
            raise BrokerError(msg,
                              sure=400 <= r.status_code < 500)
        return d

    def cash(self):
        d = self.call("GET", "/fundlimit")
        return float(d.get('availabelBalance') or d.get('availableBalance') or 0)

    def check(self):
        return f"available ₹{self.cash():,.0f}"

    def ltp(self, inst):
        d = self.call("POST", "/marketfeed/ltp", json={inst["exchange"]: [int(inst["key"])]})
        try:
            return float(d["data"][inst["exchange"]][str(inst["key"])]["last_price"])
        except (KeyError, TypeError, ValueError):
            raise BrokerError("Dhan: no price in reply")

    def place(self, inst, side, qty, price, tag, trigger=0):
        """LIMIT order, or a stop-loss limit order when trigger is given."""
        d = self.call("POST", "/orders", json={
            "dhanClientId": self.cid, "correlationId": tag[:25], "transactionType": side, "exchangeSegment": inst["exchange"],
            "productType": "INTRADAY", "orderType": "STOP_LOSS" if trigger else "LIMIT", "validity": "DAY",
            "securityId": str(inst["key"]), "quantity": int(qty), "price": float(price), "disclosedQuantity": 0,
            "triggerPrice": float(trigger), "afterMarketOrder": False})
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

    def find(self, tag):
        """Order id of today's order with this tag, or None if Dhan never got it."""
        d = self.call("GET", "/orders")
        if not isinstance(d, list):
            raise BrokerError("Dhan: no order book in reply")
        return next((str(x["orderId"]) for x in d if x.get("correlationId") == tag[:25]), None)

    def net_qty(self, inst):
        """Quantity of this contract held now in the intraday product (below 0 = sold short)."""
        d = self.call("GET", "/positions")
        if not isinstance(d, list):
            raise BrokerError("Dhan: no positions in reply")
        return sum(int(x.get("netQty") or 0) for x in d if str(x.get("securityId")) == str(inst["key"])
                   and x.get("exchangeSegment") == inst["exchange"] and x.get("productType") == "INTRADAY")

    def sells(self, inst):
        """Today's filled sells of this contract: [(order id, quantity, price, "YYYY-MM-DDTHH:MM:SS")], also those made in the app."""
        d = self.call("GET", "/trades")
        if not isinstance(d, list):
            raise BrokerError("Dhan: no trade book in reply")
        return [(str(x["orderId"]), int(x.get("tradedQuantity") or 0), float(x.get("tradedPrice") or 0),
                 str(x.get("exchangeTime") or x.get("createTime") or "").replace(" ", "T")[:19]) for x in d
                if str(x.get("securityId")) == str(inst["key"]) and x.get("exchangeSegment") == inst["exchange"]
                and x.get("transactionType") == "SELL" and x.get("productType", "INTRADAY") == "INTRADAY"]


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
            raise BrokerError(f"Zerodha {r.status_code}: {d.get('message') or r.text[:150]}", sure=400 <= r.status_code < 500)
        return d.get("data")

    def cash(self):
        d = self.call("GET", "/user/margins")
        return float(((d or {}).get('equity') or {}).get('net') or 0)

    def check(self):
        return f"available ₹{self.cash():,.0f}"

    def ltp(self, inst):
        k = f"{inst['exchange']}:{inst['key']}"
        d = self.call("GET", "/quote/ltp", params={"i": k})
        try:
            return float(d[k]["last_price"])
        except (KeyError, TypeError, ValueError):
            raise BrokerError("Zerodha: no price in reply")

    def place(self, inst, side, qty, price, tag, trigger=0):
        data = {"tradingsymbol": inst["key"], "exchange": inst["exchange"], "transaction_type": side,
                "order_type": "SL" if trigger else "LIMIT", "quantity": int(qty), "price": float(price), "product": "MIS",
                "validity": "DAY", "tag": tag[:20]}
        if trigger:
            data["trigger_price"] = float(trigger)
        d = self.call("POST", "/orders/regular", data=data)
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

    def find(self, tag):
        d = self.call("GET", "/orders")
        return next((str(x["order_id"]) for x in d or [] if x.get("tag") == tag[:20]), None)

    def net_qty(self, inst):
        d = self.call("GET", "/portfolio/positions")
        if not isinstance(d, dict) or not isinstance(d.get("net"), list):
            raise BrokerError("Zerodha: no positions in reply")
        return sum(int(x.get("quantity") or 0) for x in d["net"] if x.get("tradingsymbol") == inst["key"]
                   and x.get("exchange") == inst["exchange"] and x.get("product") == "MIS")

    def sells(self, inst):
        d = self.call("GET", "/trades")
        if not isinstance(d, list):
            raise BrokerError("Zerodha: no trade book in reply")
        return [(str(x["order_id"]), int(x.get("quantity") or x.get("filled") or 0), float(x.get("average_price") or 0),
                 str(x.get("fill_timestamp") or "").replace(" ", "T")[:19]) for x in d
                if x.get("tradingsymbol") == inst["key"] and x.get("exchange") == inst["exchange"]
                and x.get("transaction_type") == "SELL" and x.get("product") == "MIS"]


# ------------------------------------------------------------ Dhan keys added from the desktop app
def keys_path(data_dir):
    return os.path.join(data_dir, "dhan_keys.json")


def load_keys(data_dir):
    """(client id, token) saved from the desktop app, or None. They win over nifty-bot.env."""
    try:
        with open(keys_path(data_dir), encoding="utf-8") as f:
            d = json.load(f)
        return (d["client_id"], d["token"]) if d.get("client_id") and d.get("token") else None
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def save_keys(data_dir, cid, token):
    p = keys_path(data_dir)
    tmp = p + ".tmp"
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
        json.dump({"client_id": cid, "token": token, "at": now_ist().isoformat(timespec="seconds")}, f)
    os.replace(tmp, p)


def mask(cid):
    cid = str(cid or "")
    return ("•" * max(0, len(cid) - 4) + cid[-4:]) if cid else ""


# ------------------------------------------------------------ the live desk
class LiveDesk:
    """Places and tracks real orders. All broker calls run on one worker thread, so the price loop never waits."""

    def __init__(self, cfg, data_dir, send, broker=None, instruments=None, sleep=time.sleep):
        self.cfg, self.send, self.sleep = cfg, send, sleep
        self.path = os.path.join(data_dir, "live.json")
        self.lock = threading.RLock()
        self.q = queue.Queue()
        self.data_dir = data_dir
        name = (cfg.get("LIVE_BROKER") or "").lower()
        keys = load_keys(data_dir) if broker is None and name in ("", "dhan") else None
        self.keys_from = "app" if keys else "env"
        if broker is not None:
            self.broker = broker
        elif name == "dhan" or keys:
            cid, tok = keys or (cfg.get("DHAN_CLIENT_ID", ""), cfg.get("DHAN_ACCESS_TOKEN", ""))
            self.broker = Dhan(cid, tok, os.path.join(data_dir, "dhan_token.json"))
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
        self.due, self.told, self.last_tag = {}, {}, 0    # next try / last alert of a position (time.time()); last order tag
        self.token_t, self.maint_t = 0, time.time()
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

    def tells(self, who):
        """Telegram message for a changed setting? Not for the dashboard (TG_SETTINGS=1 sends them); it is always in the log."""
        return who != "dashboard" or bool(self.cfg.get("TG_SETTINGS"))

    def enabled(self):
        return bool(self.broker) and self.state["on"]

    def use_keys(self, cid, token):
        """New Dhan client id / token from the desktop app: saved on the server and used at once (no restart)."""
        if self.broker is not None and not isinstance(self.broker, Dhan):
            raise BrokerError(f"This bot uses {self.broker.name}. Its keys stay in nifty-bot.env")
        with self.lock:
            if self.active() and self.broker and cid != self.broker.cid:
                raise BrokerError("A live position is open: sell it before you switch to another Dhan account")
            save_keys(self.data_dir, cid, token)
            self.broker = Dhan(cid, token, os.path.join(self.data_dir, "dhan_token.json"))
            if self.inst is None:
                self.inst = Instruments(self.data_dir, "dhan")
            self.keys_from, self.status_t, self.token_t = "app", 0, 0
            self.told.pop("token", None)
        end = self.broker.until
        self.note(f"🔑 Dhan keys updated from the desktop app (client {mask(cid)})"
                  + (f". The token works until {end:%d %b %H:%M}" if end else ""))

    def strats(self):
        """Numbers of the strategies that trade real money."""
        v = self.state.get("strats")
        return sorted(n for n in (LIVE_START if v is None else v) if n in LIVE_CAN)

    def lots(self):
        """Lots per index for real orders. 0 = no real money on that index (its paper trades go on).
        Set on the Live page; until then LIVE_LOTS_<SYMBOL> or LIVE_LOTS from nifty-bot.env."""
        v = self.state.get("lots") or {}
        out = {}
        for sym in KITE_EXCH:
            n = v.get(sym)
            if not isinstance(n, int) or isinstance(n, bool):
                n = int(self.cfg.get(f"LIVE_LOTS_{sym}", self.cfg.get("LIVE_LOTS", 1)))
            out[sym] = max(0, min(LIVE_MAX_LOTS, n))
        return out

    def set_lots(self, sym, n, who="dashboard"):
        if sym not in KITE_EXCH:
            raise BrokerError(f"{sym} can't trade real money")
        if isinstance(n, bool) or not isinstance(n, int) or not 0 <= n <= LIVE_MAX_LOTS:
            raise BrokerError(f"Lots must be 0 to {LIVE_MAX_LOTS}")
        with self.lock:
            old = self.lots()[sym]
            if old and not n:                              # switching the index on again brings these lots back
                self.state["lots_was"] = dict(self.state.get("lots_was") or {}, **{sym: old})
            self.state["lots"] = dict(self.lots(), **{sym: n})
            self.save()
        self.note(f"🔴 {sym}: " + (f"real orders now {n} lot{'s' if n > 1 else ''}" if n else "real money BLOCKED (paper goes on)")
                  + f" ({who})", alert=self.tells(who))

    def limit(self, k):
        v = (self.state.get("limits") or {}).get(k)
        return v if isinstance(v, (int, float)) and not isinstance(v, bool) else self.cfg.get(k, 0)

    def set_limit(self, k, v, who="dashboard"):
        if k not in LIVE_LIMITS:
            raise BrokerError("unknown limit")
        _, lo, hi = LIVE_LIMITS[k]
        if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or not lo <= v <= hi:
            raise BrokerError(f"{LIVE_LIMITS[k][0]}: use {lo:,} to {hi:,}")
        v = int(v)
        with self.lock:
            self.state["limits"] = dict(self.state.get("limits") or {}, **{k: v})
            self.save()
        lab = LIVE_LIMITS[k][0]
        self.note(f"🔴 Real money: {lab} is now " + ("off" if not v else f"₹{v:,}" if "₹" in lab else str(v)) + f" ({who})", alert=self.tells(who))

    def start_time(self):
        """No new real buys before this time (set on the Live page, else LIVE_START_TIME)."""
        for v in ((self.state.get("limits") or {}).get("start"), self.cfg.get("LIVE_START_TIME"), "10:00"):
            try:
                return dt.time.fromisoformat(v)
            except (TypeError, ValueError):
                continue

    def set_start(self, v, who="dashboard"):
        try:
            t = dt.time.fromisoformat(v) if isinstance(v, str) and len(v) == 5 else None
        except ValueError:
            t = None
        if t is None or not dt.time(9, 15) <= t <= dt.time(15, 0):
            raise BrokerError("Start time: use 09:15 to 15:00, like 10:00")
        with self.lock:
            self.state["limits"] = dict(self.state.get("limits") or {}, start=f"{t:%H:%M}")
            self.save()
        self.note(f"🔴 Real money: no new buys before {t:%H:%M} ({who})", alert=self.tells(who))

    def day_stop(self, sym=None):
        """Why real trading is stopped for the rest of today by a day limit (all symbols, or this one), or None."""
        t, L = self.today_stats(), self.limit
        if L("LIVE_MAX_TRADES_DAY") and t["trades"] >= L("LIVE_MAX_TRADES_DAY"):
            return f"{t['trades']} real trades today (limit {L('LIVE_MAX_TRADES_DAY')})"
        if L("LIVE_MAX_LOSS_DAY") and -t["pnl"] >= L("LIVE_MAX_LOSS_DAY"):
            return f"₹{-t['pnl']:,.0f} lost today (limit ₹{L('LIVE_MAX_LOSS_DAY'):,.0f})"
        if L("LIVE_DAY_TARGET") and t["pnl"] >= L("LIVE_DAY_TARGET"):
            return f"day target reached: ₹{t['pnl']:,.0f} made today (target ₹{L('LIVE_DAY_TARGET'):,.0f})"
        if L("LIVE_MAX_LOSSES_ALL") and t["losses"] >= L("LIVE_MAX_LOSSES_ALL"):
            return f"{t['losses']} losing real trades today (limit {L('LIVE_MAX_LOSSES_ALL')})"
        if sym and L("LIVE_MAX_LOSSES_SYM") and t["by_sym"].get(sym, 0) >= L("LIVE_MAX_LOSSES_SYM"):
            return f"{t['by_sym'][sym]} losing real trades in {sym} today (limit {L('LIVE_MAX_LOSSES_SYM')} per symbol)"
        return None

    def set_strat(self, n, on, who="dashboard"):
        if n not in LIVE_CAN:
            raise BrokerError(f"Strategy {n} can't trade real money")
        with self.lock:
            self.state["strats"] = sorted(set(self.strats()) | {n} if on else set(self.strats()) - {n})
            self.save()
        self.note(f"🔴 Real money is now {'ON' if on else 'OFF'} for S{n} ({who}). Live strategies: "
                  + (", ".join(f"S{x}" for x in self.strats()) or "none"), alert=self.tells(who))

    def syms_off(self, n):
        """Indexes on which Strategy n places no real orders (switched off on the Live page; its paper trades go on)."""
        v = (self.state.get("strat_off") or {}).get(str(n))
        return [s for s in KITE_EXCH if s in v] if isinstance(v, list) else []

    def set_strat_sym(self, n, sym, on, who="dashboard"):
        if n not in LIVE_CAN or sym not in KITE_EXCH:
            raise BrokerError(f"S{n} can't trade real money on {sym}")
        with self.lock:
            off = set(self.syms_off(n)) - {sym} if on else set(self.syms_off(n)) | {sym}
            self.state["strat_off"] = dict(self.state.get("strat_off") or {}, **{str(n): sorted(off)})
            self.save()
        self.note(f"🔴 S{n} {sym}: real money {'ON' if on else 'OFF'} ({who})", alert=self.tells(who))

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

    def active(self, sym=None):
        """Open positions, and buys whose result isn't known yet."""
        with self.lock:
            return [p for p in self.state["positions"] if p["status"] in ("open", "entering") and (sym is None or p["sym"] == sym)]

    def lots_of(self, pkey):
        """Lots of the real trade this strategy holds now (0 = none)."""
        for p in self.open_positions():
            if p.get("pkey", p["sym"]) == pkey:
                return (p.get("bought") or p["qty"]) // max(1, p["inst"]["lot"])
        return 0

    def today_stats(self):
        day = now_ist().date().isoformat()
        with self.lock:
            rows = [p for p in self.state["positions"] if p["t"][:10] == day]
        done = [p for p in rows if p["status"] == "closed"]
        by_sym = {}
        for p in done:
            if p.get("pnl", 0) < 0:
                by_sym[p["sym"]] = by_sym.get(p["sym"], 0) + 1
        return {"trades": len(rows), "pnl": sum(p.get("pnl", 0) for p in done), "losses": sum(by_sym.values()), "by_sym": by_sym}

    def results(self):
        """Real results of each strategy: {number: {n, wins, pnl, today_n, today_pnl}}."""
        day, out = now_ist().date().isoformat(), {}
        with self.lock:
            rows = [p for p in self.state["positions"] if p["status"] == "closed"]
        for p in rows:
            if self.unpriced(p) > 0 and not self.result(p)[0]:
                continue                                   # result not known: neither a win nor a loss
            g = out.setdefault(p.get("strat", 1), {"n": 0, "wins": 0, "pnl": 0.0, "today_n": 0, "today_pnl": 0.0})
            v = p.get("pnl") or 0.0
            g["n"] += 1
            g["wins"] += v > 0
            g["pnl"] += v
            if p["t"][:10] == day:
                g["today_n"] += 1
                g["today_pnl"] += v
        return out

    def blocked(self, bot_name):
        """Reason a new live entry isn't allowed, or None."""
        c, t = self.cfg, self.today_stats()
        if not self.enabled():
            return "live trading is off"
        if bot_name not in KITE_EXCH:
            return f"live trading is not set up for {bot_name} (paper only)"
        if not self.lots().get(bot_name):
            return LOTS_OFF
        start = self.start_time()
        if now_ist().time() < start:
            return f"{TOO_EARLY} {start:%H:%M} (Live page)"
        if bot_name == "CRUDEOIL" and not c.get("LIVE_MCX"):
            return "live crude is off (LIVE_MCX=0)"
        if self.active(bot_name):
            return "already holding a live position here"
        end = getattr(self.broker, "until", None)
        if end and end < dt.datetime.combine(now_ist().date(), dt.time(15, 30)):
            return (f"the {self.broker.name} token stops at {end:%H:%M on %d %b}, before the market closes. "
                    "Put a new one in nifty-bot.env and restart")
        stop = self.day_stop(bot_name)
        if stop:
            return f"{stop}. Change it on the Live page"
        return None

    # ---- called by the bot (price thread): never waits for the broker
    def on_signal(self, bot, tr):
        n = getattr(bot, "strat", 1)
        if n not in self.strats() or bot.name not in KITE_EXCH or bot.name in self.syms_off(n):
            return
        why = self.blocked(bot.name)
        if why:
            if why not in ("live trading is off", LOTS_OFF) and not why.startswith(TOO_EARLY):
                self.note(f"LIVE: S{n} {bot.name} {tr['side']} not placed: {why}")
            return
        sig = {"sym": bot.name, "pkey": getattr(bot, "pkey", bot.name), "strat": n, "side": tr["side"], "t": tr["t"].isoformat(), "spot": tr["entry"], "sl": tr["sl"],
               "tgt": tr["tgt"], "why": tr["why"], "until": (now_ist() + dt.timedelta(seconds=self.cfg["LIVE_CONFIRM_SECONDS"])).isoformat()}
        if self.state["auto"]:
            self.q.put(("enter", sig, bot))
        else:
            with self.lock:
                self.state["pending"] = sig
                self.save()
            self.note(f"🔴 LIVE: S{n} {bot.name} BUY {tr['side']} ready. Press <b>Place LIVE order</b> on the dashboard within "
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
        b = bot_lookup(sig.get("pkey", sig["sym"]))
        if not b or not b.trade or b.trade["t"].isoformat() != sig["t"]:
            raise BrokerError("The bot's trade has already closed")
        if sig["sym"] in self.syms_off(sig.get("strat", 1)):
            raise BrokerError(f"S{sig.get('strat', 1)} {sig['sym']} is switched off for real money")
        why = self.blocked(sig["sym"])
        if why:
            raise BrokerError(why)
        self.q.put(("enter", sig, b))

    def ask_exit(self, ps, why):
        """Remember that these must be sold (also across a restart), then sell them on the worker thread."""
        with self.lock:
            for p in ps:
                p.setdefault("want_exit", why)
            if ps:
                self.save()
        for p in ps:
            self.q.put(("exit", p["id"], why))
        return len(ps)

    def on_exit(self, pkey, why):
        """pkey: the strategy that got out (NIFTY = S1, NIFTY-S2, ...). Another strategy's position isn't touched."""
        self.ask_exit([p for p in self.active() if p.get("pkey", p["sym"]) == pkey], why)

    def exit_now(self, pid, why="Exit pressed on the dashboard"):
        if not self.ask_exit([p for p in self.active() if p["id"] == pid], why):
            raise BrokerError("No such open live position")

    def exit_all(self, why="EXIT ALL pressed"):
        return self.ask_exit(self.active(), why)

    # ---- worker thread
    def worker(self):
        while True:
            if self.q.empty() and time.time() - self.maint_t > 2:
                try:
                    self.maintain()
                except Exception:  # noqa
                    log.exception("live maintenance")
            try:
                job = self.q.get(timeout=2)
            except queue.Empty:
                continue
            try:
                if job[0] == "maintain":
                    self.maintain()
                elif job[0] == "enter":
                    self.enter(job[1], job[2])
                elif job[0] == "exit":
                    self.exit(job[1], job[2])
            except Exception as e:  # noqa
                self.note(f"⚠️ LIVE error ({job[0]}): {e}")
            finally:
                self.q.task_done()

    def new_tag(self):
        """A tag no other order has, so an order can be found again when the broker's reply got lost."""
        with self.lock:
            self.last_tag = max(self.last_tag + 1, int(time.time() * 1000))
            return f"n{self.last_tag}"

    def locate(self, tag):
        """Order id of `tag` after a lost reply. None = the broker never got it. Raises if the broker can't be asked."""
        err = None
        for _ in range(3):                             # a fresh order can take a moment to show up in the order book
            self.sleep(1)
            try:
                oid, err = self.broker.find(tag), None
            except Exception as e:  # noqa
                oid, err = None, e
            if oid:
                return oid
        if err:
            raise BrokerError(f"can't tell if the order went through: {err}")
        return None

    def own(self, oid):
        """Remember an order of the bot, so it is never taken for a sell you made in the broker app."""
        with self.lock:
            ids = self.state.setdefault("oids", [])
            if oid not in ids:
                ids.append(oid)
                del ids[:-300]
        return oid

    def place(self, inst, side, qty, price, tag, **kw):
        """Place an order and return its id. If the reply is lost, look the order up instead of sending it again."""
        try:
            return self.own(self.broker.place(inst, side, qty, price, tag, **kw))
        except Exception as e:  # noqa
            if getattr(e, "sure", False):
                raise
            oid = self.locate(tag)
            if not oid:
                raise BrokerError(f"order not sent: {e}", sure=True)
            return self.own(oid)

    def final(self, oid):
        """Cancel what's left of an order and return its last status. Raises if it may still be working."""
        st, err = None, None
        for k in range(5):
            try:
                st = self.broker.status(oid)
                if st["state"] != "open":
                    return st
            except Exception as e:  # noqa
                err = e
            try:
                self.broker.cancel(oid)
            except Exception as e:  # noqa
                err = e
                log.warning("cancel %s: %s", oid, e)
            if k:
                self.sleep(1)
        raise BrokerError(f"order {oid} may still be working ({err or (st or {}).get('msg')})")

    def fill(self, oid, wait):
        """Poll an order until done or `wait` seconds; cancel what's left. Returns its last status."""
        for _ in range(max(1, int(wait))):
            try:
                st = self.broker.status(oid)
                if st["state"] != "open":
                    return st
            except Exception as e:  # noqa
                log.warning("order %s status: %s", oid, e)
            self.sleep(1)
        return self.final(oid)

    @staticmethod
    def inst_of(p):
        return dict(p["inst"], expiry=dt.date.fromisoformat(p["inst"]["expiry"]))

    def put(self, p, **kw):
        """Change a position and save it."""
        with self.lock:
            p.update(kw)
            self.save()

    def alarm(self, p, text, every=300):
        """Telegram alert about a position, at most one in `every` seconds."""
        if time.time() - self.told.get(p["id"], 0) >= every:
            self.told[p["id"]] = time.time()
            self.note(text)
        else:
            log.warning("LIVE: %s", text)

    # ---- buying
    def enter(self, sig, bot):
        c = self.cfg
        if bot.trade is None or bot.trade["t"].isoformat() != sig["t"]:
            self.note(f"LIVE: {sig['sym']} not placed: the bot's trade already closed")
            return
        why = self.blocked(sig["sym"])
        if not why and now_ist() > dt.datetime.fromisoformat(sig["until"]) + dt.timedelta(seconds=30):
            why = "too late, the signal has expired"
        if why:
            self.note(f"LIVE: {sig['sym']} not placed: {why}")
            return
        got = self.size(sig)
        if not got:
            return
        inst, price, lots = got
        qty = lots * inst["lot"]
        # saved before the order goes out, so a lost reply or a restart can't leave a position nobody watches
        p = {"id": f"{sig['sym']}-{int(time.time() * 1000)}", "sym": sig["sym"], "side": sig["side"],
             "pkey": sig.get("pkey", sig["sym"]), "strat": sig.get("strat", 1),
             "inst": dict(inst, expiry=inst["expiry"].isoformat()), "qty": qty, "want": qty, "avg_in": price,
             "t": now_ist().isoformat(timespec="seconds"), "status": "entering", "tag": self.new_tag(), "order_in": None,
             "spot": sig["spot"], "sl": sig["sl"], "tgt": sig["tgt"], "bot_t": sig["t"], "why": sig["why"]}
        with self.lock:
            self.state["positions"].append(p)
            self.save()
        try:
            self.put(p, order_in=self.place(inst, "BUY", qty, price, p["tag"]))
            st = self.fill(p["order_in"], c["LIVE_FILL_SECONDS"])
        except Exception as e:  # noqa
            if getattr(e, "sure", False):
                self.drop(p)
                raise
            self.alarm(p, f"⚠️ LIVE: not sure if BUY {qty} × {inst['label']} went through ({e}). The bot keeps checking. "
                          "Look in your broker app too.")
            return
        self.entered(p, st)
        t = bot.trade
        if p["status"] == "open" and (t is None or t["t"].isoformat() != sig["t"]):      # the bot got out while we were buying
            self.ask_exit([p], "The bot's trade closed while buying")
        if p["status"] == "open" and not p.get("want_exit"):
            self.backup(p)

    def size(self, sig):
        """Contract, limit price and lots that fit the money: the lots set on the Live page, fewer when the account
        is short, and a cheaper strike (ITM_STEPS in the money, then nearer, down to LIVE_MAX_OTM out of the money)
        when even 1 lot doesn't fit. None (with a note) when nothing fits."""
        c, sym, n = self.cfg, sig["sym"], now_ist()
        want = self.lots().get(sym, 0)
        rows = self.inst.load().get(sym, [])
        try:
            cash = self.broker.cash()
        except Exception as e:  # noqa
            cash = None
            log.warning("LIVE: funds check failed: %s", e)
        cap = c["LIVE_MAX_ORDER_RS"]
        budget = min(cap, cash * (1 - LIVE_FUND_BUFFER)) if cash is not None else cap    # a little kept for charges
        itm = int(c.get("ITM_STEPS", 0) or 0)
        steps = list(range(itm, -int(c.get("LIVE_MAX_OTM", 1)) - 1, -1)) if c.get("LIVE_FIT_STRIKE", True) else [itm]
        first, seen = None, set()
        for step in steps:
            inst = pick_contract(rows, sig["spot"], sig["side"], n.date(), n.time(), itm=step)
            if not inst:
                raise BrokerError(f"no {sym} {sig['side']} contract found")
            if inst["key"] in seen:                  # the edge of the strike list
                continue
            seen.add(inst["key"])
            ltp = self.broker.ltp(inst)
            if ltp <= 0:
                raise BrokerError("no price for the option")
            price = round_tick(ltp * (1 + c["LIVE_SLIP_PCT"] / 100), inst["tick"], up=True)
            one = price * inst["lot"]
            first = first or (inst, one)
            fit = min(want, int(budget // one))
            if fit >= 1:
                moved = inst["key"] != first[0]["key"]
                if moved or fit < want:
                    self.note(f"LIVE: {sym} fitted to the money (₹{budget:,.0f} usable): {fit} lot{'s' if fit > 1 else ''} of {inst['label']}"
                              + (f" instead of {first[0]['label']}" if moved else "") + (f", not {want}" if fit < want else "")
                              + f" (₹{one * fit:,.0f})")
                return inst, price, fit
        lim = "LIVE_MAX_ORDER_RS" if cash is None or cap <= cash * (1 - LIVE_FUND_BUFFER) else "the money in the account"
        self.note(f"LIVE: {sym} not placed: 1 lot of {first[0]['label']} costs ₹{first[1]:,.0f}, and even the cheaper strikes "
                  f"don't fit ₹{budget:,.0f} ({lim}{f' ₹{cap:,.0f}' if lim == 'LIVE_MAX_ORDER_RS' else f' ₹{cash:,.0f}'})")
        return None

    def drop(self, p):
        with self.lock:
            p["status"] = "dropped"
            self.state["positions"] = [x for x in self.state["positions"] if x["id"] != p["id"]]
            self.save()

    def entered(self, p, st):
        """The buy order is finished: an open position, or nothing."""
        label, got = p["inst"]["label"], st["filled"]
        if got <= 0:
            self.drop(p)
            self.note(f"⚠️ LIVE: {label} BUY not filled ({st['msg']}). Cancelled, no position.")
            return
        self.put(p, qty=got, bought=got, avg_in=st["avg"] or p["avg_in"], status="open")
        self.told.pop(p["id"], None)
        self.note(f"🔴 <b>LIVE BOUGHT</b> (S{p.get('strat', 1)}) {got} × {label} at ₹{p['avg_in']:,.2f}"
                  + (f" (only {got} of {p['want']} filled)" if got < p["want"] else "")
                  + f"\nThe bot exits it with the paper trade: spot SL {p['sl']:,.2f}, target {p['tgt']:,.2f}")

    # ---- backup stop-loss order at the broker
    def backup(self, p, moved=None):
        """A stop-loss sell order that waits at the broker, in case the bot or the server goes down. It sits further away
        than the bot's own stop, so normally the bot sells first and cancels it. moved: a new, higher trigger price."""
        inst = self.inst_of(p)
        if not self.cfg.get("LIVE_BACKUP_SL", True):
            return
        drop = min(max(abs(p["spot"] - p["sl"]) * 0.8, p["avg_in"] * 0.15), p["avg_in"] * 0.6)
        trig = moved or max(inst["tick"] * 2, round_tick(p["avg_in"] - drop, inst["tick"], up=False))
        price = max(inst["tick"], round_tick(trig * 0.9, inst["tick"], up=False))
        self.put(p, sl_tag=self.new_tag(), sl_trig=trig, sl_oid=None)
        try:
            self.put(p, sl_oid=self.place(inst, "SELL", p["qty"], price, p["sl_tag"], trigger=trig))
            self.sleep(1)
            st = self.broker.status(p["sl_oid"])
            if st["state"] in ("rejected", "cancelled") and not st["filled"]:
                raise BrokerError(st["msg"], sure=True)
        except Exception as e:  # noqa
            # only a refusal means there is no order; anything else is looked up by its tag later
            if getattr(e, "sure", False) and (not p["sl_oid"] or not str(e).startswith(self.broker.name)):
                self.put(p, sl_tag=None, sl_oid=None, sl_trig=None)
                self.note(f"⚠️ LIVE: {self.broker.name} did not take the backup stop-loss for {inst['label']} ({e}). "
                          "The bot still sells at its own stop, but nothing protects you if the bot goes down.")
            else:
                log.warning("backup stop: %s", e)
            return
        self.note(f"🛟 Backup stop-loss at {self.broker.name}{' moved up' if moved else ''}: sells {p['qty']} × {inst['label']} "
                  f"if the option falls to ₹{trig:,.2f}", alert=not moved)

    def watch(self, p):
        """Every few seconds: the option's price now (running profit on the Live page). Once the bot's stop has moved to the
        entry or past it, the backup stop follows it up, still a little further away, so the bot normally sells first."""
        inst = self.inst_of(p)
        try:
            px = self.broker.ltp(inst)
        except Exception as e:  # noqa
            log.info("live price %s: %s", inst["label"], e)
            return
        if px <= 0:
            return
        p["last_px"], p["px_t"] = px, now_ist().isoformat(timespec="seconds")
        d, now, old = 1 if p["side"] == "CE" else -1, p.get("spot_now"), p.get("sl_trig")
        if not (now and old and p.get("sl_tag")) or p.get("want_exit") or (p["sl"] - p["spot"]) * d < 0 or \
                time.time() < self.due.get("sl:" + p["id"], 0):
            return
        gap = max(0, (now - p["sl"]) * d)                  # index points left to the bot's stop; an option loses at most ~0.7 a point
        trig = round_tick((px - 0.7 * gap) * 0.95, inst["tick"], up=False)
        if trig < old * 1.05 or trig >= px:                # never down, and not for a small step
            return
        self.due["sl:" + p["id"]] = time.time() + 60
        self.clear_backup(p)                               # raises if it may still be working: then no second one is placed
        if p["qty"] <= 0:
            self.close(p, f"Backup stop-loss at {self.broker.name}")
            return
        self.backup(p, trig)
        if not p.get("sl_tag"):                            # refused: put the old one back
            self.backup(p, old)

    def book(self, p, st, price):
        """Count what a sell order sold."""
        n = min(st["filled"], p["qty"])
        if n:
            self.put(p, qty=p["qty"] - n, sold_part=p.get("sold_part", 0) + n,
                     sold_val=p.get("sold_val", 0) + n * (st["avg"] or price))

    def clear_backup(self, p):
        """Cancel the backup stop before selling, or it could sell a second time. Counts what it already sold.
        Raises if it may still be working."""
        if not p.get("sl_tag"):
            return
        oid = p.get("sl_oid") or self.locate(p["sl_tag"])
        if oid:
            p["sl_oid"] = self.own(oid)
            st = self.final(oid)
            if p["status"] == "open":
                self.book(p, st, p.get("sl_trig") or 0)
            elif st["filled"]:
                self.note(f"🚨 LIVE: the backup stop-loss sold {st['filled']} × {p['inst']['label']} although the position was "
                          "already closed. <b>Check your broker app NOW</b>: you may be short.")
        self.put(p, sl_tag=None, sl_oid=None)

    # ---- selling
    def close(self, p, why):
        gone = p.get("gone", 0)
        part, avg_out, pnl = self.result(p)
        self.put(p, status="closed", qty=p.get("bought") or p["qty"] + p.get("sold_part", 0) + gone, avg_out=avg_out, exit_why=why,
                 t_out=now_ist().isoformat(timespec="seconds"), pnl=pnl)
        self.due.pop(p["id"], None)
        self.due.pop("sl:" + p["id"], None)
        self.told.pop(p["id"], None)
        left = gone - p.get("gone_part", 0)
        extra = f"\nThe price of {left} sold in the broker app isn't known yet: the bot keeps looking." if left else ""
        if part:
            self.note(f"🔴 <b>LIVE SOLD</b> (S{p.get('strat', 1)}) {part} × {p['inst']['label']} at ₹{avg_out:,.2f} ({why})\n"
                      f"Result about <b>₹{p['pnl']:+,.0f}</b> before charges{extra}")
        else:
            self.note(f"LIVE: {p['inst']['label']} closed ({why}){extra}")

    def outside(self, p, held):
        """Part or all of it was sold in the broker app: only `held` is left."""
        gone = p["qty"] - max(0, held)
        self.put(p, qty=p["qty"] - gone, gone=p.get("gone", 0) + gone)
        self.price_sold(p)

    @staticmethod
    def result(p):
        """(quantity sold at a known price, average price, profit before charges)."""
        n = p.get("sold_part", 0) + p.get("gone_part", 0)
        val = p.get("sold_val", 0) + p.get("gone_val", 0)
        return n, val / n if n else None, val - p["avg_in"] * n if n else 0.0

    @staticmethod
    def unpriced(p):
        """Quantity sold in the broker app whose price isn't known yet."""
        return p.get("gone", 0) - p.get("gone_part", 0)

    def price_sold(self, p):
        """Look up what the quantity sold in the broker app was sold for. Returns the quantity found."""
        want = self.unpriced(p)
        if want <= 0:
            return 0
        try:
            rows = self.broker.sells(self.inst_of(p))
        except Exception as e:  # noqa
            log.warning("LIVE: trade book: %s", e)
            return 0
        n = val = 0
        with self.lock:
            mine, used = set(self.state.get("oids", [])), self.state.setdefault("out_used", {})
            seen = {}                                      # an order can fill in several trades
            for oid, qty, px, t in sorted(rows, key=lambda r: r[3]):
                before = seen.get(oid, 0)
                seen[oid] = before + qty
                if oid in mine or px <= 0 or (t and t < p["t"]):
                    continue
                k = min(seen[oid] - max(before, used.get(oid, 0)), want - n)
                if k > 0:
                    used[oid] = max(before, used.get(oid, 0)) + k
                    n, val = n + k, val + k * px
            if n:
                for oid in list(used)[:-100]:
                    del used[oid]
                p.update(gone_part=p.get("gone_part", 0) + n, gone_val=p.get("gone_val", 0) + val)
                self.save()
        return n

    def price_closed(self):
        """Closed today with a sell in the broker app that has no price yet: keep looking, so its profit or loss counts."""
        day = now_ist().date().isoformat()
        with self.lock:
            rows = [p for p in self.state["positions"] if p["status"] == "closed" and p["t"][:10] == day and self.unpriced(p) > 0]
        for p in rows:
            k = "px:" + p["id"]
            if time.time() < self.due.get(k, 0):
                continue
            p["px_try"] = p.get("px_try", 0) + 1
            self.due[k] = time.time() + min(300, 10 * p["px_try"])
            if self.price_sold(p):
                n, avg, pnl = self.result(p)
                self.put(p, avg_out=avg, pnl=pnl)
                self.note(f"🔴 LIVE: {n} × {p['inst']['label']} sold in the broker app at ₹{avg:,.2f}. "
                          f"Result about <b>₹{pnl:+,.0f}</b> before charges")

    def exit(self, pid, why):
        """Sell a position. When something goes wrong it stays marked and maintain() tries again until it is sold."""
        p = next((x for x in self.active() if x["id"] == pid), None)
        if not p:
            return
        why = p.setdefault("want_exit", why)
        if p["status"] == "entering":                      # still finding out what was bought; sold right after
            return
        try:
            self.sell(p, why)
        except Exception as e:  # noqa
            self.put(p, retry=p.get("retry", 0) + 1)
            self.due[pid] = time.time() + (5 if p["retry"] <= 12 else 15)
            self.alarm(p, f"🚨 <b>LIVE EXIT NOT FILLED</b>: {p['qty']} × {p['inst']['label']} still open ({why}): {e}\n"
                          "The bot keeps trying. <b>Check your broker app NOW.</b>")

    def sell(self, p, why):
        c, inst = self.cfg, self.inst_of(p)
        if p.get("sell_tag"):                              # an earlier sell whose result wasn't known
            oid = p.get("sell_oid") or self.locate(p["sell_tag"])
            if oid:
                self.book(p, self.final(self.own(oid)), p.get("sell_px", 0))
            self.put(p, sell_tag=None, sell_oid=None)
        self.clear_backup(p)
        if p.get("retry") and p["qty"] > 0:                # after any trouble: never sell more than is really held
            held = self.broker.net_qty(inst)
            if held < p["qty"]:
                self.outside(p, held)
        for attempt in range(1, c["LIVE_EXIT_TRIES"] + 1):
            if p["qty"] <= 0:
                break
            slip = c["LIVE_SLIP_PCT"]
            try:
                ltp = self.broker.ltp(inst)
                if ltp <= 0:
                    raise BrokerError("no price")
                p["last_px"] = ltp
            except Exception as e:  # noqa                 # no price: sell anyway, well below the last known one
                log.warning("exit price %s: %s", inst["label"], e)
                ltp, slip = p.get("last_px") or p["avg_in"], max(slip, 10)
            price = max(inst["tick"], round_tick(ltp * (1 - attempt * slip / 100), inst["tick"], up=False))
            self.put(p, sell_tag=self.new_tag(), sell_oid=None, sell_px=price)
            try:
                oid = self.place(inst, "SELL", p["qty"], price, p["sell_tag"])
            except Exception as e:  # noqa
                if getattr(e, "sure", False):              # refused: nothing is working at the broker
                    self.put(p, sell_tag=None)
                raise
            self.put(p, sell_oid=oid)
            st = self.fill(oid, c["LIVE_FILL_SECONDS"])
            self.book(p, st, price)
            self.put(p, sell_tag=None, sell_oid=None)
        if p["qty"] > 0:
            raise BrokerError(f"not filled in {c['LIVE_EXIT_TRIES']} tries")
        self.close(p, why)

    # ---- every few seconds: retries, backup stop, token
    @staticmethod
    def market_open(p):
        n = now_ist()
        return p["t"][:10] == n.date().isoformat() and dt.time(9, 15) <= n.time() <= (
            dt.time(23, 30) if p["sym"] in MCX_FUT else dt.time(15, 30))

    def maintain(self):
        self.maint_t = time.time()
        if not self.broker:
            return
        self.token_check()
        self.price_closed()
        with self.lock:
            rows = [p for p in self.state["positions"] if p["status"] in ("open", "entering") or p.get("sl_tag")]
        for p in rows:
            if not self.market_open(p) or time.time() < self.due.get(p["id"], 0):
                continue
            try:
                self.look_after(p)
            except Exception as e:  # noqa
                log.warning("LIVE %s: %s", p["id"], e)
                self.due[p["id"]] = time.time() + 10
                if p["status"] == "closed":
                    self.alarm(p, f"🚨 LIVE: can't cancel the backup stop-loss of {p['inst']['label']}: {e}\n"
                                  "<b>Cancel it in your broker app</b>, or it could sell again. The bot keeps trying.")

    def look_after(self, p):
        if p["status"] == "closed":                        # closed, but the backup stop may still be waiting
            self.clear_backup(p)
            return
        if p["status"] == "entering":
            oid = p.get("order_in") or self.locate(p["tag"])
            if not oid:
                self.drop(p)
                self.note(f"LIVE: the BUY of {p['inst']['label']} never reached {self.broker.name}. No position.")
                return
            p["order_in"] = oid
            self.entered(p, self.final(oid))
            if p["status"] == "open" and not p.get("want_exit"):
                self.backup(p)
        if p["status"] != "open":
            return
        if p.get("want_exit"):
            self.exit(p["id"], p["want_exit"])
            return
        self.due[p["id"]] = time.time() + 15
        if p.get("sl_tag"):
            p["sl_oid"] = p.get("sl_oid") or self.locate(p["sl_tag"])
            st = self.broker.status(p["sl_oid"]) if p["sl_oid"] else {"state": "cancelled", "msg": "not found"}
            if st["state"] != "open":
                self.clear_backup(p)
                if p["qty"] <= 0:
                    self.close(p, f"Backup stop-loss at {self.broker.name}")
                    return
                self.note(f"⚠️ LIVE: the backup stop-loss of {p['inst']['label']} is gone ({st['msg']}). "
                          "The bot still sells at its own stop.")
        # sold in the broker app? Then stop tracking and cancel the backup stop. Seen twice, so a slow reply can't fool us.
        p["short"] = p.get("short", 0) + 1 if self.broker.net_qty(self.inst_of(p)) < p["qty"] else 0
        if not p["short"]:
            self.watch(p)
        if p["short"] < 2:
            return
        p["short"] = 0
        self.clear_backup(p)
        held = self.broker.net_qty(self.inst_of(p))
        if p["qty"] > 0 and held < p["qty"]:
            self.outside(p, held)
        if p["qty"] <= 0:
            self.close(p, "Sold outside the bot" if p.get("gone") else f"Backup stop-loss at {self.broker.name}")
        else:
            self.note(f"LIVE: {p['inst']['label']}: {p['qty']} left, the rest was sold outside the bot.")
            self.backup(p, p.get("sl_trig"))

    def token_check(self):
        """Keep the Dhan token alive, and say so in time when it can't be renewed."""
        b = self.broker
        if not hasattr(b, "keep_alive") or time.time() - self.token_t < 600:
            return
        self.token_t, err = time.time(), None
        try:
            if b.keep_alive():
                self.status_t = 0
                self.note(f"{b.name} token renewed" + (f", works until {b.until:%d %b %H:%M}" if b.until else ""), alert=False)
        except Exception as e:  # noqa
            err = e
            log.warning("token: %s", e)
        left = b.until - now_ist() if b.until else None
        if self.state["on"] and left is not None and left < dt.timedelta(hours=16 if err else 3) and time.time() - self.told.get("token", 0) > 6 * 3600:
            self.told["token"] = time.time()
            self.note(f"🔑 The {b.name} token " + ("has ended" if left <= dt.timedelta(0) else f"ends at {b.until:%H:%M}")
                      + (f" and could not be renewed ({err})" if err else "") + ". Create a new one on web.dhan.co and add it in "
                      "the desktop app (Broker keys), or put it in nifty-bot.env as DHAN_ACCESS_TOKEN and restart the bot. Without a working token it can't buy or sell.")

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
            k = p.get("pkey", p["sym"])
            base = bots.get(p["sym"])
            b = base if k == p["sym"] else next((x for x in (base.all_bots() if base else []) if x.pkey == k), None)
            if p["t"][:10] != today:
                self.note(f"🚨 LIVE position from {p['t'][:10]} still marked open: {p['qty']} × {p['inst']['label']}. "
                          "Intraday positions are usually closed by the broker; check your broker app and press Exit or Forget.")
                continue
            if p.get("want_exit"):
                self.note(f"🔴 LIVE: still selling {p['qty']} × {p['inst']['label']} after a restart ({p['want_exit']}).")
                continue
            if b and b.trade is None:
                t = dt.datetime.fromisoformat(p["bot_t"])
                tr = {"side": p["side"], "t": t, "entry": p["spot"], "open": True, "sl": p["sl"], "tgt": p["tgt"],
                      "why": p["why"], "rs": 0}
                tr.update(b.saved_rules(p["rules"]) if p.get("rules") else b.default_rules(tr))
                b.trades.append(tr)
                b.trade = tr
            if not b:                                      # its strategy was switched off in nifty-bot.env
                self.note(f"🚨 LIVE: nobody manages {p['qty']} × {p['inst']['label']} (S{p.get('strat', 1)} is off in nifty-bot.env). "
                          "Press Exit now on the dashboard.")
                continue
            self.note(f"🔴 LIVE position restored after a restart: {p['qty']} × {p['inst']['label']}. The bot manages its exit again.")

    def keep(self, pkey, bot_t, sl, rules, px=None):
        """The bot moved its stop or changed an exit rule: remember it, for a restart. px = the index price now."""
        with self.lock:
            ch = False
            for p in self.open_positions():
                if p.get("pkey", p["sym"]) != pkey or p["bot_t"] != bot_t:
                    continue
                if px:
                    p["spot_now"] = px
                if p["sl"] != sl or p.get("rules") != rules:
                    p["sl"], p["rules"], ch = sl, rules, True
            if ch:
                self.save()

    def forget(self, pid):
        """Stop tracking a position the user closed in the broker app."""
        with self.lock:
            p = next((x for x in self.state["positions"] if x["id"] == pid and x["status"] in ("open", "entering")), None)
            if not p:
                raise BrokerError("No such open live position")
            if p["status"] == "open":                      # its price is looked up in the broker's trade book (price_closed)
                p["gone"] = p.get("gone", 0) + p["qty"]
            _, avg, pnl = self.result(p)
            p.update(status="closed", exit_why="Closed in the broker app", t_out=now_ist().isoformat(timespec="seconds"),
                     pnl=pnl, avg_out=avg, qty=p.get("bought") or p["qty"])
            self.due.pop(pid, None)
            self.save()
        self.q.put(("maintain",))                          # cancels its backup stop, which could otherwise still sell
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
        return {"broker": self.broker.name if self.broker else None, "status": self.status_text, "on": s["on"], "auto": s["auto"], "strats": self.strats(), "lots": self.lots(), "max_lots": LIVE_MAX_LOTS,
                "lots_was": s.get("lots_was") or {}, "strat_off": {n: self.syms_off(n) for n in LIVE_CAN},
                "limits": [{"key": k, "label": lab, "min": lo, "max": hi, "value": self.limit(k)} for k, (lab, lo, hi) in LIVE_LIMITS.items()],
                "day_stop": self.day_stop(), "start": f"{self.start_time():%H:%M}", "sym_stops": {s: self.day_stop(s) for s in KITE_EXCH if self.day_stop(s) and not self.day_stop()}, "can": list(LIVE_CAN), "results": self.results(),
                "pending": pend, "open": [p for p in s["positions"] if p["status"] in ("open", "entering")],
                "token_until": self.broker.until.isoformat() if getattr(self.broker, "until", None) else None,
                "client": mask(getattr(self.broker, "cid", "")), "keys_from": self.keys_from,
                "closed": [p for p in s["positions"] if p["status"] == "closed"][-10:][::-1], "today": self.today_stats(),
                "log": s["log"][:12], "mcx": bool(self.cfg.get("LIVE_MCX")),
                "login": self.broker.login_url() if isinstance(self.broker, Kite) else None,
                "kite_ok": bool(self.broker.token()) if isinstance(self.broker, Kite) else None}
