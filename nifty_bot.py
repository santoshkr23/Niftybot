#!/usr/bin/env python3
"""
Niftybot - server version of "CE/PE Option Buying Helper v14" (NIFTY, BANKNIFTY, FINNIFTY, SENSEX).

Reads live prices every second, builds 5-minute candles and sends Telegram alerts with a chart picture:
BUY CE / BUY PE, EXIT, trendline broken, a 3-minute status update and an expiry-day momentum alert.
Web dashboard (login): http://YOUR_SERVER_IP:8080, with 5m / 15m / 1H and an index switch.

Signal rules started from the Pine script: BIAS score from 6 checks (BIAS_THR), 4-check >= 3/4, market-type filter,
trigger (retest / VWAP / support / trendline), confirmation candle, room to target and a risk limit.
See README.md. Mechanical signals on the underlying, NOT financial advice.

  python3 nifty_bot.py            run live (waits for market hours)
  python3 nifty_bot.py --test     send a test Telegram message + chart (fake data)
  python3 nifty_bot.py --demo     fake data for all indices; dashboard if DASH_PASS is set
"""
import collections
import csv
import gzip
import html
import re
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
import datetime as dt
import hashlib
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

import broker
import stock_options
import stock_scan
import fundamentals
import ipo
import premarket

# ============================================================ settings
E = os.getenv
CFG = {
    "TELEGRAM_TOKEN": E("TELEGRAM_TOKEN", ""),
    "TELEGRAM_CHAT_ID": E("TELEGRAM_CHAT_ID", ""),
    "DASH_USER": E("DASH_USER", "admin"),
    "DASH_PASS": E("DASH_PASS", ""),              # dashboard disabled if empty
    "WEB_PORT": int(E("WEB_PORT", "8080")),
    "HTTPS_PORT": int(E("HTTPS_PORT", "8443")),          # encrypted port for the desktop app (0 = off)
    "DATA_DIR": E("DATA_DIR", os.path.dirname(os.path.abspath(__file__))),
    "POLL_SECONDS": float(E("POLL_SECONDS", "1")),
    "STATUS_MINUTES": float(E("STATUS_MINUTES", "3")),   # how often the status is checked
    # status message: "change" = only when side / state changes (at most every STATUS_GAP_MINUTES), "every", or "off"
    # quiet Telegram (default): only BUY calls, exits of called trades, trendline breaks (a move is coming) and good IPOs.
    # No status photos, news summaries, "stop moved" or "wait" messages. 0 = the old chatty behaviour
    "TG_QUIET": E("TG_QUIET", "1") == "1",
    "TG_SETTINGS": E("TG_SETTINGS", "0") == "1",      # 1 = Telegram message for each setting changed on the dashboard
    # TG_QUIET=1 (default): Telegram only for buy calls, exits, trendline breaks and good-IPO alerts; it overrides the two below
    "STATUS_MODE": "off" if E("TG_QUIET", "1") == "1" else E("STATUS_MODE", "change").strip().lower(),
    "STATUS_GAP_MINUTES": float(E("STATUS_GAP_MINUTES", "15")),
    "TG_REPEAT_MINUTES": float(E("TG_REPEAT_MINUTES", "120")),   # the exact same Telegram message is never sent twice in this time
    "TL_ALERT_GAP_MINUTES": float(E("TL_ALERT_GAP_MINUTES", "30")),   # trendline-broken alerts per symbol and line
    "FUT_SECONDS": 3,
    "SENSEX_SECONDS": float(E("SENSEX_SECONDS", "2")),   # how often SENSEX is fetched (Yahoo)
    "CHAIN_SECONDS": 30,
    "TF_MIN": 5,
    "HIST_CANDLES": 200,     # candles used for support/resistance + trendlines
    "PIVOT_LEN": 5,          # swing strength for support/resistance
    "TL_LEN": 8,             # swing strength for trendlines
    "TL_BUF_ATR": 0.25,
    "RETEST_BARS": 20,
    "S1_RETEST": E("S1_RETEST", "0") == "1",   # Strategy 1 "Retest" trigger (level broken, then retested)
    # enter on the trendline break itself (no retest needed)
    "TL_BREAK_ENTRY": E("TL_BREAK_ENTRY", "1") == "1",
    "TL_BREAK_BARS": 2,      # the break candle or up to N candles after it
    "TL_BREAK_MAX_ATR": 1.5, # don't chase: max distance from the line
    "RSI_UP": 50, "RSI_DN": 45,
    "PCR_BULL": 1.20, "PCR_BEAR": 1.00,
    "BIAS_THR": int(E("BIAS_THR", "5")),     # bias needs +5 (CE) / -5 (PE) out of BIAS_MAX
    "BIAS_MAX": 6,           # number of checks in the score
    "BB_LEN": 20, "BB_MULT": 2.0,            # Bollinger Bands: shown only, not part of the score
    "ST_FACTOR": 3.0, "ST_LEN": 10,
    "ADX_MIN": 18, "TREND_ADX": 22, "CHOP_HI": 61.8,
    "ZONE_PCT": 0.05,        # zone width % of price
    "COOL_BARS": 10,         # no same-side signal for N candles after a loss
    "EXIT_ON_FLIP": True,
    "LOTS": int(E("LOTS", "3")),
    # buy options this many strikes in the money (0 = ATM). Selling (Strategy 8) stays ATM.
    "ITM_STEPS": int(E("ITM_STEPS", "1")),
    "ITM_DELTA": float(E("ITM_DELTA", "0.6")),               # rough delta of that ITM option (paper estimate)
    # symbols with no new trades until a date (inclusive): "FINNIFTY:2026-12-17,SENSEX:2026-12-17"
    "PAUSE_SYMBOLS": {k.strip().upper(): dt.date.fromisoformat(v.strip()) for k, v in (x.split(":", 1) for x in
                      E("PAUSE_SYMBOLS", "FINNIFTY:2026-12-17,SENSEX:2026-12-17").split(",") if ":" in x)},
    # lots per symbol (others: LOTS). Risk limits (MAX_RISK, DH_MAX_RISK, ...) stay per 1 lot.
    "LOTS_BY": {k.strip().upper(): int(v) for k, v in (x.split("=") for x in
                E("LOTS_BY", "NIFTY=3,BANKNIFTY=3,FINNIFTY=3,SENSEX=3,CRUDEOIL=3,GOLD=3").split(",") if "=" in x)},
    "DELTA": 0.5, "MAX_RISK": float(E("MAX_RISK", "3000")),
    # paper trading: every signal becomes a simulated trade, no real orders
    "PAPER": E("PAPER", "1") == "1",
    "PAPER_CAPITAL": float(E("PAPER_CAPITAL", "1000000")),
    # pre-market report on Telegram: daily chart, RSI, levels, global cues, news mood (0 = off; /premarket any time)
    "PREMARKET": E("PREMARKET", "1") == "1",
    "PREMARKET_TIME": E("PREMARKET_TIME", "09:00"),
    "PREMARKET_SYMBOLS": [x.strip().upper() for x in E("PREMARKET_SYMBOLS", "NIFTY,BANKNIFTY").split(",") if x.strip()],
    # change this label to wipe the paper account once and start again with PAPER_CAPITAL (old file kept as paper.json.old-LABEL)
    "PAPER_RESET": E("PAPER_RESET", "2026-12-05 new strategy"),
    # ADD MONEY TO THE PAPER ACCOUNT (keeps all trades): "amount label". Added ONCE per label.
    # To add more later, change BOTH the amount and the label (e.g. "50000 2026-12-20"), push, pull and restart.
    # A PAPER_TOPUP line in nifty-bot.env on the VPS overrides this.
    "PAPER_TOPUP": E("PAPER_TOPUP", "100000 2026-12-11").strip(),
    "PAPER_COST": float(E("PAPER_COST", "60")),      # brokerage + taxes per trade (buy + sell), Rs, when PAPER_CHARGES=flat
    # zerodha = Zerodha's option charges on every paper trade (zerodha.com/charges, Dec 2026): Rs 20 an order, STT 0.15 %
    # of the sell premium, exchange 0.03553 % NSE / 0.0325 % BSE / 0.0418 % MCX (CTT 0.05 %), SEBI Rs 10 a crore,
    # stamp 0.003 % of the buy, GST 18 % on brokerage + exchange + SEBI. flat = PAPER_COST a trade
    "PAPER_CHARGES": E("PAPER_CHARGES", "zerodha").strip().lower(),
    "PAPER_EST_PREM_PCT": float(E("PAPER_EST_PREM_PCT", "0.6")),   # premium guess (% of spot) for EST trades, for charges
    "PAPER_SLIP": float(E("PAPER_SLIP", "0.5")),     # slippage in premium points, on the buy and again on the sell
    "PAPER_LTP_SECONDS": 120,
    "PAPER_STOCK_COST_PCT": float(E("PAPER_STOCK_COST_PCT", "0.12")),   # stock charges, % of value, on buy and on sell                        # option price older than this is not used
    # long-term chart screener (daily candles): NIFTY 200 + defence stocks
    "STOCK_SCAN": E("STOCK_SCAN", "1") == "1",
    "STOCK_SCAN_TIME": E("STOCK_SCAN_TIME", "16:15"),
    "IPO": E("IPO", "1") == "1",            # IPO panel: open IPOs scored against past IPOs (NSE + Yahoo data)
    "DEFENCE_EXTRA": E("DEFENCE_EXTRA", stock_scan.DEFENCE_EXTRA),
    # stock option ideas (paper test): 50-day average + daily MACD + volume, checked against news and results dates
    "OPT_SCAN": E("OPT_SCAN", "1") == "1",
    "OPT_SCAN_TIME": E("OPT_SCAN_TIME", "19:30"),
    "OPT_PE": E("OPT_PE", "0") == "1",                       # put ideas (much worse in the backtest)
    "OPT_MAX_RISK": float(E("OPT_MAX_RISK", "10000")),       # max estimated loss at SL for 1 lot, Rs
    "OPT_VOLUME": float(E("OPT_VOLUME", "1.5")),             # stock volume vs its 20-day average
    "OPT_TOP": int(E("OPT_TOP", "3")),                       # max ideas a day
    "SL_ATR_MIN": 1.0, "SL_BUF_ATR": 0.3, "RR": 2.0,
    "SCAN_SYMBOLS": E("SCAN_SYMBOLS", "RELIANCE=RELIANCE.NS,HDFCBANK=HDFCBANK.NS,ICICIBANK=ICICIBANK.NS,"
                      "SBIN=SBIN.NS,INFY=INFY.NS,TCS=TCS.NS"),
    "SYMBOLS": [x.strip().upper() for x in E("SYMBOLS", "NIFTY,BANKNIFTY,FINNIFTY,SENSEX,CRUDEOIL,GOLD").split(",") if x.strip()],
    "NEWS_MINUTES": 0.0 if E("TG_QUIET", "1") == "1" else float(E("NEWS_MINUTES", "30")),  # news summary on Telegram (0 = off; /news any time)
    "TG_COMMANDS": E("TG_COMMANDS", "1") == "1",        # /nifty /crude /news ... in Telegram
    "STATUS_SYMBOLS": [x.strip().upper() for x in E("STATUS_SYMBOLS", "NIFTY").split(",") if x.strip()],
    # expiry-day momentum ("bumper") alert
    "EXPIRY_ALERTS": E("EXPIRY_ALERTS", "1") == "1",
    "EXPIRY_FROM": dt.time(12, 30), "EXPIRY_TO": dt.time(15, 0),
    "EXPIRY_ADX": 20, "EXPIRY_MAX_ALERTS": 2,
    "SCAN_SECONDS": 60,
    "PSY_STEP": 100, "PSY_MAJOR": 500,
    "ENTRY_FROM": dt.time(10, 0), "ENTRY_TO": dt.time(15, 0), "LATE_FROM": dt.time(15, 0),
    "SQUARE_OFF": dt.time(15, 15),
    # ---- LIVE trading, REAL MONEY (off unless LIVE_BROKER is set and switched on in the dashboard)
    "LIVE_BROKER": E("LIVE_BROKER", "").strip().lower(),    # dhan or zerodha
    "DHAN_CLIENT_ID": E("DHAN_CLIENT_ID", ""), "DHAN_ACCESS_TOKEN": E("DHAN_ACCESS_TOKEN", ""),
    "KITE_API_KEY": E("KITE_API_KEY", ""), "KITE_API_SECRET": E("KITE_API_SECRET", ""),
    "LIVE_LOTS": int(E("LIVE_LOTS", "1")),
    # lots per index, e.g. LIVE_LOTS_NIFTY=2, LIVE_LOTS_SENSEX=0 (0 = no real money there). The Live page wins over these.
    **{f"LIVE_LOTS_{s}": int(E(f"LIVE_LOTS_{s}")) for s in ("NIFTY", "BANKNIFTY", "FINNIFTY", "SENSEX", "CRUDEOIL") if E(f"LIVE_LOTS_{s}", "").strip()},
    "LIVE_SLIP_PCT": float(E("LIVE_SLIP_PCT", "2")),        # limit price this far past the latest price
    "LIVE_FILL_SECONDS": int(E("LIVE_FILL_SECONDS", "15")), # then the rest is cancelled
    "LIVE_EXIT_TRIES": int(E("LIVE_EXIT_TRIES", "3")),
    "LIVE_MAX_TRADES_DAY": int(E("LIVE_MAX_TRADES_DAY", "5")),
    "LIVE_MAX_LOSS_DAY": float(E("LIVE_MAX_LOSS_DAY", "5000")),
    # more real-money day limits (0 = off); the Live page wins over these
    "LIVE_MAX_LOSSES_ALL": int(E("LIVE_MAX_LOSSES_ALL", "0")),
    "LIVE_MAX_LOSSES_SYM": int(E("LIVE_MAX_LOSSES_SYM", "0")),
    "LIVE_DAY_TARGET": float(E("LIVE_DAY_TARGET", "0")),
    "LIVE_MAX_ORDER_RS": float(E("LIVE_MAX_ORDER_RS", "50000")),
    # when 1 lot doesn't fit the money, try cheaper strikes: nearer the money, then up to this many out of the money
    "LIVE_FIT_STRIKE": E("LIVE_FIT_STRIKE", "1") == "1",
    "LIVE_START_TIME": E("LIVE_START_TIME", "10:00"),      # no new real buys before this (the Live page wins); paper goes on
    "LIVE_MAX_OTM": int(E("LIVE_MAX_OTM", "1")),
    "LIVE_CONFIRM_SECONDS": int(E("LIVE_CONFIRM_SECONDS", "120")),
    "LIVE_BACKUP_SL": E("LIVE_BACKUP_SL", "1") == "1",      # a stop-loss order also waits at the broker
    "LIVE_MCX": E("LIVE_MCX", "0") == "1",
    # crude chart from your broker's MCX futures price (1) or the WTI x USD/INR estimate (0)
    "MCX_FROM_BROKER": E("MCX_FROM_BROKER", "0") == "1",
    # ---- Strategy 2 (paper only): 15-min 20 EMA + VWAP pullback, and 15-min MACD cross
    "STRATEGY2": E("STRATEGY2", "1") == "1",
    # symbols Strategy 2 skips (60-day test: crude lost about Rs 40,000 on Strategy 2)
    "S2_SKIP": {x.strip().upper() for x in E("S2_SKIP", "CRUDEOIL,GOLD").split(",") if x.strip()},
    # Strategy 1 leaves these alone (MCX has its own Strategy 3)
    "S1_SKIP": {x.strip().upper() for x in E("S1_SKIP", "CRUDEOIL,GOLD,FINNIFTY").split(",") if x.strip()},
    # Strategy 3 (paper only): MCX range break. Range S3_FROM-S3_TO, entry on the first cross until S3_LAST.
    "STRATEGY3": E("STRATEGY3", "1") == "1",
    # Strategy 5: RSI low at support / high at resistance on 15-min candles (paper only)
    "STRATEGY5": E("STRATEGY5", "1") == "1",
    "S5_SYMBOLS": {x.strip().upper() for x in E("S5_SYMBOLS", "GOLD,CRUDEOIL,NIFTY,BANKNIFTY,SENSEX").split(",") if x.strip()},
    "S5_RSI_LO": float(E("S5_RSI_LO", "35")),
    "S5_RSI_HI": float(E("S5_RSI_HI", "65")),
    "S5_NEAR": float(E("S5_NEAR", "0.3")),      # how close (ATR) the low must come to support
    "S5_LOOK": int(E("S5_LOOK", "40")),         # support / resistance from this many 15-min candles
    "S5_RR": float(E("S5_RR", "2")),
    # Strategy 6: opening-range breakout and Strategy 7: 20-day level breakout (day-trader-skill repo), paper only
    "STRATEGY6": E("STRATEGY6", "1") == "1",
    "S6_SYMBOLS": {x.strip().upper() for x in E("S6_SYMBOLS", "NIFTY,BANKNIFTY,SENSEX").split(",") if x.strip()},
    "ORB_MIN": int(E("ORB_MIN", "15")),
    "S6_SL_PCT": float(E("S6_SL_PCT", "0.2")),             # S6 stop at most this % of the index from the entry. 0 = middle of the range
    "S6_RR": float(E("S6_RR", "2")),
    "STRATEGY7": E("STRATEGY7", "1") == "1",
    "S7_SYMBOLS": {x.strip().upper() for x in E("S7_SYMBOLS", "NIFTY,BANKNIFTY,SENSEX").split(",") if x.strip()},
    "S7_ATR": float(E("S7_ATR", "1.5")),
    "S7_RR": float(E("S7_RR", "2")),
    "S3_SYMBOLS": {x.strip().upper() for x in E("S3_SYMBOLS", "CRUDEOIL,GOLD").split(",") if x.strip()},
    "S3_FROM": dt.time(*map(int, E("S3_FROM", "16:00").split(":"))),
    "S3_TO": dt.time(*map(int, E("S3_TO", "18:30").split(":"))),
    "S3_LAST": dt.time(*map(int, E("S3_LAST", "22:00").split(":"))),
    "S3_RR": float(E("S3_RR", "1.5")),
    "S3_CONFIRM": E("S3_CONFIRM", "1") == "1",             # S3 signal = a finished 15-min candle closing past the range
                                                         # with RSI past 50, MACD above its signal line and close past
                                                         # VWAP; buy when price goes past its high / low; stop = its
                                                         # low / high. 0 = old rule (enter on the cross, stop = range)
    "S3_SL_PTS": float(E("S3_SL_PTS", "0")),               # extra points beyond the 15-min signal candle's low / high
    "S3_MAX_DAY": int(E("S3_MAX_DAY", "2")),               # S3 entries a day (a re-entry needs a new signal candle)
    "S3_MAX_RISK": float(E("S3_MAX_RISK", "0")),           # Rs at the stop for 1 lot; 0 = no limit
    "S2_MIN_RISK_ATR": float(E("S2_MIN_RISK_ATR", "0.5")),   # stop closer than this x ATR(15m) = skip
    "S2_MAX_TGT_ATR": float(E("S2_MAX_TGT_ATR", "3")),       # target further than this x ATR(15m) = skip
    "S2_MAX_IV": float(E("S2_MAX_IV", "30")),                # ATM option IV above this = skip (where NSE gives it)
    "S2_MAX_SPREAD_PCT": float(E("S2_MAX_SPREAD_PCT", "2")),  # bid-ask spread above this % of the price = skip
    "MAX_LOSSES_DAY": 2,                                     # per symbol
    # Strategy 1 waits for a pause after its signal: a small-body candle (doji) that holds the move, then enters when
    # a later candle closes past that candle's high (CE) / low (PE). A close back past the signal candle = fake, cancelled.
    "S1_PAUSE": E("S1_PAUSE", "1") == "1",
    "S1_PAUSE_BODY": float(E("S1_PAUSE_BODY", "0.3")),       # pause candle body <= this x its range
    "S1_PAUSE_WAIT": int(E("S1_PAUSE_WAIT", "3")),           # candles to wait for the pause (3 = 15 min)
    "S1_PAUSE_GO": int(E("S1_PAUSE_GO", "2")),               # candles after the pause for the move (2 = 10 min)
    "S1_SL_TF": int(E("S1_SL_TF", "15")),          # S1 stop at the 15-min candle the breakout happens in:
    "S1_SL_AT": E("S1_SL_AT", "mid").strip().lower(),  # mid = halfway between its high and low; low = its low (PE: high)
    "S1_SL_PTS": float(E("S1_SL_PTS", "0")),      # extra points past that low / high; -1 = the old ATR / box stops
    "S1_PAUSE_SL": E("S1_PAUSE_SL", "pause").strip().lower(),  # pause = stop past the pause candle; signal = keep the signal's stop
    # Strategy 1 news gate: headline mood (same words as /news) decides what Strategy 1 may take.
    #   news bullish (mood >= S1_NEWS_MIN)  -> every CE trigger allowed, PE off
    #   news bearish (mood <= -S1_NEWS_MIN) -> every PE trigger allowed, CE off
    #   no clear news                       -> only trendline and Fibonacci triggers, both sides
    "S1_NEWS": E("S1_NEWS", "1") == "1",
    "S1_NEWS_MIN": int(E("S1_NEWS_MIN", "2")),
    "S1_NEWS_MINUTES": float(E("S1_NEWS_MINUTES", "10")),      # how often the mood is re-read
    "S1_FIB": E("S1_FIB", "1") == "1",                          # Fibonacci 50-61.8% pullback trigger
    "FIB_MIN_ATR": float(E("FIB_MIN_ATR", "3")),                # today's swing must be at least this many ATR
    # all symbols together: no new trade today after this many losing trades or this much lost (0 = off)
    "MAX_LOSSES_ALL": int(E("MAX_LOSSES_ALL", "10")),
    "MAX_LOSS_RS_DAY": float(E("MAX_LOSS_RS_DAY", "10000")),
    # day target: once today's closed result (all symbols) reaches this, no new trades today - keep the profit. 0 = off
    "DAY_TARGET_RS": float(E("DAY_TARGET_RS", "10000")),
    # every strategy: close the trade once it is up about this much a lot (spot points x DELTA x lot size). 0 = off
    "TP_RS_LOT": float(E("TP_RS_LOT", "2500")),
    # Strategy 8 (paper only): Strategy 1's signals SOLD instead of bought (bullish signal = sell the ATM PE)
    "STRATEGY8": E("STRATEGY8", "1") == "1",
    # Strategy 9 (paper only): SCALPING on 1-minute candles built from live prices
    "STRATEGY9": E("STRATEGY9", "1") == "1",
    # Groww ORB (Backtested by Groww, NIFTY Jan 2020 - Sep 2026): 1-min closes past the opening range, stop = the other
    # side of the range on a 1-min close, no target, out at square-off, one trade a day per setup
    "STRATEGY10": E("STRATEGY10", "1") == "1",           # 60-min range breakout: range > 0.5 % of the open, entry before 12:00
    "STRATEGY11": E("STRATEGY11", "1") == "1",           # 30-min range retest: range <= 0.5 %, entry within 60 min of the first break
    "STRATEGY12": E("STRATEGY12", "1") == "1",           # 5-min range reversal: entry before 12:00
    "GROWW_SYMBOLS": {x.strip().upper() for x in E("GROWW_SYMBOLS", "NIFTY,BANKNIFTY,FINNIFTY,SENSEX").split(",") if x.strip()},
    "GROWW_PCT": float(E("GROWW_PCT", "0.5")),           # range size split, % of the day's open
    "GROWW_NOON": dt.time(*map(int, E("GROWW_NOON", "12:00").split(":"))),
    "GROWW_RETEST_MIN": int(E("GROWW_RETEST_MIN", "60")),
    # SL lock (paper and real money): once the trade is up SL_LOCK_AT Rs a lot (estimate: spot points x DELTA x lot size),
    # the stop moves to lock SL_LOCK_KEEP Rs a lot and sells on a touch. 0 = off. Can be changed on the dashboard
    "SL_LOCK_AT": float(E("SL_LOCK_AT", "2500")),
    "SL_LOCK_KEEP": float(E("SL_LOCK_KEEP", "250")),
    "SL_LOCK_STRATS": {int(x) for x in E("SL_LOCK_STRATS", "10,11").split(",") if x.strip().isdigit()},   # only 10, 11, 12
    # profit lock of S10, S11 and S12 (paper and real): the whole trade goes above this profit in Rs -> the stop locks it. 0 = off
    "PROFIT_LOCK": float(E("PROFIT_LOCK", "10000")),
    "S10_STOP": E("S10_STOP", "far").strip().lower(),      # first stop of S10: "far" = other side of its 60-min range, "mid" = its middle
    "S9_SYMBOLS": {x.strip().upper() for x in E("S9_SYMBOLS", "NIFTY,BANKNIFTY").split(",") if x.strip()},
    "S9_RR": float(E("S9_RR", "0")),                         # 0 = no fixed target: the stop trails each candle
    "S9_MAX_RISK_PCT": float(E("S9_MAX_RISK_PCT", "0.12")),  # stop further than this % of price = skip
    "S9_MAX_MIN": int(E("S9_MAX_MIN", "0")),                 # out after this many minutes (0 = no time exit)
    "S9_MAX_TRADES": int(E("S9_MAX_TRADES", "8")),           # per symbol per day
    "S9_COOL_MIN": int(E("S9_COOL_MIN", "3")),               # wait after an exit
    "S9_ALERTS": E("S9_ALERTS", "0") == "1",
    "S9_RSI_LO": float(E("S9_RSI_LO", "50")),               # CE needs RSI 50-75 on 1-min (PE: 25-50)
    "S9_RSI_HI": float(E("S9_RSI_HI", "75")),
    "S9_MIN_ADX": float(E("S9_MIN_ADX", "18")),               # no scalps when the 5-min ADX is below this (choppy)
    "S9_MIN_HIST_PCT": float(E("S9_MIN_HIST_PCT", "0.002")),  # MACD histogram at least this % of price (weak = skip)
    "S9_BOOK_MIN_PCT": float(E("S9_BOOK_MIN_PCT", "0.03")),   # book profit only once this % past the entry (covers costs)                 # Telegram for every scalp (off: dashboard only)
    "S8_SYMBOLS": {x.strip().upper() for x in E("S8_SYMBOLS", "NIFTY,BANKNIFTY,SENSEX").split(",") if x.strip()},
    "SELL_MARGIN_PCT": float(E("SELL_MARGIN_PCT", "12")),   # paper margin for a sold option, % of spot x quantity
    # after the daily stop / day target: setups still go to Telegram as info (no trade, no paper). 0 = silent
    "STOP_ALERTS": E("STOP_ALERTS", "1") == "1",
    # trailing stop-loss in Rs for 1 trade: "profit:locked" steps; above the last step every extra TRAIL_ROUND
    # of profit locks TRAIL_ROUND more. Profit = spot points x DELTA x lot x LOTS.
    "TRAIL": E("TRAIL", "1") == "1",
    # exits: "trail" = no fixed target, the stop keeps trailing (target shown only as the 1:2 level); "target" = old 1:2 exit
    "EXIT_MODE": E("EXIT_MODE", "trail").strip().lower(),
    # candle trail: starts once the trade has moved N x its risk (99 = off; it cut winners in the 60-day test). After a
    # resistance breaks, the stop still trails under the last 2 candles.
    "TRAIL_START_R": float(E("TRAIL_START_R", "99")),
    "TRAIL_BARS": int(E("TRAIL_BARS", "3")),                # stop under the lowest low (CE) of the last N 5-min candles
    "STRETCH_ATR": float(E("STRETCH_ATR", "99")),           # price this many ATR past VWAP = stretched (99 = off) ...
    "STRETCH_LOCK": float(E("STRETCH_LOCK", "0.9")),        # ... then lock 90% of the open profit
    # resistance from the last 2 days (CE: their highs, PE: their lows): book 100% at the further one (where the earlier
    # fall started); at the nearer one only tighten the stop (under the last 2 candles)
    "BOOK_LEVELS": E("BOOK_LEVELS", "1") == "1",
    # Strategy 1 exits: "res" = target is the next resistance (15-min / 1-hr swing high, yesterday's / 2-days-ago high;
    # PE: support). Halts there -> book; breaks it -> stay in with a tight stop. Anything else = EXIT_MODE above.
    "S1_EXIT": E("S1_EXIT", "res").strip().lower(),
    "RES_MIN_R": float(E("RES_MIN_R", "1")),                # a target level must be at least 1 x the risk away
    "RE_LOT_PCT": float(E("RE_LOT_PCT", "50")),
    # box cross (Strategy 1): the last BOX_BARS 5-min candles (24 = 2 hours, same day) sit in a box no taller than BOX_MAX
    # x the average candle before it -> BUY CE the moment price crosses the box high (PE: low), SL = other side, target
    # BOX_RR x risk. In the 60-day test it added +Rs 44k to Strategy 1 (crude lost on it: off there).
    "BOX_RULE": E("BOX_RULE", "1") == "1",
    "BOX_BARS": int(E("BOX_BARS", "24")),
    "BOX_MAX": float(E("BOX_MAX", "8")),
    "BOX_RR": float(E("BOX_RR", "2")),
    "BOX_MAX_RISK": float(E("BOX_MAX_RISK", "0")),         # Rs at the stop for 1 lot; 0 = no limit
    "BOX_SKIP": {x.strip().upper() for x in E("BOX_SKIP", "CRUDEOIL").split(",") if x.strip()},             # re-entry after a booked level breaks: % of LOTS (min 1 lot)
    # day-high / day-low fake-out re-entry (Strategy 1): a candle pokes above the day high and closes back below;
    # BUY CE in a following candle when price gets back above VWAP and EMA 9/21 (or breaks the day high again)
    "S1_FIRST_ONLY": E("S1_FIRST_ONLY", "1") == "1",   # S1 = only the first break of the day high / low (no box, retest,
                                                       # trendline, re-entry); exit only at the stop-loss or square-off
    "S1_MAX_DAY": int(E("S1_MAX_DAY", "2")),
    "S1_BOX": E("S1_BOX", "1") == "1",                # also box breaks (first-break-only mode): the candle breaking the box
                                                     # is the signal; buy when the next candle goes past its high / low
    "S1_BREAKEVEN_R": float(E("S1_BREAKEVEN_R", "0")),  # once price is this many R in profit, the S1 stop moves to the
                                                         # entry, once; 0 = off (the Fibonacci steps below do it at R1)
    "S1_FIB_STEPS": E("S1_FIB_STEPS", "1") == "1",       # S1 stop steps at yesterday's Fibonacci pivots: R1 -> entry,
                                                         # R2 -> R1, R3 -> R2 ... (PE: S1, S2 ...)          # at most this many S1 entries a day; none after one stop-loss
    "DH_RULE": E("DH_RULE", "0") == "1",      # off: lost Rs 78k in the 100-day test (Jul-Dec 2026)
    "DH_BARS": int(E("DH_BARS", "1")),                      # candles after the first break in which the entry may come
    "DH_MAX_RISK": float(E("DH_MAX_RISK", "6000")),         # Rs at the stop for 1 lot (stop = breaking candle low)
    "DH_MACD": E("DH_MACD", "1") == "1",                    # CE needs the 15-min MACD above its signal (PE: below)
    "DH_TREND": E("DH_TREND", "0") == "1",                  # CE also needs EMA 9 above EMA 21 (PE: below)
    # gold lost on the day-high rule (-Rs 16k) and on Strategy 2 (-Rs 7.7k) in the 60-day test: off there by default
    "DH_SKIP": {x.strip().upper() for x in E("DH_SKIP", "GOLD").split(",") if x.strip()},
    "TRAIL_STEPS": E("TRAIL_STEPS", "2000:500,2500:750,3000:1200,4000:3000"),
    "TRAIL_ROUND": float(E("TRAIL_ROUND", "500")),
    "STRIKE_STEP": 50,
}

OPEN_T, CLOSE_T = dt.time(9, 15), dt.time(15, 30)
OR_END = dt.time(9, 30)      # opening range 09:15-09:30
T = lambda h, m=0: dt.time(h, m)
# trading sessions (IST)
SESS_EQ = {"open": OPEN_T, "close": CLOSE_T, "or_end": OR_END, "entry_from": T(10), "entry_to": T(15),
           "late": T(15), "sqoff": T(15, 15), "exp_from": T(12, 30), "exp_to": T(15)}
# MCX (crude, gold): new trades only from MCX_ENTRY_FROM (16:00), when the US session moves the price
_mf = [int(x) for x in os.environ.get("MCX_ENTRY_FROM", "16:00").split(":")]
SESS_MCX = {"open": T(9), "close": T(23, 55), "or_end": T(9, 15), "entry_from": T(*_mf), "entry_to": T(23, 0),
            "late": T(23, 0), "sqoff": T(23, 20), "exp_from": None, "exp_to": None}


def mcx_close(d):
    """MCX energy closes 23:55 while the US is on winter time (Nov-Mar), else 23:30."""
    return T(23, 55) if d.month in (11, 12, 1, 2, 3) else T(23, 30)


# Index settings. Lot sizes change from time to time - verify on NSE/BSE.
# psy = psychological step (Pine auto: >50000 -> 500, >20000 -> 100), cheap = max premium for the expiry alert.
INSTRUMENTS = {
    "NIFTY": {"nse_index": "NIFTY 50", "oc": "NIFTY", "yahoo": "^NSEI", "step": 50, "lot": 65,
              "psy": 100, "psy_major": 500, "cheap": 30},
    "BANKNIFTY": {"nse_index": "NIFTY BANK", "oc": "BANKNIFTY", "yahoo": "^NSEBANK", "step": 100, "lot": 30,
                  "psy": 500, "psy_major": 1000, "cheap": 80},
    "FINNIFTY": {"nse_index": "NIFTY FINANCIAL SERVICES", "oc": "FINNIFTY", "yahoo": "NIFTY_FIN_SERVICE.NS",
                 "step": 50, "lot": 60, "psy": 100, "psy_major": 500, "cheap": 30},
    "SENSEX": {"nse_index": None, "oc": None, "yahoo": "^BSESN", "step": 100, "lot": 20,
               "psy": 500, "psy_major": 1000, "cheap": 80, "expiry_weekday": 3},   # BSE weekly expiry: Thursday
    # MCX crude oil (Rs/barrel). No free MCX feed: price = WTI crude (CL=F) x USD/INR, close to MCX but not exact.
    "CRUDEOIL": {"nse_index": None, "oc": None, "yahoo": "CL=F", "fx": "USDINR=X", "step": 50, "lot": 100,
                 "psy": 100, "psy_major": 500, "cheap": 30, "sess": SESS_MCX, "news": "crude"},
    # MCX gold (Rs per 10 g). No free MCX feed: COMEX gold (GC=F, $/oz) x USD/INR / 31.1035 x 10 x 1.06 (import duty),
    # close to MCX but not exact. lot 10 = GOLDM (100 g: Rs 10 per Rs 1 move); 1 kg GOLD = GOLD_LOT=100. Paper only.
    "GOLD": {"nse_index": None, "oc": None, "yahoo": "GC=F", "fx": "USDINR=X", "mult": 10 / 31.1035 * 1.06,
             "step": int(os.environ.get("GOLD_STEP", "500")), "lot": int(os.environ.get("GOLD_LOT", "10")),
             "psy": 500, "psy_major": 1000, "cheap": 100, "sess": SESS_MCX, "news": "gold",
             "src": "COMEX gold × USD/INR (estimate)"},
}
for _k, _v in INSTRUMENTS.items():
    _v["lots"] = CFG["LOTS_BY"].get(_k, CFG["LOTS"])
    _v.setdefault("sess", SESS_EQ)
    _v.setdefault("news", "market")
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))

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
        self.exp = {}            # symbol -> (day, expiry string)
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

    def spots(self):
        """Last price of every NSE index in one request."""
        return {r.get("index"): float(r["last"]) for r in (self.get("/api/allIndices") or {}).get("data", [])
                if r.get("last") not in (None, "", "-")}

    def futures(self, sym):
        best = None
        for st in (self.get("/api/quote-derivative", {"symbol": sym}) or {}).get("stocks", []):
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
                "vwap": float(ti["vwap"]) if ti.get("vwap") else None}

    def option_chain(self, sym):
        today = now_ist().date()
        rows, spot, expiry = None, None, None
        if self.exp.get(sym, (None,))[0] != today:
            info = self.get("/api/option-chain-contract-info", {"symbol": sym})
            exps = (info or {}).get("expiryDates") or []
            if exps:
                self.exp[sym] = (today, exps[0])
        expiry = self.exp.get(sym, (None, None))[1]
        if expiry:
            d = self.get("/api/option-chain-v3", {"type": "Indices", "symbol": sym, "expiry": expiry})
            rec = (d or {}).get("records", {})
            rows, spot = rec.get("data"), rec.get("underlyingValue")
        if not rows:
            rec = (self.get("/api/option-chain-indices", {"symbol": sym}) or {}).get("records", {})
            exps = rec.get("expiryDates") or []
            if exps:
                expiry = exps[0]
                self.exp[sym] = (today, expiry)
                rows = [r for r in rec.get("data", []) if r.get("expiryDate") == expiry]
                spot = rec.get("underlyingValue")
        if not rows:
            return None
        chain = {}
        for r in rows:
            ce, pe = r.get("CE") or {}, r.get("PE") or {}
            chain[float(r.get("strikePrice", 0))] = {
                "ce_oi": float(ce.get("openInterest") or 0), "ce_ltp": float(ce.get("lastPrice") or 0),
                "ce_iv": float(ce.get("impliedVolatility") or 0), "pe_iv": float(pe.get("impliedVolatility") or 0),
                "ce_bid": float(ce.get("buyPrice1") or ce.get("bidprice") or 0), "ce_ask": float(ce.get("sellPrice1") or ce.get("askPrice") or 0),
                "pe_bid": float(pe.get("buyPrice1") or pe.get("bidprice") or 0), "pe_ask": float(pe.get("sellPrice1") or pe.get("askPrice") or 0),
                "pe_oi": float(pe.get("openInterest") or 0), "pe_ltp": float(pe.get("lastPrice") or 0)}
        tce = sum(v["ce_oi"] for v in chain.values())
        tpe = sum(v["pe_oi"] for v in chain.values())
        return {"expiry": expiry, "spot": spot, "chain": chain, "pcr": tpe / tce if tce else None}


def yf_frame(ticker, period, interval):
    import yfinance as yf
    df = yf.download(ticker, period=period, interval=interval, progress=False, auto_adjust=False)
    if hasattr(df.columns, "nlevels") and df.columns.nlevels > 1:
        df.columns = df.columns.get_level_values(0)
    return df.dropna()


def yahoo_last(ticker):
    """Latest price from Yahoo (SENSEX, crude oil, USD/INR)."""
    try:
        import yfinance as yf
        v = yf.Ticker(ticker).fast_info["last_price"]
        if v and v == v:
            return float(v)
    except Exception:  # noqa
        pass
    try:
        df = yf_frame(ticker, "1d", "1m")
        return float(df["Close"].iloc[-1]) if len(df) else None
    except Exception:  # noqa
        return None


def fx_rates(fx, mult=1.0):
    """date -> daily close of a currency pair (e.g. USD/INR), x mult (gold: $/oz -> Rs/10 g)."""
    if not fx:
        return None
    try:
        df = yf_frame(fx, "1y", "1d")
        return {ts.date(): float(r["Close"]) * mult for ts, r in df.iterrows()}
    except Exception as e:  # noqa
        log.warning("FX %s failed: %s", fx, e)
        return {}


def yahoo_rows(df, sess, rates=None, finished=True, tf=5):
    """Yahoo frame -> candles in IST, inside the trading session, optionally x USD/INR."""
    out, last_rate = [], None
    days = sorted(rates) if rates else []
    for ts, r in df.iterrows():
        t = ts.tz_convert("Asia/Kolkata").tz_localize(None).to_pydatetime()
        if t.weekday() >= 5 or not (sess["open"] <= t.time() < sess["close"]):
            continue
        if finished and t + dt.timedelta(minutes=tf) > now_ist():
            continue  # unfinished candle
        k = 1.0
        if rates is not None:
            rate = rates.get(t.date())
            if rate is None:                                 # weekend / holiday: last known rate
                prev = [d for d in days if d <= t.date()]
                rate = rates[prev[-1]] if prev else (rates[days[0]] if days else last_rate)
            if not rate:
                continue
            k = last_rate = rate
        out.append({"t": t, "o": float(r["Open"]) * k, "h": float(r["High"]) * k, "l": float(r["Low"]) * k,
                    "c": float(r["Close"]) * k, "vw": None})
    return out


def candle_path(name, mcx=False):
    return os.path.join(CFG["DATA_DIR"], "candles.csv" if name == "NIFTY" else f"candles_{name}{'_mcx' if mcx else ''}.csv")


def load_history(name, ticker, fx=None, sess=None, mult=1.0):
    """Last 60 days of 5-min candles (Yahoo) merged with our own saved candles (real MCX candles win)."""
    sess = sess or SESS_EQ
    out = {}
    try:
        rates = fx_rates(fx, mult)
        for c in yahoo_rows(yf_frame(ticker, "60d", "5m"), sess, rates):
            out[c["t"]] = c
        log.info("%s: loaded %d candles from Yahoo", name, len(out))
    except Exception as e:  # noqa
        log.warning("%s: Yahoo history failed: %s", name, e)
    for mcx in (False, True):
        path = candle_path(name, mcx)
        if os.path.exists(path):
            with open(path) as f:
                for r in csv.DictReader(f):
                    t = dt.datetime.fromisoformat(r["t"])
                    out[t] = {"t": t, "o": float(r["o"]), "h": float(r["h"]), "l": float(r["l"]),
                              "c": float(r["c"]), "vw": float(r["vw"]) if r["vw"] else None}
                    if mcx:
                        out[t]["src"] = "mcx"
    return [out[k] for k in sorted(out)]


def load_hourly(ticker, fx=None, sess=None, mult=1.0):
    """6 months of 1-hour candles (Yahoo) for the long chart."""
    sess = sess or SESS_EQ
    try:
        out = yahoo_rows(yf_frame(ticker, "6mo", "1h"), sess, fx_rates(fx, mult), tf=60)
        log.info("%s: loaded %d hourly candles", ticker, len(out))
        return agg(out, 60, sess["open"])
    except Exception as e:  # noqa
        log.warning("Yahoo hourly failed: %s", e)
        return []


def save_candle(name, c):
    path = candle_path(name, c.get("src") == "mcx")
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



# ============================================================ more indicators (Pine v14)
def supertrend_s(cs, atr, f):
    """+1 = up (bullish), -1 = down."""
    out, fu, fl, d = [None] * len(cs), None, None, 1
    for i, c in enumerate(cs):
        a = atr[i]
        if a is None:
            continue
        hl2 = (c["h"] + c["l"]) / 2
        ub, lb = hl2 + f * a, hl2 - f * a
        pc = cs[i - 1]["c"] if i else c["c"]
        nfu = ub if fu is None or ub < fu or pc > fu else fu
        nfl = lb if fl is None or lb > fl or pc < fl else fl
        if d == 1 and c["c"] < nfl:
            d = -1
        elif d == -1 and c["c"] > nfu:
            d = 1
        fu, fl = nfu, nfl
        out[i] = d
    return out


def macd_hist_s(cl):
    e12, e26 = ema_s(cl, 12), ema_s(cl, 26)
    m = [a - b if a is not None and b is not None else None for a, b in zip(e12, e26)]
    idx = [k for k, x in enumerate(m) if x is not None]
    sig = ema_s([m[k] for k in idx], 9)
    h = [None] * len(cl)
    for j, k in enumerate(idx):
        if sig[j] is not None:
            h[k] = m[k] - sig[j]
    return h


def bb_s(v, n, mult):
    """Bollinger Bands: (middle, upper, lower) = SMA and population standard deviation."""
    mid, up, lo = [None] * len(v), [None] * len(v), [None] * len(v)
    for i in range(n - 1, len(v)):
        w = v[i - n + 1:i + 1]
        m = sum(w) / n
        sd = math.sqrt(sum((x - m) ** 2 for x in w) / n)
        mid[i], up[i], lo[i] = m, m + mult * sd, m - mult * sd
    return mid, up, lo


def macd_cross(h):
    """(direction, candles ago) of the MACD histogram's latest move across zero, or None."""
    for k in range(len(h) - 1, 0, -1):
        if h[k] is None or h[k - 1] is None:
            return None
        if h[k] > 0 >= h[k - 1]:
            return 1, len(h) - 1 - k
        if h[k] < 0 <= h[k - 1]:
            return -1, len(h) - 1 - k
    return None


def chop_s(cs, n=14):
    out = [None] * len(cs)
    for i in range(n, len(cs)):
        tr = hh = ll = 0
        hh, ll = cs[i]["h"], cs[i]["l"]
        for k in range(i - n + 1, i + 1):
            pc = cs[k - 1]["c"]
            tr += max(cs[k]["h"], pc) - min(cs[k]["l"], pc)
            hh, ll = max(hh, cs[k]["h"]), min(ll, cs[k]["l"])
        rng = hh - ll
        out[i] = max(0, min(100, 100 * math.log10(tr / rng) / math.log10(n))) if rng > 0 and tr > 0 else 50
    return out


def compute(cs, sess=None):
    """All per-candle series used by signals, dashboard and scanner."""
    sess = sess or SESS_EQ
    or_end, open_t = sess["or_end"], sess["open"]
    n = len(cs)
    cl = [c["c"] for c in cs]
    atr, adx, pdi, mdi = atr_adx_s(cs, 14)
    S = {"cl": cl, "e9": ema_s(cl, 9), "e21": ema_s(cl, 21), "rsi": rsi_s(cl), "atr": atr, "adx": adx,
         "pdi": pdi, "mdi": mdi, "vw": vwap_s(cs), "macd": macd_hist_s(cl), "chop": chop_s(cs)}
    S["bbm"], S["bbu"], S["bbl"] = bb_s(cl, CFG["BB_LEN"], CFG["BB_MULT"])
    S["st"] = supertrend_s(cs, atr_adx_s(cs, CFG["ST_LEN"])[0], CFG["ST_FACTOR"])
    days = {}
    for c in cs:
        d = days.setdefault(c["t"].date(), {"h": c["h"], "l": c["l"], "c": c["c"], "orh": None, "orl": None})
        d["h"], d["l"], d["c"] = max(d["h"], c["h"]), min(d["l"], c["l"]), c["c"]
        if c["t"].time() < or_end:
            d["orh"] = c["h"] if d["orh"] is None else max(d["orh"], c["h"])
            d["orl"] = c["l"] if d["orl"] is None else min(d["orl"], c["l"])
    dl = sorted(days)
    prev = {dl[k]: days[dl[k - 1]] for k in range(1, len(dl))}
    S["pdc"] = [prev.get(c["t"].date(), {}).get("c") for c in cs]
    S["pdh"] = [prev.get(c["t"].date(), {}).get("h") for c in cs]
    S["pdl"] = [prev.get(c["t"].date(), {}).get("l") for c in cs]
    S["inor"] = [c["t"].time() < or_end for c in cs]
    S["orh"] = [days[c["t"].date()]["orh"] for c in cs]
    S["orl"] = [days[c["t"].date()]["orl"] for c in cs]
    # higher timeframe (15-min) trend: previous finished 15-min close vs its EMA 21
    keys, c15, idx = [], [], []
    for c in cs:
        k = (c["t"].date(), int((c["t"] - dt.datetime.combine(c["t"].date(), open_t)).total_seconds() // 900))
        if not keys or keys[-1] != k:
            keys.append(k)
            c15.append(c["c"])
        else:
            c15[-1] = c["c"]
        idx.append(len(keys) - 1)
    e15 = ema_s(c15, 21)
    S["htf"] = [0 if k < 1 or e15[k - 1] is None else (1 if c15[k - 1] > e15[k - 1] else -1) for k in idx]
    above = [cl[k] > S["vw"][k] for k in range(n)]
    S["vcross"] = [sum(1 for j in range(max(1, k - 11), k + 1) if above[j] != above[j - 1]) for k in range(n)]
    return S


def sgn(cond_up, cond_dn):
    return 1 if cond_up else -1 if cond_dn else 0


# ============================================================ analysis (port of the Pine script)
def analyze(cs, pcr=None, inst=None):
    inst = inst or INSTRUMENTS["NIFTY"]
    sess = inst["sess"]
    n = len(cs)
    if n < 40:
        return None
    S = compute(cs, sess)
    i = n - 1
    c, p = cs[i], cs[i - 1]
    price = c["c"]
    A = S["atr"][i] or (c["h"] - c["l"]) or 1
    vw, e9, e21, rsi = S["vw"], S["e9"], S["e21"], S["rsi"]
    pdc, pdh, pdl = S["pdc"][i], S["pdh"][i], S["pdl"][i]
    adx, pdi, mdi = S["adx"][i] or 0, S["pdi"][i] or 0, S["mdi"][i] or 0
    buf = price * CFG["ZONE_PCT"] / 100
    start = max(0, n - CFG["HIST_CANDLES"])
    t = c["t"].time()
    inor = t < sess["or_end"]
    orh, orl = S["orh"][i], S["orl"][i]

    # psychological levels
    stp, mj = inst["psy"], inst["psy_major"]
    psy_below = math.floor(price / stp) * stp
    psy_above = psy_below + stp
    psy = [psy_below + k * stp for k in range(-2, 4)]
    psy_major = [x for x in psy if x % mj == 0]

    # swing S/R of last 200 candles + PDH/PDL/PDC + psychology + opening range
    L = CFG["PIVOT_LEN"]
    swings = []
    for j in range(start + L, n - L):
        if is_pivot(cs, j, L, "h"):
            swings.append(cs[j]["h"])
        if is_pivot(cs, j, L, "l"):
            swings.append(cs[j]["l"])
    levels = swings + [pdh, pdl, pdc, psy_below, psy_above]
    if orh is not None and not inor:
        levels += [orh, orl]
    sup, res = nearest(levels, price, buf * 0.2)
    sup1, res1 = nearest(levels, p["c"], buf * 0.2)          # levels as of previous candle

    # trendlines
    stl, rtl, tl_ev = trendlines(cs, start, S["atr"])
    sv, rv = tl_value(stl, i), tl_value(rtl, i)
    tlbuf = A * CFG["TL_BUF_ATR"]
    tl_up = (sv is not None and not stl["broken"] and price > sv) or (rv is not None and rtl["broken"] and price > rv)
    tl_dn = (rv is not None and not rtl["broken"] and price < rv) or (sv is not None and stl["broken"] and price < sv)
    s_tl = sgn(tl_up and not tl_dn, tl_dn and not tl_up)

    # ---- BIAS score (-6..+6)
    m, m1 = S["macd"][i], S["macd"][i - 1]
    s = {
        "prev": sgn(pdc and price > pdc, pdc and price < pdc),
        "vwap": sgn(price > vw[i], price < vw[i]),
        "ema": 1 if (e9[i] or 0) > (e21[i] or 0) else -1,
        "or": 0 if orh is None or inor else sgn(price > orh, price < orl),
        "rsi": sgn((rsi[i] or 50) > CFG["RSI_UP"], (rsi[i] or 50) < CFG["RSI_DN"]),
        "htf": S["htf"][i],
    }
    # shown on the dashboard only: never part of the score or of any BUY / EXIT rule
    info = {
        "pcr": 0 if pcr is None else sgn(pcr >= CFG["PCR_BULL"], pcr <= CFG["PCR_BEAR"]),
        "macd": 0 if m is None or m1 is None else sgn(m > 0 and m >= m1, m < 0 and m <= m1),
        "macd_cross": macd_cross(S["macd"]),
        "dmi": 0 if adx < CFG["ADX_MIN"] else sgn(pdi > mdi, pdi < mdi),
        "pdi": pdi, "mdi": mdi,
        "bb": (S["bbl"][i], S["bbm"][i], S["bbu"][i]),
    }
    score = sum(s.values())
    thr = CFG["BIAS_THR"]
    bias = 1 if score >= thr else -1 if score <= -thr else 0
    trend4 = s_tl + s["vwap"] + s["ema"] + s["prev"]
    sug4 = 1 if trend4 >= 3 else -1 if trend4 <= -3 else 0

    # ---- market type
    chop, vcross = S["chop"][i] or 50, S["vcross"][i]
    e21_5 = e21[i - 5] if e21[i - 5] is not None else e21[i]
    rng20 = max(x["h"] for x in cs[-20:]) - min(x["l"] for x in cs[-20:])
    ema_flat = abs(e21[i] - e21_5) < A * 0.25
    if adx >= CFG["TREND_ADX"] and chop < 50 and e21[i] > e21_5:
        regime = 1
    elif adx >= CFG["TREND_ADX"] and chop < 50 and e21[i] < e21_5:
        regime = -1
    elif chop > CFG["CHOP_HI"] or vcross >= 4:
        regime = 2
    elif adx < 18 or ema_flat or rng20 < A * 4:
        regime = 3
    else:
        regime = 0
    reg_txt = {1: "📈 TRENDING UP", -1: "📉 TRENDING DOWN", 2: "🌀 CHOPPY", 3: "↔ SIDEWAYS / RANGE", 0: "〰 WEAK TREND"}[regime]
    reg_why = {1: "strong move - trade only with the trend", -1: "strong move - trade only with the trend",
               2: "price whipsawing around VWAP - stoplosses get hit, stay out",
               3: "no direction, small range - wait for a breakout",
               0: "trend not confirmed - be careful, smaller size"}[regime]
    reg_det = f"ADX {adx:.0f}  |  Chop {chop:.0f}  |  VWAP crosses {vcross}/12"
    reg_det_plain = f"ADX (trend strength) {adx:.0f}  |  Chop (choppiness) {chop:.0f}  |  VWAP crosses {vcross}/12"

    # ---- breakout + retest (last RETEST_BARS candles)
    brk_up = brk_dn = None          # (level, bar) of the latest breakout above resistance / below support
    for k in range(max(1, n - CFG["RETEST_BARS"] - 1), i):
        s_k, r_k = nearest(levels, cs[k - 1]["c"], buf * 0.2)
        if r_k is not None and cs[k]["c"] > r_k + buf * 0.2:
            brk_up = (r_k, k)
        if s_k is not None and cs[k]["c"] < s_k - buf * 0.2:
            brk_dn = (s_k, k)
        if brk_up and cs[k]["c"] < brk_up[0] - buf:
            brk_up = None
        if brk_dn and cs[k]["c"] > brk_dn[0] + buf:
            brk_dn = None

    green, red = c["c"] > c["o"], c["c"] < c["o"]
    retest_ce = brk_up is not None and c["l"] <= brk_up[0] + buf and c["c"] > brk_up[0] and green
    retest_pe = brk_dn is not None and c["h"] >= brk_dn[0] - buf and c["c"] < brk_dn[0] and red
    vwap_ce = c["l"] <= vw[i] + buf and c["c"] > vw[i] and green and p["c"] > vw[i - 1]
    vwap_pe = c["h"] >= vw[i] - buf and c["c"] < vw[i] and red and p["c"] < vw[i - 1]
    sup_ce = sup1 is not None and c["l"] <= sup1 + A * 0.25 and c["c"] > sup1 and green
    res_pe = res1 is not None and c["h"] >= res1 - A * 0.25 and c["c"] < res1 and red
    tl_ce = sv is not None and not stl["broken"] and c["l"] <= sv + tlbuf and c["c"] > sv and green
    tl_ce2 = (rv is not None and rtl["broken"] and i > rtl["brk"] and i - rtl["brk"] <= CFG["RETEST_BARS"]
              and c["l"] <= rv + tlbuf and c["c"] > rv and green)
    tl_pe = rv is not None and not rtl["broken"] and c["h"] >= rv - tlbuf and c["c"] < rv and red
    tl_pe2 = (sv is not None and stl["broken"] and i > stl["brk"] and i - stl["brk"] <= CFG["RETEST_BARS"]
              and c["h"] >= sv - tlbuf and c["c"] < sv and red)

    # Fibonacci: today's swing (low -> high for CE, high -> low for PE); a pullback into the 50-61.8% zone
    # that closes back past 50% with a candle in the trend's colour is the trigger. Level = 61.8% (stop goes below it).
    fib_ce = fib_pe = None
    if CFG["S1_FIB"]:
        j0 = i
        while j0 > 0 and cs[j0 - 1]["t"].date() == c["t"].date():
            j0 -= 1
        day = range(j0, i)                                   # today's candles before this one
        if len(day) >= 6:
            lo_j = min(day, key=lambda k: cs[k]["l"])
            hi_j = max(day, key=lambda k: cs[k]["h"])
            L_, H_ = cs[lo_j]["l"], cs[hi_j]["h"]
            sw = H_ - L_
            if sw >= A * CFG["FIB_MIN_ATR"]:
                if lo_j < hi_j < i:                          # up-swing done, now pulling back
                    f50, f618 = H_ - 0.5 * sw, H_ - 0.618 * sw
                    if f618 - A * 0.25 <= c["l"] <= f50 + tlbuf and c["c"] > f50 and green and c["l"] > H_ - 0.786 * sw:
                        fib_ce = f618
                if hi_j < lo_j < i:                          # down-swing done, now bouncing
                    f50, f618 = L_ + 0.5 * sw, L_ + 0.618 * sw
                    if f50 - tlbuf <= c["h"] <= f618 + A * 0.25 and c["c"] < f50 and red and c["h"] < L_ + 0.786 * sw:
                        fib_pe = f618

    def lvname(lv):
        if lv is None:
            return ""
        if abs(lv - psy_below) < 0.01 or abs(lv - psy_above) < 0.01:
            return f" (Psy - Psychological level {lv:,.0f})"
        for v, nm in ((pdh, "PDH - Previous Day High"), (pdl, "PDL - Previous Day Low"), (pdc, "PDC - Previous Day Close"), (orh, "OR high - Opening Range high"), (orl, "OR low - Opening Range low")):
            if v is not None and abs(lv - v) < 0.01:
                return f" ({nm} {lv:,.0f})"
        return f" ({lv:,.0f})"

    if retest_ce and CFG["S1_RETEST"]:
        why_ce, lvl_ce = "Retest" + lvname(brk_up[0]), brk_up[0]
    elif sup_ce:
        why_ce, lvl_ce = "Support bounce" + lvname(sup1), sup1
    elif tl_ce:
        why_ce, lvl_ce = "Trendline bounce", sv
    elif tl_ce2:
        why_ce, lvl_ce = "Trendline break-retest", rv
    elif fib_ce is not None:
        why_ce, lvl_ce = f"Fib 50-61.8% bounce ({fib_ce:,.0f})", fib_ce
    elif vwap_ce:
        why_ce, lvl_ce = "VWAP bounce", vw[i]
    else:
        why_ce, lvl_ce = None, None
    if retest_pe and CFG["S1_RETEST"]:
        why_pe, lvl_pe = "Retest" + lvname(brk_dn[0]), brk_dn[0]
    elif res_pe:
        why_pe, lvl_pe = "Resistance rejection" + lvname(res1), res1
    elif tl_pe:
        why_pe, lvl_pe = "Trendline rejection", rv
    elif tl_pe2:
        why_pe, lvl_pe = "Trendline break-retest", sv
    elif fib_pe is not None:
        why_pe, lvl_pe = f"Fib 50-61.8% rejection ({fib_pe:,.0f})", fib_pe
    elif vwap_pe:
        why_pe, lvl_pe = "VWAP rejection", vw[i]
    else:
        why_pe, lvl_pe = None, None
    # trendline / Fibonacci trigger on this candle (used when the news has no clear side)
    tf_ce = ("Trendline bounce" if tl_ce else "Trendline break-retest" if tl_ce2 else
             f"Fib 50-61.8% bounce ({fib_ce:,.0f})" if fib_ce is not None else None)
    tf_pe = ("Trendline rejection" if tl_pe else "Trendline break-retest" if tl_pe2 else
             f"Fib 50-61.8% rejection ({fib_pe:,.0f})" if fib_pe is not None else None)

    low3, high3 = min(x["l"] for x in cs[-3:]), max(x["h"] for x in cs[-3:])
    sl_ce = min(min(low3, lvl_ce if lvl_ce is not None else c["l"]) - A * CFG["SL_BUF_ATR"], price - A * CFG["SL_ATR_MIN"])
    sl_pe = max(max(high3, lvl_pe if lvl_pe is not None else c["h"]) + A * CFG["SL_BUF_ATR"], price + A * CFG["SL_ATR_MIN"])
    if CFG["S1_SL_PTS"] >= 0:                      # stop at the 15-min candle of this signal
        sl_ce, sl_pe = s1_stop(cs[:i + 1], 1), s1_stop(cs[:i + 1], -1)
    risk_ce, risk_pe = price - sl_ce, sl_pe - price
    room_ce = (res is None or res - price >= risk_ce) and (rv is None or rtl["broken"] or rv <= price or rv - price >= risk_ce)
    room_pe = (sup is None or price - sup >= risk_pe) and (sv is None or stl["broken"] or sv >= price or price - sv >= risk_pe)
    rs = lambda r: r * CFG["DELTA"] * inst["lot"] * inst.get("lots", CFG["LOTS"])
    rs1 = lambda r: r * CFG["DELTA"] * inst["lot"]                 # risk limits are per 1 lot
    e21_3 = e21[i - 3] if e21[i - 3] is not None else e21[i]
    adx_ok = adx >= CFG["ADX_MIN"]
    reg_ok = regime not in (2, 3)
    ok_ce = dict(bias=bias == 1, regime=reg_ok and regime != -1, trigger=why_ce is not None, conf=c["c"] > p["h"],
                 slope=e21[i] > e21_3 and price > e21[i], adx=adx_ok, room=room_ce,
                 risk=risk_ce > 0 and rs1(risk_ce) <= CFG["MAX_RISK"], four=trend4 >= 3)
    ok_pe = dict(bias=bias == -1, regime=reg_ok and regime != 1, trigger=why_pe is not None, conf=c["c"] < p["l"],
                 slope=e21[i] < e21_3 and price < e21[i], adx=adx_ok, room=room_pe,
                 risk=risk_pe > 0 and rs1(risk_pe) <= CFG["MAX_RISK"], four=trend4 <= -3)

    # ---- trendline breakout: its own rules. ADX and the sideways filter lag behind a fresh break, and the
    # nearest swing level is usually the one being broken, so it skips them and uses only the big levels.
    if CFG["TL_BREAK_ENTRY"]:
        def fresh(tl, v, d):
            return (tl is not None and tl["broken"] and 0 <= i - tl["brk"] <= CFG["TL_BREAK_BARS"]
                    and tlbuf < (price - v) * d <= A * CFG["TL_BREAK_MAX_ATR"])

        big = [x for x in [pdh, pdl] + psy_major if x is not None]
        if not all(ok_ce.values()) and fresh(rtl, rv, 1) and green:
            sl = min(min(low3, rv) - A * CFG["SL_BUF_ATR"], price - A * CFG["SL_ATR_MIN"])                 if CFG["S1_SL_PTS"] < 0 else s1_stop(cs[:i + 1], 1)
            risk = price - sl
            ok = dict(bias=bias == 1, regime=regime not in (2, -1), trigger=True, conf=c["c"] > p["h"],
                      slope=e21[i] > e21_3 and price > e21[i],
                      room=all(x - price >= risk for x in big if x > price),
                      risk=rs1(risk) <= CFG["MAX_RISK"], four=trend4 >= 3)
            if all(ok.values()):
                ok_ce, why_ce, sl_ce, risk_ce = ok, "Trendline breakout", sl, risk
        if not all(ok_pe.values()) and fresh(stl, sv, -1) and red:
            sl = max(max(high3, sv) + A * CFG["SL_BUF_ATR"], price + A * CFG["SL_ATR_MIN"])                 if CFG["S1_SL_PTS"] < 0 else s1_stop(cs[:i + 1], -1)
            risk = sl - price
            ok = dict(bias=bias == -1, regime=regime not in (2, 1), trigger=True, conf=c["c"] < p["l"],
                      slope=e21[i] < e21_3 and price < e21[i],
                      room=all(price - x >= risk for x in big if x < price),
                      risk=rs1(risk) <= CFG["MAX_RISK"], four=trend4 <= -3)
            if all(ok.values()):
                ok_pe, why_pe, sl_pe, risk_pe = ok, "Trendline breakout", sl, risk
    if why_ce == "Trendline breakout":
        tf_ce = why_ce
    if why_pe == "Trendline breakout":
        tf_pe = why_pe

    # zones (boxes on the chart)
    zones = []
    if res is not None:
        zones.append({"lo": res - buf, "hi": res + buf, "kind": "res", "text": f"Resistance {res:,.0f}"})
    if sup is not None:
        zones.append({"lo": sup - buf, "hi": sup + buf, "kind": "sup", "text": f"Support {sup:,.0f}"})
    if bias == 1:
        zl = (max(sup, vw[i]) if sup is not None else vw[i]) if vw[i] < price else sup
        if zl is not None:
            zones.append({"lo": zl - buf, "hi": zl + buf, "kind": "buyce", "text": "BUY CE ZONE"})
    elif bias == -1:
        zh = (min(res, vw[i]) if res is not None else vw[i]) if vw[i] > price else res
        if zh is not None:
            zones.append({"lo": zh - buf, "hi": zh + buf, "kind": "buype", "text": "BUY PE ZONE"})

    return {
        "S": S, "t": c["t"], "i": i, "price": price, "atr": A, "buf": buf,
        "pdc": pdc, "pdh": pdh, "pdl": pdl, "chg": (price - pdc) / pdc * 100 if pdc else None,
        "orh": orh, "orl": orl, "inor": inor, "vw": vw, "e9": e9, "e21": e21, "rsi": rsi,
        "adx": adx, "adx_ok": adx_ok, "pcr": pcr, "s": s, "info": info, "score": score, "bias": bias,
        "trend4": trend4, "sug4": sug4, "s_tl": s_tl, "regime": regime, "reg_txt": reg_txt,
        "reg_why": reg_why, "reg_det": reg_det, "reg_det_plain": reg_det_plain, "sup": sup, "res": res, "psy": psy, "psy_major": psy_major,
        "psy_below": psy_below, "psy_above": psy_above, "near_psy": min(psy, key=lambda x: abs(x - price)),
        "stl": stl, "rtl": rtl, "tl_events": tl_ev, "sv": sv, "rv": rv, "zones": zones,
        "pattern": candle_pattern(cs), "ok_ce": ok_ce, "ok_pe": ok_pe, "why_ce": why_ce, "why_pe": why_pe, "tf_ce": tf_ce, "tf_pe": tf_pe,
        "sl_ce": sl_ce, "sl_pe": sl_pe, "risk_ce": risk_ce, "risk_pe": risk_pe,
        "tgt_ce": price + risk_ce * CFG["RR"], "tgt_pe": price - risk_pe * CFG["RR"],
        "rs_ce": rs(risk_ce), "rs_pe": rs(risk_pe), "room_ce": room_ce, "room_pe": room_pe,
    }


# ============================================================ multi-symbol scanner
def scan_symbol(cs):
    """Reduced-rule candidate check for other stocks (same 6-check score)."""
    if len(cs) < 40:
        return None
    S = compute(cs)
    thr = CFG["BIAS_THR"]
    n = len(cs)

    def score(k):
        c = cs[k]
        pdc, vw = S["pdc"][k], S["vw"][k]
        orh, orl = S["orh"][k], S["orl"][k]
        return (sgn(pdc and c["c"] > pdc, pdc and c["c"] < pdc) + sgn(c["c"] > vw, c["c"] < vw)
                + (1 if (S["e9"][k] or 0) > (S["e21"][k] or 0) else -1) + S["htf"][k]
                + sgn((S["rsi"][k] or 50) > CFG["RSI_UP"], (S["rsi"][k] or 50) < CFG["RSI_DN"])
                + (0 if orh is None or S["inor"][k] else sgn(c["c"] > orh, c["c"] < orl)))

    def setup(k):
        c, p, vw = cs[k], cs[k - 1], S["vw"]
        zb = c["c"] * CFG["ZONE_PCT"] / 100
        if S["inor"][k]:
            return 0
        sc = score(k)
        if sc >= thr and c["l"] <= vw[k] + zb and c["c"] > vw[k] and c["c"] > c["o"] and p["c"] > vw[k - 1]:
            return 1
        if sc <= -thr and c["h"] >= vw[k] - zb and c["c"] < vw[k] and c["c"] < c["o"] and p["c"] < vw[k - 1]:
            return -1
        return 0

    last, ago = 0, None
    prev_set = 0
    for k in range(max(30, n - 300), n):
        st = setup(k)
        t = cs[k]["t"].time()
        if st != 0 and st != prev_set and SESS_EQ["entry_from"] <= t < SESS_EQ["entry_to"]:
            last, ago = st, n - 1 - k
        prev_set = st
    sc = score(n - 1)
    pdc = S["pdc"][-1]
    return {"price": cs[-1]["c"], "chg": (cs[-1]["c"] - pdc) / pdc * 100 if pdc else None, "score": sc,
            "bias": 1 if sc >= thr else -1 if sc <= -thr else 0, "last": last, "ago": ago}


def yahoo_candles(tickers):
    import yfinance as yf
    out = {}
    df = yf.download(tickers, period="5d", interval="5m", progress=False, auto_adjust=False, group_by="ticker")
    for tk in tickers:
        try:
            d = df[tk] if len(tickers) > 1 else df
            if hasattr(d.columns, "nlevels") and d.columns.nlevels > 1:
                d.columns = d.columns.get_level_values(-1)
            d = d.dropna()
            cs = []
            for ts, r in d.iterrows():
                t = ts.tz_convert("Asia/Kolkata").tz_localize(None).to_pydatetime()
                cs.append({"t": t, "o": float(r["Open"]), "h": float(r["High"]), "l": float(r["Low"]),
                           "c": float(r["Close"]), "vw": None})
            out[tk] = cs
        except Exception as e:  # noqa
            log.debug("scanner %s: %s", tk, e)
    return out


# ============================================================ chart picture (Telegram)
def draw_chart(cs, a, trades, title="NIFTY 5-min", show=110):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    n = len(cs)
    s0 = max(0, n - show)
    xs = list(range(s0, n))
    pos = {c["t"]: k for k, c in enumerate(cs)}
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
    newday = lambda k: k != s0 and cs[k]["t"].date() != cs[k - 1]["t"].date()
    ax.plot(xs, [float("nan") if newday(k) else a["vw"][k] for k in xs], color="#ff9800", lw=1.6, label="VWAP")
    ax.plot(xs, [a["e9"][k] for k in xs], color="#00bcd4", lw=1.1, label="EMA 9")
    ax.plot(xs, [a["e21"][k] for k in xs], color="#ab47bc", lw=1.1, label="EMA 21")
    nan = lambda key: [float("nan") if a["S"][key][k] is None else a["S"][key][k] for k in xs]
    up, low = nan("bbu"), nan("bbl")
    ax.fill_between(xs, low, up, color="#64b5f6", alpha=0.06, lw=0)
    ax.plot(xs, up, color="#64b5f6", lw=0.9, alpha=0.8, label=f"Bollinger {CFG['BB_LEN']}, {CFG['BB_MULT']:g}")
    ax.plot(xs, low, color="#64b5f6", lw=0.9, alpha=0.8)
    ax.plot(xs, nan("bbm"), color="#64b5f6", lw=0.7, ls="--", alpha=0.6)
    pdc_s = a["S"]["pdc"]
    ax.step(xs, [pdc_s[k] if pdc_s[k] else float("nan") for k in xs], where="post", color="#9e9e9e", lw=1.4, label="PDC")
    lo = min(cs[k]["l"] for k in xs)
    hi = max(cs[k]["h"] for k in xs)
    for tr in trades:
        if tr["open"]:                               # keep the running trade's SL and target in view
            lo, hi = min(lo, tr["sl"], tr["tgt"]), max(hi, tr["sl"], tr["tgt"])
    pad = (hi - lo) * 0.08
    ax.set_ylim(lo - pad, hi + pad)
    right = n + 8
    used = []

    def hline(y, color, text, ls="-", lw=1.2, x0=None):
        if y is None or not (lo - pad <= y <= hi + pad):
            return
        ax.hlines(y, s0 if x0 is None else x0, right, colors=color, linestyles=ls, lw=lw)
        step = (hi - lo + 2 * pad) * 0.03
        ty = y
        while any(abs(ty - u) < step for u in used):
            ty -= step
        used.append(ty)
        ax.text(right, ty, f" {text} {y:,.0f}", color=color, fontsize=8, va="center")

    zc = {"res": "#ff1744", "sup": "#00e676", "buyce": "#00e676", "buype": "#e040fb"}
    for z in a["zones"]:
        x0 = n - 30 if z["kind"] in ("res", "sup") else n - 5
        ax.add_patch(plt.Rectangle((x0, z["lo"]), right - x0, z["hi"] - z["lo"], color=zc[z["kind"]],
                                   alpha=0.22 if z["kind"] in ("res", "sup") else 0.35, lw=0))
        ax.text(x0 + 0.5, z["hi"], z["text"], color=zc[z["kind"]], fontsize=8, va="bottom")
    for y in (a["psy_below"], a["psy_above"]):
        hline(y, "#ffd54f", "Psy" + (" ★" if y in a["psy_major"] else ""), ls=":", lw=1.6, x0=n - 50)
    hline(a["res"], "#ff1744", "Resistance", lw=1.6)
    hline(a["sup"], "#00e676", "Support", lw=1.6)
    for kind, tl, col in (("sup", a["stl"], "#00c853"), ("res", a["rtl"], "#ff1744")):
        if tl:
            x0 = max(tl["b1"], s0)
            ax.plot([x0, n + 3], [tl_value(tl, x0), tl_value(tl, n + 3)], color="#ff9800" if tl["broken"] else col,
                    lw=2, ls="--" if tl["broken"] else "-")
            ax.text(n + 3, tl_value(tl, n + 3), (" Support TL" if kind == "sup" else " Resistance TL")
                    + (" BROKEN" if tl["broken"] else ""), color="#ff9800" if tl["broken"] else col, fontsize=7)
            used.append(tl_value(tl, n + 3))         # so the next labels keep clear of it
    for tr in trades:
        k = pos.get(tr["t"])
        if tr["open"]:                               # labelled lines up to the right edge, also for an older entry
            x0 = s0 if k is None else max(k, s0)
            hline(tr["tgt"], "#69f0ae", "TARGET", ls="--", lw=1.6, x0=x0)
            hline(tr["entry"], "#2196f3", "ENTRY", lw=1.6, x0=x0)
            hline(tr["sl"], "#ff1744", "SL", ls="--", lw=1.6, x0=x0)
        if k is None or k < s0:
            continue
        up = tr["side"] == "CE"
        ke = pos.get(tr.get("exit_t"), n - 1) if not tr["open"] else n - 1
        ax.hlines(tr["entry"], k, ke + 1, colors="#2196f3", lw=1.6)
        ax.hlines(tr["sl"], k, ke + 1, colors="#ff1744", lw=1.4, linestyles="--")
        ax.hlines(tr["tgt"], k, ke + 1, colors="#69f0ae", lw=1.4, linestyles="--")
        ax.axvspan(k - 0.5, k + 0.5, color="#00e676" if up else "#ff1744", alpha=0.18)
        y = cs[k]["l"] - pad * 0.3 if up else cs[k]["h"] + pad * 0.3
        ax.annotate("BUY CE" if up else "BUY PE", (k, y), color="black" if up else "white", fontsize=8, ha="center",
                    va="top" if up else "bottom", fontweight="bold",
                    bbox=dict(boxstyle="round,pad=0.25", fc="#76ff03" if up else "#d50000", ec="none"))
        if not tr["open"] and tr.get("exit_px") is not None:
            ax.plot([k, ke], [tr["entry"], tr["exit_px"]], ls=":", lw=1.6, color="#76ff03" if tr["pts"] >= 0 else "#ff1744")
            ax.annotate(f"EXIT {tr['side']} {tr['pts']:+.1f} pts\n{tr['exit_why']}", (ke, tr["exit_px"]), color="white",
                        fontsize=7, va="center", ha="left",
                        bbox=dict(boxstyle="round,pad=0.25", fc="#2e7d32" if tr["pts"] >= 0 else "#c62828", ec="none"))
    ax.legend(loc="upper left", fontsize=8, facecolor=bg, edgecolor=grid, labelcolor=fg)
    plain = lambda x: "".join(ch for ch in x if ord(ch) < 0x2190).strip()
    ar = lambda v: "+" if v > 0 else "-" if v < 0 else "0"
    ax.set_title(f"{title}   {a['price']:,.2f}   {plain(a['reg_txt'])}   BIAS {a['score']:+d}/{CFG['BIAS_MAX']}   PCR {fmt(a['pcr'])}\n"
                 f"4-CHECK: Trendline {ar(a['s_tl'])}  VWAP {ar(a['s']['vwap'])}  EMA {ar(a['s']['ema'])}  "
                 f"Prev close {ar(a['s']['prev'])}  = {a['trend4']:+d}/4", color=fg, fontsize=10, loc="left")
    ax2.plot(xs, [a["rsi"][k] for k in xs], color="#7e57c2", lw=1.2)
    for y, col in ((70, "#ef5350"), (CFG["RSI_UP"], "#555"), (CFG["RSI_DN"], "#555"), (30, "#26a69a")):
        ax2.axhline(y, color=col, lw=0.7, ls=":")
    ax2.set_ylim(10, 90)
    ax2.set_ylabel("RSI 14", color=fg, fontsize=8)
    ticks = xs[::12]
    ax2.set_xticks(ticks)
    ax2.set_xticklabels([cs[k]["t"].strftime("%d %H:%M") for k in ticks], fontsize=7)
    ax2.set_xlim(s0 - 1, right + 12)
    fig.tight_layout()
    out = io.BytesIO()
    fig.savefig(out, format="png", dpi=110, facecolor=bg)
    plt.close(fig)
    return out.getvalue()


# ============================================================ trailing stop-loss and the daily stop
def trail_steps():
    out = []
    for part in str(CFG["TRAIL_STEPS"]).split(","):
        try:
            a, b = (float(x) for x in part.split(":"))
        except ValueError:
            continue
        if 0 <= b < a:
            out.append((a, b))
    return sorted(out)


def trail_lock(profit):
    """Rs of profit to lock for the best profit so far, or None while it is below the first step."""
    steps, lock = trail_steps(), None
    for at, keep in steps:
        if profit >= at:
            lock = keep
    if steps and profit >= steps[-1][0] and CFG["TRAIL_ROUND"] > 0:
        at, keep = steps[-1]                         # past the last step: lock follows the profit, step by step
        r = CFG["TRAIL_ROUND"]
        lock = keep + math.floor((profit - at) / r) * r
    return lock


def tgt_text(tr):
    """Target line of an entry message."""
    if tr.get("tgt_why"):
        return (f"Target (spot): <b>{tr['tgt']:,.2f}</b> = {tr['tgt_why']}. Books if price halts there; "
                f"if it breaks, stays in with a tight stop to the next level")
    if CFG["EXIT_MODE"] == "target":
        return f"Target (spot): <b>{tr['tgt']:,.2f}</b>   R:R 1:{CFG['RR']:g}"
    return (f"No fixed target: the stop trails (1:{CFG['RR']:g} level {tr['tgt']:,.2f}; "
            f"{CFG['STRETCH_LOCK']:.0%} of the profit locked if price runs {CFG['STRETCH_ATR']:g} ATR past VWAP)")


DAY_STOP_SENT = {"day": None}


def opt_strike(px, step, side, short=False):
    """Strike to trade: ITM_STEPS strikes in the money when buying (CE lower, PE higher); ATM when selling."""
    atm = round(px / step) * step
    n = 0 if short else CFG["ITM_STEPS"]
    return atm - n * step if side.endswith("CE") else atm + n * step


def opt_label(px, step, side):
    short = side.startswith("SELL")
    return f"{opt_strike(px, step, side, short):.0f} {side[-2:]} ({'ATM' if short or not CFG['ITM_STEPS'] else 'ITM'})"


def sym_paused(name, day=None):
    """Reason text when this symbol has no new trades (PAUSE_SYMBOLS), else None."""
    until = CFG["PAUSE_SYMBOLS"].get(name)
    day = day or now_ist().date()
    return f"{name} paused until {until:%d-%b}" if until and day <= until else None


def day_totals(day, bot=None):
    """(losing trades, Rs result) closed on `day` across all symbols. Paper results when paper trading is on,
    otherwise spot points x DELTA x lot x LOTS."""
    paper = (bot.paper if bot else None) or PAPER
    if paper:
        with paper.lock:
            rows = [x["pnl"] for x in paper.closed() if x.get("t_out", "")[:10] == day.isoformat()]
    else:
        bots = list(BOTS.values()) + ([bot] if bot and bot not in BOTS.values() else [])
        rows = [t["pts"] * CFG["DELTA"] * b.inst["lot"] * t.get("lots", b.inst["lots"]) for b in bots for t in b.trades
                if not t["open"] and t.get("exit_t") and t["exit_t"].date() == day]
    return sum(1 for v in rows if v < 0), sum(rows)


def day_stop(day, bot=None, sym=True):
    """Reason text when no new trade may start (daily stop for all symbols, or this symbol paused), else None."""
    if bot is not None and sym:
        p = sym_paused(bot.name, day)
        if p:
            return p
    n, rs = day_totals(day, bot)
    if CFG["MAX_LOSSES_ALL"] and n >= CFG["MAX_LOSSES_ALL"]:
        return f"{n} losing trades today across all symbols"
    if CFG["MAX_LOSS_RS_DAY"] and -rs >= CFG["MAX_LOSS_RS_DAY"]:
        return f"₹{-rs:,.0f} lost today across all symbols"
    if CFG["DAY_TARGET_RS"] and rs >= CFG["DAY_TARGET_RS"]:
        return f"day target reached: ₹{rs:,.0f} made today - no new trades, keep the profit"
    return None


# ============================================================ pause: stops new BUY calls only
PAUSE_LOCK = threading.Lock()


def pause_path():
    return os.path.join(CFG["DATA_DIR"], "pause.json")


def pause_state():
    try:
        with open(pause_path(), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def stopped_syms():
    """Symbols stopped with their own button on the dashboard (e.g. CRUDEOIL, GOLD)."""
    return sorted(x for x in pause_state().get("syms", []) if isinstance(x, str))


def paused(name=None):
    """True while new BUY calls are paused (all symbols, or this symbol). Survives restarts. Exits, SL and targets keep working."""
    d = pause_state()
    return bool(d.get("on")) or (name is not None and name in d.get("syms", []))


def write_pause(d):
    tmp = pause_path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f)
    os.replace(tmp, pause_path())


def set_sym_stop(name, on, who):
    with PAUSE_LOCK:
        d = pause_state()
        syms = set(d.get("syms", []))
        if (name in syms) == on:
            return False
        d["syms"] = sorted(syms | {name} if on else syms - {name})
        write_pause(d)
    log.info("%s new BUY calls %s by %s", name, "stopped" if on else "started", who)
    tg_setting(who, f"⏸ <b>{name}: new BUY calls STOPPED</b>\nOpen {name} trades still get their SL, target and exit alerts."
            if on else f"▶️ <b>{name}: new BUY calls STARTED again</b>")
    return True


def set_pause(on, who):
    with PAUSE_LOCK:
        d = pause_state()
        if bool(d.get("on")) == on:
            return False
        write_pause({**d, "on": on, "by": who, "at": now_ist().isoformat(timespec="seconds")})
    log.info("new BUY calls %s by %s", "paused" if on else "started", who)
    tg_setting(who, "⏸ <b>New BUY calls PAUSED</b>\nOpen trades still get their SL, target and exit alerts. Updates continue."
            if on else "▶️ <b>New BUY calls STARTED again</b>")
    return True


# day limits that can be changed on the dashboard (saved in limits.json, they win over nifty-bot.env)
LIMITS = {"MAX_LOSS_RS_DAY": ("Max loss a day (₹, all symbols)", float, 0, 10_000_000),
          "MAX_LOSSES_ALL": ("Max losing trades a day (all symbols)", int, 0, 200),
          "MAX_LOSSES_DAY": ("Max losing trades a day (per symbol)", int, 0, 50),
          "DAY_TARGET_RS": ("Day profit target (₹, stop after it)", float, 0, 10_000_000)}


def load_limits():
    try:
        with open(os.path.join(CFG["DATA_DIR"], "limits.json"), encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        return
    for k, (_, typ, lo, hi) in LIMITS.items():
        try:
            if k in d:
                CFG[k] = typ(min(hi, max(lo, typ(d[k]))))
        except (TypeError, ValueError):
            pass


def set_limits(vals, who):
    """Check and save new day limits. Returns (ok, message)."""
    new = {}
    for k, v in vals.items():
        if k not in LIMITS:
            return False, f"unknown limit {k}"
        _, typ, lo, hi = LIMITS[k]
        try:
            x = typ(float(v))
        except (TypeError, ValueError):
            return False, f"{LIMITS[k][0]}: not a number"
        if not lo <= x <= hi:
            return False, f"{LIMITS[k][0]}: must be {lo:,} to {hi:,} (0 = off)"
        new[k] = x
    with PAUSE_LOCK:
        cur = {k: CFG[k] for k in LIMITS}
        cur.update(new)
        p = os.path.join(CFG["DATA_DIR"], "limits.json")
        with open(p + ".tmp", "w", encoding="utf-8") as f:
            json.dump(dict(cur, by=who, at=now_ist().isoformat(timespec="seconds")), f)
        os.replace(p + ".tmp", p)
        CFG.update(new)
    log.info("limits changed by %s: %s", who, new)
    tg_setting(who, "⚙️ <b>Day limits changed</b>\n" + "\n".join(
        f"{LIMITS[k][0]}: {'off' if not CFG[k] else f'{CFG[k]:,.0f}'}" for k in LIMITS))
    return True, "saved"


def limits_view():
    return [{"key": k, "label": lab, "value": CFG[k], "max": hi} for k, (lab, _, _, hi) in LIMITS.items()]


def check_profit_lock(v):
    try:
        v = float(v)
    except (TypeError, ValueError):
        raise ValueError("Profit lock: not a number") from None
    if not math.isfinite(v) or not 0 <= v <= 1_000_000:
        raise ValueError("Profit lock: use 0 to 10,00,000 (0 = off)")
    return v


def check_sl_lock(at, keep):
    """(at, keep) as numbers, or ValueError with the reason."""
    try:
        at, keep = float(at), float(keep)
    except (TypeError, ValueError):
        raise ValueError("SL lock: not a number") from None
    if not (math.isfinite(at) and math.isfinite(keep)) or not 0 <= at <= 100_000 or keep < 0:
        raise ValueError("SL lock: use 0 to 1,00,000 (0 = off)")
    if at and keep >= at:
        raise ValueError("SL lock: the locked amount must be less than the profit that starts it")
    return at, keep


def load_sl_lock():
    try:
        with open(os.path.join(CFG["DATA_DIR"], "sl_lock.json"), encoding="utf-8") as f:
            d = json.load(f)
        CFG["SL_LOCK_AT"], CFG["SL_LOCK_KEEP"] = check_sl_lock(d["at"], d["keep"])
        if d.get("big") is not None:                       # files from before the profit lock don't have it
            CFG["PROFIT_LOCK"] = check_profit_lock(d["big"])
    except (OSError, ValueError, KeyError, TypeError):
        pass


def set_sl_lock(at, keep, who, big=None):
    """Check and save the SL lock (both amounts per lot) and the profit lock (big, whole trade). Raises ValueError."""
    at, keep = check_sl_lock(at, keep)
    big = CFG["PROFIT_LOCK"] if big is None else check_profit_lock(big)
    with PAUSE_LOCK:
        p = os.path.join(CFG["DATA_DIR"], "sl_lock.json")
        with open(p + ".tmp", "w", encoding="utf-8") as f:
            json.dump({"at": at, "keep": keep, "big": big, "by": who, "saved": now_ist().isoformat(timespec="seconds")}, f)
        os.replace(p + ".tmp", p)
        CFG["SL_LOCK_AT"], CFG["SL_LOCK_KEEP"], CFG["PROFIT_LOCK"] = at, keep, big
    log.info("SL lock changed by %s: %s -> %s a lot, profit lock %s", who, at, keep, big)
    tg_setting(who, "🔒 <b>SL lock " + (f"changed</b>\nWhen a trade is up ₹{at:,.0f} a lot, its stop locks ₹{keep:,.0f} a lot" if at else "OFF</b>") +
            f"\n{sl_lock_names()}, paper and real trades"
            + (f"\nProfit lock: above ₹{big:,.0f} for the whole trade (S10, S11, S12)" if big else "\nProfit lock: off"))


def sl_lock_names():
    return ", ".join(f"S{n}" for n in sorted(CFG["SL_LOCK_STRATS"] & {10, 11, 12})) or "no strategy"


def sl_lock_view():
    return {"at": CFG["SL_LOCK_AT"], "keep": CFG["SL_LOCK_KEEP"], "strats": sl_lock_names(), "big": CFG["PROFIT_LOCK"]}


STRATS = {   # n: (short, what it does, setting that must be 1 in nifty-bot.env)
    1: ("S1", "Day high/low break, box break, retest", None),
    2: ("S2", "MACD cross / VWAP pullback", "STRATEGY2"),
    3: ("S3", "MCX crude & gold", "STRATEGY3"),
    5: ("S5", "RSI at support / resistance", "STRATEGY5"),
    6: ("S6", "Opening range breakout", "STRATEGY6"),
    7: ("S7", "20-day high / low", "STRATEGY7"),
    8: ("S8", "Option selling (copies S1)", "STRATEGY8"),
    9: ("S9", "Scalping (1-min)", "STRATEGY9"),
    10: ("S10", "Groww ORB: 60-min breakout", "STRATEGY10"),
    11: ("S11", "Groww ORB: 30-min retest", "STRATEGY11"),
    12: ("S12", "Groww ORB: 5-min reversal", "STRATEGY12"),
}


TITLES = {   # Telegram title of each strategy's messages: "S10 - 60-min breakout strategy by Groww"
    1: "S1 - Day high/low breakout strategy",
    2: "S2 - MACD cross / VWAP pullback strategy",
    3: "S3 - MCX crude and gold range breakout strategy",
    4: "Manual buy (chart)",
    5: "S5 - RSI support / resistance strategy",
    6: "S6 - Opening range breakout strategy",
    7: "S7 - 20-day high / low breakout strategy",
    8: "S8 - Option selling strategy (copies S1)",
    9: "S9 - 1-min scalping strategy",
    10: "S10 - 60-min breakout strategy by Groww",
    11: "S11 - 30-min retest strategy by Groww",
    12: "S12 - 5-min reversal strategy by Groww",
}
TAG = lambda n: f"<b>{TITLES[n]}</b>"


def strat_num(name):
    """'Strategy 6 (opening range)' -> 6; 'Manual (chart)' -> None."""
    m = re.match(r"Strategy (\d+)", name or "")
    return int(m.group(1)) if m else None


def strat_list(paper=None):
    """Every strategy with its switch and paper results (today and all), for the dashboard."""
    by = {}
    if paper:
        for key in ("strategies_today", "strategies"):
            for g in paper.get(key, []):
                n = strat_num(g["name"])
                if n:
                    by.setdefault(n, {})[key] = {"n": g["n"], "pnl": g["pnl"], "win_pct": g["win_pct"]}
    return [{"n": n, "short": a, "name": b, "on": strat_on(n), "ready": not k or bool(CFG[k]),
             "syms": strat_syms(n), "blocked": [s for a, s in strat_blocks() if a == n],
             "setting": k, "today": by.get(n, {}).get("strategies_today"), "all": by.get(n, {}).get("strategies")}
            for n, (a, b, k) in STRATS.items()]


def setup_name(why):
    """The setup without its prices, so the same setup on other days is one group: "Box break 25,635 - 25,712, next candle
    ..." = "Box break", "RSI 27 at support 63,517, green ..." = "RSI at support"."""
    s = re.split(r" \(|: |, ", why or "")[0]
    return re.sub(r" \d[\d,.]*( - \d[\d,.]*)?(?= |$)", "", s).strip() or "Other"


def strat_label(y):
    """One name per strategy for a paper trade, also for old records without a "strategy" field
    (NIFTY-S9 = Strategy 9, GOLD-M = manual, plain NIFTY = Strategy 1)."""
    n = strat_num(y.get("strategy"))
    if n is None:
        if (y.get("strategy") or "").startswith("Manual") or y.get("sym", "").endswith("-M"):
            return "Manual (chart)"
        m = re.search(r"-S(\d+)$", y.get("sym", ""))
        n = int(m.group(1)) if m else 1
    return f"Strategy {n} ({STRATS[n][1]})" if n in STRATS else f"Strategy {n}"


def s1_stop(cs, d, cur=None):
    """Strategy 1 stop at the S1_SL_TF-minute candle the breakout happens in, so far (from its first 5-min candle up to
    the breakout candle): its middle (S1_SL_AT=mid) or its low (CE, d=1) / high (PE), minus / plus S1_SL_PTS points."""
    seq = list(cs) + ([cur] if cur else [])
    c, j = seq[-1], len(seq) - 1
    while j > 0 and seq[j - 1]["t"].date() == c["t"].date():
        j -= 1
    first = seq[j]["t"].replace(hour=9, minute=15) if seq[j]["t"].time() >= dt.time(9, 15) else seq[j]["t"]
    blk = lambda x: int((x["t"] - first).total_seconds() // 60) // max(CFG["S1_SL_TF"], 1)
    k = blk(c)
    part = [x for x in seq[j:] if blk(x) == k]
    pts = max(CFG["S1_SL_PTS"], 0)
    lo, hi = min(x["l"] for x in part), max(x["h"] for x in part)
    if CFG["S1_SL_AT"] == "mid":
        lo = hi = (lo + hi) / 2                        # halfway: half the risk of the full candle
    return lo - pts if d == 1 else hi + pts


FIB_STEPS = (0.382, 0.618, 1.0, 1.382, 1.618, 2.0)


def fib_levels(cs, day, d, entry):
    """Yesterday's Fibonacci pivot levels past the entry, nearest first: CE (d=1) R1, R2, R3 ... above it;
    PE S1, S2, S3 ... below it. P = (H + L + C) / 3, Rn = P + k x (H - L), Sn = P - k x (H - L)."""
    prev = [x for x in cs if x["t"].date() < day]
    if not prev:
        return []
    last = prev[-1]["t"].date()
    y = [x for x in prev if x["t"].date() == last]
    h, l, c = max(x["h"] for x in y), min(x["l"] for x in y), y[-1]["c"]
    p, rng = (h + l + c) / 3, h - l
    lv = [p + d * k * rng for k in FIB_STEPS]
    return [round(v, 2) for v in lv if (v - entry) * d > 0]


def strat_blocks():
    """[(strategy, symbol)] blocked on the dashboard, e.g. (2, "NIFTY"): no new entries there, paper or real."""
    out = set()
    for x in pause_state().get("strat_syms", []):
        m = re.fullmatch(r"(\d+):([A-Z]+)", x) if isinstance(x, str) else None
        if m:
            out.add((int(m.group(1)), m.group(2)))
    return sorted(out)


def strat_syms(n):
    """Symbols Strategy n trades in this bot."""
    return [name for name, b in BOTS.items()
            if (name not in CFG["S1_SKIP"] if n == 1 else any(x is not None and x.strat == n for x in [b.s2, b.s3, *b.extra]))]


def set_strat_block(n, name, on, who):
    with PAUSE_LOCK:
        cur = set(strat_blocks())
        if ((n, name) in cur) == on:
            return False
        cur = cur | {(n, name)} if on else cur - {(n, name)}
        write_pause({**pause_state(), "strat_syms": [f"{a}:{b}" for a, b in sorted(cur)]})
    log.info("strategy %s on %s %s by %s", n, name, "blocked" if on else "unblocked", who)
    tg_setting(who, f"{TAG(n)} on <b>{name}</b>: " + ("<b>BLOCKED</b>\nNo new entries there. Open trades still get their SL, target and exit alerts."
                                              if on else "<b>allowed again</b>"))
    return True


def strat_on(n, name=None):
    """False when Strategy n is switched off on the dashboard (or blocked for symbol `name`): no new entries from it.
    Open trades still exit."""
    if name is not None and (n, name) in strat_blocks():
        return False
    try:
        with open(os.path.join(CFG["DATA_DIR"], "strategies.json"), encoding="utf-8") as f:
            return bool(json.load(f).get(str(n), True))
    except (OSError, ValueError):
        return True


def set_strat(n, on, who):
    with PAUSE_LOCK:
        if strat_on(n) == on:
            return False
        p = os.path.join(CFG["DATA_DIR"], "strategies.json")
        cur = {str(k): strat_on(k) for k in STRATS}
        cur[str(n)] = on
        with open(p + ".tmp", "w", encoding="utf-8") as f:
            json.dump(dict(cur, by=who, at=now_ist().isoformat(timespec="seconds")), f)
        os.replace(p + ".tmp", p)
    log.info("strategy %s %s by %s", n, "on" if on else "off", who)
    tag = TAG(n)
    tg_setting(who, f"{tag} switched <b>{'ON' if on else 'OFF'}</b>" +
            ("" if on else "\nNo new entries from it. Open trades still get their SL, target and exit alerts."))
    return True


SUMMARY_SENT = {"day": None, "n": -1}


def paper_summary():
    """The day's paper summary: once, and again later only if more trades have closed since."""
    if not PAPER:
        return None
    n, day = len(PAPER.closed()) + sum(1 for x in PAPER.stocks if not x["open"]), now_ist().date()
    if SUMMARY_SENT["day"] == day and SUMMARY_SENT["n"] == n:
        return None
    SUMMARY_SENT.update(day=day, n=n)
    return PAPER.message()


def paper_auto():
    """False when automatic paper trades are switched off (BUY alerts still go out)."""
    try:
        with open(os.path.join(CFG["DATA_DIR"], "paper_auto.json"), encoding="utf-8") as f:
            return bool(json.load(f).get("on", True))
    except (OSError, ValueError):
        return True


def set_paper_auto(on, who):
    with PAUSE_LOCK:
        if paper_auto() == on:
            return False
        p = os.path.join(CFG["DATA_DIR"], "paper_auto.json")
        with open(p + ".tmp", "w", encoding="utf-8") as f:
            json.dump({"on": on, "by": who, "at": now_ist().isoformat(timespec="seconds")}, f)
        os.replace(p + ".tmp", p)
    log.info("auto paper trading %s by %s", "on" if on else "off", who)
    tg_setting(who, "📝 <b>Auto paper trading ON</b>: BUY calls open paper trades again." if on else
            "📝 <b>Auto paper trading OFF</b>: BUY calls still come, but no paper trade is opened. Open paper trades still exit.")
    return True


# ============================================================ Telegram
def chat_ids():
    """TELEGRAM_CHAT_ID can hold several IDs separated by commas (people or groups)."""
    return [x.strip() for x in str(CFG["TELEGRAM_CHAT_ID"]).split(",") if x.strip()]


def tg_parts(text, limit=3900):
    """Split a long message between lines: Telegram rejects text over 4096 characters or with a cut HTML tag."""
    parts, cur = [], ""
    for line in text.split("\n"):
        line = line[:limit]
        if cur and len(cur) + 1 + len(line) > limit:
            parts.append(cur)
            cur = line
        else:
            cur = f"{cur}\n{line}" if cur else line
    return parts + [cur] if cur else parts


TG_SENT = {}          # text -> when it was last sent: the exact same message is not sent again within TG_REPEAT_MINUTES
TG_LOCK = threading.Lock()


def tg_repeat(text, chat):
    """True if this exact message already went to this chat within TG_REPEAT_MINUTES (then it is skipped)."""
    now, key = time.time(), (chat, text)
    with TG_LOCK:
        for k in [k for k, v in TG_SENT.items() if now - v > CFG["TG_REPEAT_MINUTES"] * 60]:
            del TG_SENT[k]
        if key in TG_SENT:
            return True
        TG_SENT[key] = now
        return False


def tg_text(text, chat=None):
    if tg_repeat(text, chat):
        log.info("Telegram: same message again, not sent: %s", text[:60].replace("\n", " "))
        return
    print("\n" + text.replace("<b>", "").replace("</b>", "").replace("<i>", "").replace("</i>", "") + "\n")
    tok = CFG["TELEGRAM_TOKEN"]
    for cid in ([chat] if chat else chat_ids()):
        if not tok:
            return
        for part in tg_parts(text):
            try:
                r = requests.post(f"https://api.telegram.org/bot{tok}/sendMessage",
                                  data={"chat_id": cid, "text": part, "parse_mode": "HTML",
                                        "disable_web_page_preview": "true"}, timeout=15)
                if not r.ok:                             # don't log the URL: it contains the bot token
                    log.error("Telegram %s: HTTP %s %s", cid, r.status_code, r.text[:200])
            except requests.RequestException as e:
                log.error("Telegram %s: %s", cid, type(e).__name__)


def tg_setting(who, text):
    """Message about a changed setting. Changes made on the dashboard are not sent (TG_SETTINGS=1 sends them);
    live trading ON / OFF, API keys and trades always are."""
    if who != "dashboard" or CFG["TG_SETTINGS"]:
        tg_text(text)


def tg_photo(png, caption, chat=None):
    if tg_repeat(caption, chat):
        log.info("Telegram: same message again, not sent: %s", caption[:60].replace("\n", " "))
        return
    print("\n" + caption.replace("<b>", "").replace("</b>", "").replace("<i>", "").replace("</i>", "") + "\n")
    tok = CFG["TELEGRAM_TOKEN"]
    if not tok:
        return
    if not png:
        with TG_LOCK:
            TG_SENT.pop((chat, caption), None)        # tg_text checks it again
        tg_text(caption, chat)
        return
    cap = caption if len(caption) <= 1000 else caption[:990] + "…"
    for cid in ([chat] if chat else chat_ids()):
        try:
            requests.post(f"https://api.telegram.org/bot{tok}/sendPhoto",
                          data={"chat_id": cid, "caption": cap, "parse_mode": "HTML"},
                          files={"photo": ("chart.png", png, "image/png")}, timeout=30)
        except requests.RequestException as e:
            log.error("Telegram photo %s: %s", cid, e)


TICK_TF = (0, 1)        # chart-only timeframes built from live ticks: 0 = 1 second, 1 = 1 minute


def floor_t(t, tf, open_t=OPEN_T):
    if tf == 5:
        return t
    if tf == 0:
        return t.replace(microsecond=0)
    s = dt.datetime.combine(t.date(), open_t)
    return s + dt.timedelta(minutes=int((t - s).total_seconds() // 60) // tf * tf)


def agg(cs, tf, open_t=OPEN_T):
    out = []
    for c in cs:
        b = floor_t(c["t"], tf, open_t)
        if out and out[-1]["t"] == b:
            o = out[-1]
            o["h"], o["l"], o["c"] = max(o["h"], c["h"]), min(o["l"], c["l"]), c["c"]
            o["vw"] = c["vw"] or o["vw"]
        else:
            out.append({"t": b, "o": c["o"], "h": c["h"], "l": c["l"], "c": c["c"], "vw": c["vw"]})
    return out


ARW = lambda v: "▲" if v > 0 else "▼" if v < 0 else "•"


# ============================================================ bot
BOTS = {}
PAPER = None               # simulated account (None = off)
STOCKS = None              # long-term stock screener (None = off)
FUND = None                # company results for the Long term menu (needs STOCKS)
IPOS = None                # IPO panel (None = off)
OPTIONS = None             # stock option ideas, paper test (None = off)
LIVE = None                # real orders through the broker (None = not set up)


def zerodha_charges(buy, sell, sym=""):
    """Zerodha option charges (zerodha.com/charges, Dec 2026) for one buy of `buy` Rs and one sell of `sell` Rs premium."""
    mcx = sym in ("CRUDEOIL", "GOLD", "GOLDM", "SILVER", "NATURALGAS")
    brokerage = 20.0 * (buy > 0) + 20.0 * (sell > 0)
    stt = sell * (0.0005 if mcx else 0.0015)                  # CTT 0.05 % (MCX) / STT 0.15 % on the sell premium
    exch = (buy + sell) * (0.000418 if mcx else 0.000325 if sym == "SENSEX" else 0.0003553)
    sebi = (buy + sell) * 10 / 1e7
    stamp = buy * 0.00003
    return round(brokerage + stt + exch + sebi + stamp + 0.18 * (brokerage + exch + sebi), 2)


# what decides how an open trade exits: saved with it, so a restart doesn't turn it into a normal trade
RULE_KEYS = ("sl_only", "close_stop", "fib", "fib_k", "be", "fixed", "r0", "tgt", "lots", "book_at", "bar1", "short")


def pack_rules(tr):
    return {k: tr[k].isoformat() if isinstance(tr[k], dt.datetime) else tr[k] for k in RULE_KEYS if tr.get(k) is not None}


def unpack_rules(r):
    return {k: dt.datetime.fromisoformat(v) if k == "bar1" else v for k, v in (r or {}).items() if k in RULE_KEYS}


class Paper:
    """Simulated account. Follows the bot's signals and never sends an order anywhere.
    LTP = real option premiums on both sides. EST = spot points x DELTA (ignores time decay and IV)."""

    def __init__(self, path=None):
        self.path, self.lock = path, threading.RLock()
        self.capital, self.trades, self.stocks = CFG["PAPER_CAPITAL"], [], []
        self.prices = {}                             # symbol -> (time, price) for the holdings view
        self.reset = CFG["PAPER_RESET"]
        self.topups = []                             # labels of PAPER_TOPUP already added
        if path and os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as f:
                    d = json.load(f)
                self.capital, self.trades = float(d["capital"]), list(d["trades"])
                self.stocks = list(d.get("stocks") or [])
                self.topups = list(d.get("topups") or [])
                if self.reset and d.get("reset") != self.reset:     # fresh start: keep the old file, begin again
                    old = f"{path}.old-{re.sub(r'[^0-9A-Za-z]+', '-', self.reset).strip('-')}"
                    os.replace(path, old)
                    self.capital, self.trades, self.stocks = CFG["PAPER_CAPITAL"], [], []
                    log.info("paper account reset (%s): old trades kept in %s, new balance ₹%,.0f", self.reset, old, self.capital)
                    self.save()
                self.topup()
                self.recharge()
            except (ValueError, KeyError, TypeError) as e:
                bad = f"{path}.bad-{int(time.time())}"
                os.replace(path, bad)                # keep the damaged file, never overwrite it
                log.error("paper file damaged (%s) - moved to %s, starting a new account", e, bad)

    def topup(self):
        """PAPER_TOPUP="100000 2026-12-11": add the amount to the balance once (the label is remembered)."""
        parts = CFG["PAPER_TOPUP"].replace(",", "").split(None, 1)
        if not parts:
            return
        try:
            amt = float(parts[0])
        except ValueError:
            log.error("PAPER_TOPUP should be 'amount label', e.g. 100000 2026-12-11")
            return
        label = parts[1].strip() if len(parts) > 1 else parts[0]
        if amt > 0 and label not in self.topups:
            self.add_money(amt, label)

    def recharge(self):
        """Once: closed trades saved with the old flat PAPER_COST get Zerodha's charges instead (P&L adjusted)."""
        if CFG["PAPER_CHARGES"] != "zerodha":
            return
        n = 0
        for x in self.trades:                        # never fails the load: an odd record is just skipped
            try:
                if x.get("open") is not False or x.get("void") or "charges" in x or \
                        x.get("mode") not in ("LTP", "EST") or not x.get("qty"):
                    continue
                g = x["pnl"] + x.get("cost", 0)
                ch = self.charges(x, g, x.get("prem_out"))
                x["charges"], x["pnl"] = ch, g - ch
                n += 1
            except (KeyError, TypeError, ValueError) as e:
                log.warning("paper: no Zerodha charges for one old trade (%s)", e)
        if n:
            log.info("paper: Zerodha charges applied to %d earlier trades", n)
            self.save()

    def add_money(self, amt, label):
        """Add money to the paper account (PAPER_TOPUP or the dashboard). Trades are kept."""
        with self.lock:
            self.capital += amt
            self.topups.append(label)
            log.info("paper account: ₹%,.0f added (%s), capital ₹%,.0f", amt, label, self.capital)
            self.save()

    def save(self):
        if not self.path:
            return
        try:
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"capital": self.capital, "trades": self.trades, "stocks": self.stocks, "reset": self.reset,
                           "topups": self.topups},
                          f, indent=1)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
        except OSError as e:
            log.error("could not save paper trades: %s", e)

    def find(self, sym):
        return next((x for x in self.trades if x["open"] and x["sym"] == sym), None)

    def closed(self):
        return [x for x in self.trades if not x["open"] and not x.get("void")]

    def free_cash(self):
        return (self.capital + sum(x["pnl"] for x in self.closed()) + self.stock_realised()
                - sum(x["reserve"] for x in self.trades if x["open"])
                - sum(x["cost_in"] for x in self.stocks if x["open"]))

    # ---- stocks bought and sold by hand (paper only)
    def stock_realised(self):
        return sum(x["pnl"] for x in self.stocks if not x["open"])

    def buy_stock(self, sym, name, qty, px):
        """(message, None) or (None, reason)."""
        fee = px * qty * CFG["PAPER_STOCK_COST_PCT"] / 100
        with self.lock:
            cost = px * qty + fee
            if cost > self.free_cash():
                return None, f"Not enough paper cash: needs ₹{cost:,.0f}, free ₹{self.free_cash():,.0f}"
            x = {"id": f"{sym}-{int(time.time() * 1000)}", "sym": sym, "name": name, "qty": qty, "px_in": px, "fee_in": fee,
                 "cost_in": cost, "t": now_ist().isoformat(timespec="seconds"), "open": True}
            self.stocks.append(x)
            self.save()
        return (f"📝 Paper: BOUGHT {qty} {html.escape(sym)} at ₹{px:,.2f} (₹{cost:,.0f} with charges)"), None

    def sell_stock(self, sid, px):
        with self.lock:
            x = next((y for y in self.stocks if y["id"] == sid and y["open"]), None)
            if not x:
                return None
            fee = px * x["qty"] * CFG["PAPER_STOCK_COST_PCT"] / 100
            pnl = px * x["qty"] - fee - x["cost_in"]
            x.update(open=False, px_out=px, fee_out=fee, pnl=pnl, t_out=now_ist().isoformat(timespec="seconds"))
            self.save()
        return (f"📝 Paper: SOLD {x['qty']} {html.escape(x['sym'])} at ₹{px:,.2f}   P&amp;L <b>₹{pnl:+,.0f}</b> after charges")

    def stock_view(self, price_fn):
        """Holdings with the latest price (cached for a minute), plus recent sales."""
        with self.lock:
            rows = [dict(x) for x in self.stocks]
        for x in rows:
            if not x["open"]:
                continue
            hit = self.prices.get(x["sym"])
            if not hit or time.time() - hit[0] > 60:
                try:
                    hit = (time.time(), price_fn(x["sym"]))
                    self.prices[x["sym"]] = hit
                except Exception as e:  # noqa
                    log.debug("price %s: %s", x["sym"], e)
            if hit:
                x["px_now"] = hit[1]
                x["pnl"] = hit[1] * x["qty"] * (1 - CFG["PAPER_STOCK_COST_PCT"] / 100) - x["cost_in"]
        held = [x for x in rows if x["open"]]
        done = sorted((x for x in rows if not x["open"]), key=lambda x: x["t_out"], reverse=True)
        return {"holdings": held, "sold": done[:15], "realised": sum(x["pnl"] for x in done),
                "unrealised": sum(x.get("pnl", 0) for x in held), "invested": sum(x["cost_in"] for x in held),
                "free": self.free_cash()}

    @staticmethod
    def ltp(bot, strike, side, expiry=None):
        """Option premium, or None when missing, too old or from another expiry."""
        if time.time() - bot.chain_t > CFG["PAPER_LTP_SECONDS"] or (expiry and expiry != bot.expiry):
            return None
        return (bot.chain.get(float(strike)) or {}).get("ce_ltp" if side == "CE" else "pe_ltp") or None

    @staticmethod
    def value(x, spot, prem):
        """(P&L in Rs after costs, exit premium or None, LTP/EST)"""
        g, out, mode = Paper.gross(x, spot, prem)
        return g - Paper.charges(x, g, out), out, mode

    @staticmethod
    def gross(x, spot, prem):
        """(P&L in Rs before charges, exit premium or None, LTP/EST)"""
        slip = CFG["PAPER_SLIP"]
        if x.get("short"):                           # option SOLD: profit when its premium falls
            if x["prem_in"] and prem:
                out = prem + slip
                return (x["prem_in"] - out) * x["qty"], out, "LTP"
            pts = (spot - x["spot_in"]) * (1 if x["side"] == "CE" else -1)
            return (pts * x["delta"] - slip * (1 if x["prem_in"] else 2)) * x["qty"], None, "EST"
        if x["prem_in"] and prem:
            out = max(0.0, prem - slip)
            return (out - x["prem_in"]) * x["qty"], out, "LTP"
        pts = (spot - x["spot_in"]) * (1 if x["side"] == "CE" else -1)
        # a real entry premium already includes the buy slippage
        gross = (pts * x["delta"] - slip * (1 if x["prem_in"] else 2)) * x["qty"]
        if x["prem_in"]:
            gross = max(gross, -x["prem_in"] * x["qty"])       # an option buyer can't lose more than the premium
        return gross, None, "EST"

    @staticmethod
    def charges(x, gross, out=None):
        """Rs of brokerage + taxes for one round trip (PAPER_CHARGES=zerodha), else the flat x["cost"]."""
        if CFG["PAPER_CHARGES"] != "zerodha":
            return x["cost"]
        qty = x["qty"] or 0
        p_in = x["prem_in"] or (x.get("spot_in") or 0) * CFG["PAPER_EST_PREM_PCT"] / 100
        p_out = out if out is not None else max(0.0, p_in + (gross / qty if qty else 0) * (-1 if x.get("short") else 1))
        sell, buy = (p_in * qty, p_out * qty) if x.get("short") else (p_out * qty, p_in * qty)
        return zerodha_charges(buy, sell, (x.get("sym") or "").split("-")[0])

    def open(self, bot, tr):
        with self.lock:
            if self.find(bot.pkey):
                return ""
            step, qty = bot.inst["step"], bot.inst["lot"] * tr.get("lots", bot.inst["lots"])
            short = bool(tr.get("short"))
            strike = opt_strike(tr["entry"], step, tr["side"] if not short else "SELL", short)
            opt = ("PE" if tr["side"] == "CE" else "CE") if short else tr["side"]   # a bullish sell = sell the PE
            prem = self.ltp(bot, strike, opt)
            if short:
                prem_in = prem - CFG["PAPER_SLIP"] if prem else None
                reserve = tr["entry"] * qty * CFG["SELL_MARGIN_PCT"] / 100 + CFG["PAPER_COST"]   # margin, not premium
            else:
                prem_in = prem + CFG["PAPER_SLIP"] if prem else None
                reserve = (prem_in * qty if prem_in else tr["rs"]) + CFG["PAPER_COST"]
            free = self.free_cash()
            if reserve > free:
                return f"📝 Paper: SKIPPED, needs ₹{reserve:,.0f} but only ₹{free:,.0f} is free"
            self.trades.append({
                "id": len(self.trades) + 1, "sym": bot.pkey, "strategy": getattr(bot, "strat_name", None) or f"Strategy {bot.strat}", "side": tr["side"], "strike": strike,
                "expiry": bot.expiry if prem_in else None, "qty": qty, "delta": CFG["DELTA"] if short or not CFG["ITM_STEPS"] else CFG["ITM_DELTA"],
                "cost": CFG["PAPER_COST"], "reserve": reserve, "t": tr["t"].isoformat(), "seen": tr["t"].isoformat(),
                "spot_in": tr["entry"], "sl": tr["sl"], "tgt": tr["tgt"], "rs": tr["rs"], "why": tr["why"],
                "prem_in": prem_in, "open": True, "rules": pack_rules(tr), **({"short": True, "opt": opt} if short else {})})
            self.save()
            px = f"₹{prem_in:,.2f}" if prem_in else "no live premium, P&amp;L will be an estimate"
            if short:
                return f"📝 Paper: SOLD {strike:.0f} {opt} x {qty} ({px}, margin ₹{reserve:,.0f} blocked)"
            return f"📝 Paper: BOUGHT {strike:.0f} {tr['side']} x {qty} ({px})"

    def close(self, bot, spot, why, t, live):
        with self.lock:
            x = self.find(bot.pkey)
            if not x:
                return ""
            prem = self.ltp(bot, x["strike"], x.get("opt", x["side"]), x["expiry"]) if live else None
            g, prem_out, mode = self.gross(x, spot, prem)
            ch = self.charges(x, g, prem_out)
            pnl = g - ch
            pts = (spot - x["spot_in"]) * (1 if x["side"] == "CE" else -1)
            x.update(open=False, t_out=t.isoformat(), spot_out=spot, prem_out=prem_out, mode=mode, pts=pts,
                     pnl=pnl, exit_why=why, charges=ch)
            self.save()
            return (f"📝 Paper: {'BOUGHT BACK' if x.get('short') else 'SOLD'} {x['strike']:.0f} {x.get('opt', x['side'])}   P&amp;L <b>₹{pnl:+,.0f}</b> ({mode}, after ₹{ch:,.0f} charges)   "
                    f"Balance ₹{self.capital + sum(y['pnl'] for y in self.closed()):,.0f}")

    def trail(self, sym, sl, lock):
        with self.lock:
            x = self.find(sym)
            if x:
                x["sl"], x["lock"] = sl, lock
                self.save()

    def keep(self, sym, rules):
        """Save the open trade's exit rules (see RULE_KEYS), only when they changed."""
        with self.lock:
            x = self.find(sym)
            if x and x.get("rules") != rules:
                x["rules"] = rules
                self.save()

    def mark(self, sym, t):
        """Remember the last candle already checked, so a restart continues after it."""
        with self.lock:
            x = self.find(sym)
            if x and t.isoformat() > x["seen"]:
                x["seen"] = t.isoformat()
                self.save()

    def restore(self, bot, now=None):
        """After a restart: take over the open trade and check the candles missed while the bot was off."""
        now = now or now_ist()
        iso = now.date().isoformat()
        with self.lock:
            for y in self.closed():                  # today's finished trades: the daily entry limits count them
                if y["sym"] == bot.pkey and y["t"][:10] == iso and y.get("t_out"):
                    bot.trades.append({"side": y["side"], "t": dt.datetime.fromisoformat(y["t"]), "entry": y["spot_in"],
                                       "open": False, "sl": y["sl"], "tgt": y["tgt"], "why": y["why"], "rs": y["rs"],
                                       "exit_px": y["spot_out"], "exit_t": dt.datetime.fromisoformat(y["t_out"]),
                                       "exit_why": y["exit_why"], "pts": y["pts"]})
            x = self.find(bot.pkey)
            if x:
                day = dt.datetime.fromisoformat(x["t"])
                seen = dt.datetime.fromisoformat(x["seen"])
                tr = {"side": x["side"], "t": day, "entry": x["spot_in"], "open": True, "sl": x["sl"],
                      "tgt": x["tgt"], "why": x["why"], "rs": x["rs"], "lock": x.get("lock")}
                tr.update(unpack_rules(x["rules"]) if "rules" in x else bot.default_rules(tr))
                bot.trades.append(tr)
                bot.trade = tr
                bot.status = f"{x['side']} running ({x['why']})"
                same = [c for c in bot.cs if c["t"].date() == day.date() and c["t"] >= day]
                for c in same:
                    if c["t"] <= seen and not (tr.get("close_stop") and c["t"] == day):
                        continue
                    if c["t"].time() >= bot.sess["sqoff"]:
                        tg_text(bot.close_trade(c["o"], "Square-off time", c["t"], live=False))
                    elif tr.get("close_stop"):       # this stop needs a candle CLOSE past it
                        bot.bar(dict(c, t=c["t"] + dt.timedelta(minutes=5)), live=False)
                    else:
                        bot.on_tick(c["l"], c["h"], c["t"], op=c["o"], live=False)
                    if not bot.trade:
                        break
                    x["seen"] = c["t"].isoformat()
                if bot.trade and (now.date() > day.date() or now.time() >= bot.sess["sqoff"]):
                    if same:
                        tg_text(bot.close_trade(same[-1]["c"], "Square-off time", same[-1]["t"], live=False))
                    else:                            # no prices for that day: don't invent a result
                        x.update(open=False, void=True, t_out=now.isoformat(), pnl=0.0, pts=0.0, mode="VOID",
                                 spot_out=None, prem_out=None, exit_why="No price data")
                        bot.trades.remove(tr)
                        bot.trade, bot.status = None, "No signal yet"
                        log.warning("%s paper trade %s voided: no price data", bot.name, x["id"])
                self.save()
            # daily loss limit and cool-down must survive a restart too
            today = [y for y in self.closed() if y["sym"] == bot.pkey and y["pts"] < 0 and y["t_out"][:10] == iso]
            rows = [y for y in bot.trades if y["t"].date() == now.date()]
            if today or rows or (bot.cs and bot.cs[-1]["t"].date() == now.date()):
                if bot.day != now.date():
                    bot.day = now.date()
                    if bot.cs and hasattr(bot, "new_day"):
                        bot.new_day()
                bot.losses = len(today)
                for y in today:
                    bot.last_loss[y["side"]] = dt.datetime.fromisoformat(y["t_out"])
                bot.day_state(rows)

    @staticmethod
    def stats(rows):
        rows = sorted(rows, key=lambda y: y["t_out"])
        win = [y["pnl"] for y in rows if y["pnl"] > 0]
        loss = [y["pnl"] for y in rows if y["pnl"] <= 0]
        bal = peak = dd = 0.0
        for y in rows:
            bal += y["pnl"]
            peak = max(peak, bal)
            dd = max(dd, peak - bal)
        return {"n": len(rows), "wins": len(win), "win_pct": 100 * len(win) / len(rows) if rows else None,
                "pnl": sum(win) + sum(loss), "avg_win": sum(win) / len(win) if win else None,
                "avg_loss": sum(loss) / len(loss) if loss else None,
                "pf": sum(win) / -sum(loss) if sum(loss) < 0 else None, "dd": dd,
                "est": sum(1 for y in rows if y["mode"] == "EST")}

    def view(self, last=15):
        with self.lock:
            rows = [dict(y) for y in self.closed()]
            opens = [dict(y) for y in self.trades if y["open"]]
        day = now_ist().date().isoformat()
        for x in opens:
            b = BOTS.get(x["sym"].split("-S")[0])
            spot = b and (b.spot or (b.a or {}).get("price"))
            if spot:
                x["pnl"], _, x["mode"] = self.value(x, spot, self.ltp(b, x["strike"], x.get("opt", x["side"]), x["expiry"]))
            x["selling"] = bool(b and b.trade and b.sell_req is not None and b.sell_req == b.trade["t"])
        for y in rows:                               # "Retest (7,846)" and "Retest (7,900)" are one setup
            y["setup"] = setup_name(y["why"])
            y["strategy"] = strat_label(y)

        def groups(k):
            return [dict(self.stats([y for y in rows if y[k] == v]), name=v) for v in sorted({y[k] for y in rows})]

        return {"capital": self.capital, "balance": self.capital + sum(y["pnl"] for y in rows) + self.stock_realised(),
                "auto": paper_auto(),
                "today": self.stats([y for y in rows if y["t_out"][:10] == day]), "all": self.stats(rows),
                "open": opens, "setups": groups("setup"), "symbols": groups("sym"), "strategies": groups("strategy"),
                "strategies_today": [dict(self.stats([y for y in rows if y["strategy"] == v and y["t_out"][:10] == day]), name=v)
                                     for v in sorted({y["strategy"] for y in rows if y["t_out"][:10] == day})],
                "recent": sorted(rows, key=lambda y: y["t_out"], reverse=True)[:last]}

    def between(self, d1=None, d2=None, last=15):
        """Paper trades from day d1 to day d2 (ISO dates) for the dashboard's date filter, newest first; no dates =
        the latest ones. A closed trade counts on the day it closed (like "Today"), an open one on the day it opened."""
        v = self.view(None)
        rows, opens = v["recent"], v["open"]
        days = sorted({y["t_out"][:10] for y in rows} | {x["t"][:10] for x in opens})
        out = {"first": days[0] if days else None, "prev": None, "next": None}
        if d1:
            out["prev"] = max((z for z in days if z < d1), default=None)     # nearest earlier day with trades
            out["next"] = min((z for z in days if z > d2), default=None)
            rows = [y for y in rows if d1 <= y["t_out"][:10] <= d2]
            opens = [x for x in opens if d1 <= x["t"][:10] <= d2]
        else:
            rows = rows[:last]
        names = sorted({y["strategy"] for y in rows}, key=lambda z: strat_num(z) or 99)
        return dict(out, stats=self.stats(rows), rows=rows, open=opens,
                    strategies=[dict(self.stats([y for y in rows if y["strategy"] == z]), name=z) for z in names])

    def message(self):
        v = self.view(5)
        a, d = v["all"], v["today"]

        def rs(z):
            return "-" if z is None else f"₹{z:+,.0f}"

        out = ["📝 <b>PAPER TRADING</b> (simulated, no real orders)",
               f"Balance ₹{v['balance']:,.0f}   (started with ₹{v['capital']:,.0f})",
               f"Today: {d['n']} trades, {rs(d['pnl'])}",
               f"All: {a['n']} trades, win rate {fmt(a['win_pct'], 0)}%, {rs(a['pnl'])}",
               f"Avg win {rs(a['avg_win'])} | Avg loss {rs(a['avg_loss'])} | Profit factor {fmt(a['pf'])} | "
               f"Max drawdown ₹{a['dd']:,.0f}"]
        if a["est"]:
            out.append(f"{a['est']} of {a['n']} results are estimates (spot x delta, no time decay)")
        for x in v["open"]:
            out.append(f"📌 OPEN {x['sym']} {x['strike']:.0f} {x['side']}: {rs(x.get('pnl'))} ({x.get('mode', 'no price')})")
        if len(v["strategies"]) > 1 or any(strat_num(g["name"]) != 1 for g in v["strategies"]):
            out.append("\n<b>By strategy</b>")
            out += [f"{g['name']}: {g['n']} trades, {fmt(g['win_pct'], 0)}% wins, {rs(g['pnl'])}" for g in v["strategies"]]
        if v["setups"]:
            out.append("\n<b>By setup</b>")
            out += [f"{g['name']}: {g['n']} trades, {fmt(g['win_pct'], 0)}% wins, {rs(g['pnl'])}" for g in v["setups"]]
        if v["recent"]:
            out.append("\n<b>Latest</b>")
            out += [f"{'✅' if x['pnl'] > 0 else '❌'} {x['t_out'][5:16].replace('T', ' ')} {x['sym']} {x['strike']:.0f} "
                    f"{x['side']} {rs(x['pnl'])} ({x['mode']})" for x in v["recent"]]
        return "\n".join(out)

    def csv_text(self):
        cols = ["id", "sym", "side", "strike", "expiry", "qty", "t", "t_out", "spot_in", "spot_out", "sl", "tgt",
                "prem_in", "prem_out", "pts", "cost", "pnl", "mode", "why", "exit_why", "open"]
        f = io.StringIO()
        w = csv.DictWriter(f, cols, extrasaction="ignore")
        w.writeheader()
        with self.lock:
            w.writerows(self.trades)
        return f.getvalue()


class Bot:
    strat, tag = 1, TAG(1)

    def __init__(self, name="NIFTY", demo=False):
        self.name, self.inst = name, INSTRUMENTS[name]
        self.pkey = name                                # paper trades are filed under this (Strategy 2: NAME-S2)
        self.s2 = None                                 # the Strategy 2 bot on the same prices
        self.man = None                                # trades bought by hand from the chart (paper)
        self.s3 = None                                 # Strategy 3 (MCX range break, paper)
        self.extra = []                                # more paper-only strategies (Strategy 5 RSI support, ...)
        self.sess = self.inst["sess"]
        self.demo = demo
        self.exp_alerts = {}
        self.cs, self.a = [], None
        self.trades, self.trade = [], None
        self.losses, self.day = 0, None
        self.last_loss = {"CE": None, "PE": None}
        self.status = "No signal yet"
        self.signal_now = None
        self.tl_marks = []
        self.pcr, self.chain, self.expiry, self.spot = None, {}, None, None
        self.chain_t = 0           # when the option chain was last updated
        self.sell_req = None       # entry time of the trade the user asked to sell (done at the next price)
        self.mcx_ratio = None      # crude: MCX price / (WTI x USD/INR), once the broker gives an MCX price
        self.src = "WTI × USD/INR (estimate)" if name == "CRUDEOIL" else self.inst.get("src")
        self.paper = None          # simulated account, shared by all bots
        self.cur = None
        self.lock = threading.RLock()   # re-entrant: bars() and full_json() both take it
        self.png = None
        self.last_status = 0
        self.status_sig, self.status_sent = None, 0    # last status sent, so the same one never repeats
        self.pend = None                                # Strategy 1 signal waiting for its pause candle
        self.wait_sent, self.tl_sent = set(), {}       # "don't enter before 10:00" once a day; trendline alerts spaced out
        self.dh = []                                   # first day-high / day-low breaks waiting for the next candle
        self.booked = None                             # profit booked at a level today: no trade that side until it breaks
        self.box, self.box_used = None, None           # tight box waiting for a cross; time of the last box trade
        self.a_cs = []
        self.old60 = []            # 1-hour candles older than our 5-min history
        self.vcache = {}
        self.ticks = collections.deque(maxlen=40000)   # (time, price) of every live price today: 1s / 1m chart

    # ---- helpers
    def bars_since(self, t):
        return sum(1 for c in self.cs if c["t"] > t)

    def cool(self, side):
        t = self.last_loss[side]
        return t is None or self.bars_since(t) > CFG["COOL_BARS"]

    def time_flags(self, t):
        early = t < self.sess["entry_from"]
        late = t >= self.sess["late"]
        sqoff = t >= self.sess["sqoff"]
        return early, late, sqoff

    # ---- candle close
    def on_close(self, notify=True, draw=True, enter=True):
        w = self.cs[-600:]
        a = analyze(w, self.pcr, self.inst)
        if not a:
            return
        c = self.cs[-1]
        events = []
        if self.day != c["t"].date():
            if self.trade and self.day is not None:
                events.append(self.close_trade(self.cs[-2]["c"] if len(self.cs) > 1 else c["c"], "Square-off time", self.cs[-2]["t"]))
            self.day, self.losses = c["t"].date(), 0
        t = c["t"].time()
        early, late, sqoff = self.time_flags(t)
        if self.demo:
            early = late = sqoff = False
        self.signal_now = None

        # exits at candle close
        if self.trade:
            if sqoff:
                events.append(self.close_trade(c["c"], "Square-off time", c["t"]))
            elif self.trade.get("sl_only"):
                pass                                   # S1 first break: only the stop-loss (or square-off) closes it
            elif CFG["EXIT_ON_FLIP"] and ((self.trade["side"] == "CE" and a["bias"] == -1) or
                                          (self.trade["side"] == "PE" and a["bias"] == 1)):
                events.append(self.close_trade(c["c"], "Bias flipped " + ("bearish" if a["bias"] == -1 else "bullish"), c["t"]))

        if self.trade and not sqoff and not self.trade.get("sl_only"):
            m = self.res_check(c, a)
            if m and not (CFG["TG_QUIET"] and self.trade):   # quiet: only when the trade was closed, not "stop moved"
                events.append(m)
        if self.trade and not sqoff and not self.trade.get("sl_only"):
            m = self.candle_trail(c, a)
            if m and not CFG["TG_QUIET"]:
                events.append(m)
        if CFG["DH_RULE"] or (CFG["S1_FIRST_ONLY"] and self.strat == 1):
            self.dh_arm(w, a)
        if not (CFG["S1_FIRST_ONLY"] and self.strat == 1):
            self.res_rebreak(w, a)                     # re-entry after a booked level: off in first-break-only mode
        if self.strat == 1:
            if CFG["S1_FIRST_ONLY"] and CFG["S1_BOX"]:
                self.box_break_arm(w, a)               # uses the box found before this candle
            if not CFG["S1_FIRST_ONLY"] or CFG["S1_BOX"]:
                self.box_arm(w, a)

        # trendline breaks (the chart marks every one; Telegram at most once per TL_ALERT_GAP_MINUTES per line)
        for ev in a["tl_events"]:
            self.tl_marks.append({"t": c["t"], "kind": ev})
            if (c["t"] - self.tl_sent.get(ev, dt.datetime.min)).total_seconds() < CFG["TL_ALERT_GAP_MINUTES"] * 60:
                continue
            line = round((a["sv"] if ev == "sup" else a["rv"]) or 0)
            if self.tl_sent.get(ev + "_line") == (c["t"].date(), line):
                continue                               # the same line broken again: already told
            self.tl_sent[ev], self.tl_sent[ev + "_line"] = c["t"], (c["t"].date(), line)
            if ev == "sup":
                events.append(f"⚠️ <b>{self.name}: SUPPORT TRENDLINE BROKEN</b> at {c['c']:,.2f} (line {fmt(a['sv'])})\nCE side weak - watch for PE on retest")
            else:
                events.append(f"⚠️ <b>{self.name}: RESISTANCE TRENDLINE BROKEN</b> at {c['c']:,.2f} (line {fmt(a['rv'])})\nPE side weak - watch for CE on retest")

        # entries (none while paused)
        day_ok = (CFG["MAX_LOSSES_DAY"] == 0 or self.losses < CFG["MAX_LOSSES_DAY"]) and not day_stop(c["t"].date(), self)
        in_or = a["inor"] and not self.demo
        self.pause_step(c, a, events, notify, enter and day_ok and not (late or sqoff) and not paused(self.name) and strat_on(1, self.name))
        for side in () if paused(self.name) or not strat_on(1, self.name) or self.name in CFG["S1_SKIP"] or                 (CFG["S1_FIRST_ONLY"] and self.strat == 1) else ("CE", "PE"):   # first-break-only: no other S1 entries
            ok = a["ok_" + side.lower()]
            why = s1_news_gate(self, side, a)
            setup = why is not None and all(ok.values()) and self.trade is None and self.cool(side) and day_ok and not in_or \
                and not self.res_blocked(side, c["t"].date())
            if not setup and why is not None and not day_ok and enter and notify and all(ok.values()) and self.trade is None and \
                    self.cool(side) and not in_or and not (early or late or sqoff):
                lo_ = side.lower()
                self.setup_alert(side, c["c"], a["sl_" + lo_], a["tgt_" + lo_], why, c["t"])
            if not setup or not enter:
                continue
            if early:
                if (c["t"].date(), side) in self.wait_sent:
                    break
                self.wait_sent.add((c["t"].date(), side))
                if not CFG["TG_QUIET"]:
                    events.append(f"⏳ <b>WAIT</b> - {self.name} BUY {side} candidate at {c['c']:,.2f} but DON'T ENTER "
                              f"BEFORE {self.sess['entry_from']:%H:%M}")
                break
            if late or sqoff:
                break
            lo = side.lower()
            if CFG["S1_PAUSE"] and not self.demo:
                if self.pend is None:
                    self.pend = {"side": side, "t": c["t"], "fail": c["l"] if side == "CE" else c["h"], "sl": a["sl_" + lo],
                                 "why": why, "n": 0, "pause": None, "pn": 0}
                    self.status = f"{side} signal - waiting for a pause candle"
                break
            self.open_s1(side, c, a["sl_" + lo], a["tgt_" + lo], why, a["rs_" + lo], a, events, notify)
            break

        if self.paper:
            self.paper.mark(self.pkey, c["t"])
        if self.s2:
            self.s2.step(notify, enter)
            if self.s2.paper:
                self.s2.paper.mark(self.s2.pkey, c["t"])
        if self.s3:
            self.s3.step(notify, enter)
            if self.s3.paper:
                self.s3.paper.mark(self.s3.pkey, c["t"])
        for x in self.extra:
            x.step(notify, enter)
            if x.paper:
                x.paper.mark(x.pkey, c["t"])
        if self.man:
            self.man.step(notify)
            if self.man.paper:
                self.man.paper.mark(self.man.pkey, c["t"])
        exp = self.expiry_check(a, w)
        if exp:
            events.append(exp)
        with self.lock:
            self.a, self.a_cs = a, w
            self.vcache.clear()
            if draw or (notify and events):
                self.png = draw_chart(w, a, self.trades, title=f"{self.name} 5-min")
        for e in events:
            if notify:
                tg_photo(self.png, e)

    def open_s1(self, side, c, sl, tgt, why, rs, a, events, notify):
        self.trade = {"side": side, "t": c["t"], "entry": c["c"], "open": True, "sl": sl,
                      "tgt": tgt, "why": why, "rs": rs, "r0": abs(c["c"] - sl)}
        self.set_res(self.trade)
        self.trades.append(self.trade)
        self.status = f"{side} running ({why})"
        self.signal_now = side
        if LIVE and notify and not self.demo:
            LIVE.on_signal(self, self.trade)
        note = self.paper.open(self, self.trade) if self.paper and paper_auto() else \
            ("📝 Paper: not taken, auto paper trading is off" if self.paper else "")
        events.append(self.entry_msg(a) + ("\n" + note if note else ""))

    def pause_step(self, c, a, events, notify, can):
        """Strategy 1 signal waiting for a pause: a small candle that holds, then a close past it = enter."""
        pd = self.pend
        if pd is None or c["t"] <= pd["t"]:
            return
        s = 1 if pd["side"] == "CE" else -1
        if not can or self.trade is not None or c["t"].date() != pd["t"].date() or (c["c"] - pd["fail"]) * s < 0:
            self.pend = None                               # fake breakout / day over / stopped: no trade
            return
        r = c["h"] - c["l"]
        small = r > 0 and abs(c["c"] - c["o"]) <= CFG["S1_PAUSE_BODY"] * r
        pz = pd["pause"]
        if pz is not None and (c["c"] - (pz["h"] if s == 1 else pz["l"])) * s > 0:
            A = a["atr"] or r or 1
            sl = pd["sl"] if CFG["S1_SL_PTS"] >= 0 or CFG["S1_PAUSE_SL"] != "pause" else                 (pz["l"] - 0.1 * A if s == 1 else pz["h"] + 0.1 * A)          # signal candle stop (S1_SL_PTS)
            if CFG["S1_SL_PTS"] < 0 and (c["c"] - sl) * s <= 0.3 * A:
                sl = c["c"] - s * 0.3 * A                  # never a stop inside the noise
            risk = abs(c["c"] - sl)
            self.pend = None
            self.open_s1(pd["side"], c, sl, c["c"] + s * CFG["RR"] * risk, pd["why"] + " + pause confirmed",
                         risk * CFG["DELTA"] * self.inst["lot"] * self.inst.get("lots", CFG["LOTS"]), a, events, notify)
            return
        if small:
            pd["pause"], pd["pn"] = {"h": c["h"], "l": c["l"]}, 0
            return
        if pz is None:
            pd["n"] += 1
            if pd["n"] >= CFG["S1_PAUSE_WAIT"]:
                self.pend = None                           # it never paused: don't chase
        else:
            pd["pn"] += 1
            if pd["pn"] >= CFG["S1_PAUSE_GO"]:
                self.pend = None                           # paused but did not move on

    def entry_msg(self, a):
        tr = self.trade
        side = tr["side"]
        step = self.inst["step"]
        atm = opt_strike(a["price"], step, side)
        ltp = (self.chain.get(float(atm)) or {}).get("ce_ltp" if side == "CE" else "pe_ltp")
        head = "🟢 <b>BUY CE (Call)</b>" if side == "CE" else "🔴 <b>BUY PE (Put)</b>"
        return "\n".join([
            self.tag,
            f"{head} — {self.name} {a['price']:,.2f}",
            f"Option: {atm:.0f} {side} ({'ITM' if CFG['ITM_STEPS'] else 'ATM'})" + (f" @ ₹{ltp:.2f}" if ltp else "") + (f"  exp {self.expiry}" if self.expiry else ""),
            f"Setup: {tr['why']}",
            f"SL (spot): <b>{tr['sl']:,.2f}</b>   " + tgt_text(tr),
            f"Approx. loss if SL hits ({self.inst['lots']} lot x {self.inst['lot']}): ₹{tr['rs']:,.0f}",
            f"BIAS {a['score']:+d}/{CFG['BIAS_MAX']}   4-check {a['trend4']:+d}/4   PCR {fmt(a['pcr'])}",
            f"MARKET: {a['reg_txt']}  ({a['reg_det_plain']})",
            f"PDH (Previous Day High) {fmt(a['pdh'], 0)} | PDL (Previous Day Low) {fmt(a['pdl'], 0)}",
            f"Support {fmt(a['sup'], 0)} | Resistance {fmt(a['res'], 0)} | Psy (Psychological levels) {a['psy_below']:,.0f}/{a['psy_above']:,.0f}",
            "<i>Not advice. Respect your stoploss.</i>"])

    def close_trade(self, px, why, t=None, fill=None, live=True):
        """fill = the price paper trading gets (a stop can fill worse than its level)."""
        tr = self.trade
        pts = (px - tr["entry"]) if tr["side"] == "CE" else (tr["entry"] - px)
        if pts < 0:
            self.losses += 1
            self.last_loss[tr["side"]] = t or now_ist()
        else:
            self.__dict__.get("dh_tried", set()).discard(((t or now_ist()).date(), tr["side"]))   # a fresh entry may come
        tr.update(open=False, exit_px=px, exit_t=t or (self.cs[-1]["t"] if self.cs else now_ist()),
                  exit_why=why, pts=pts)
        self.trade = None
        self.status = {"Stoploss hit": f"{tr['side']} STOPLOSS HIT", "Target hit": f"{tr['side']} TARGET HIT",
                       "Square-off time": f"{tr['side']} closed at square-off"}.get(why, f"{tr['side']} EXIT - {why}")
        icon = "✅" if pts >= 0 else "❌"
        if LIVE and not self.demo:                         # sells only what this strategy bought
            LIVE.on_exit(self.pkey, why)
        # an old candle must not be priced with today's option premium
        live = live and tr["exit_t"].date() == now_ist().date()
        note = self.paper.close(self, px if fill is None else fill, why, tr["exit_t"], live) if self.paper else ""
        day = tr["exit_t"].date()
        stop = day_stop(day, self, sym=False)
        if stop and DAY_STOP_SENT["day"] != day:
            DAY_STOP_SENT["day"] = day
            note += ("\n" if note else "") + f"⛔ <b>DAILY STOP</b>: {stop}. No new trades today for any symbol."
        return (f"{self.tag}\n{icon} <b>{self.name} EXIT {tr['side']}</b> — {why}\n{self.name} {px:,.2f}   "
                f"Result {pts:+.1f} pts (spot)" + ("\n" + note if note else ""))

    def on_tick(self, lo, hi=None, t=None, op=None, live=True):
        had = self.trade
        self.tick_exits(lo, hi, t, op, live)
        just_closed = had is not None and self.trade is None   # no new entry on the price that just closed a trade
        if self.dh and not self.trade and not just_closed:
            self.dh_tick(lo, hi, t, op)
        if self.box and not self.trade and not just_closed:
            self.box_tick(lo, hi, t, op)
        if self.s2:
            self.s2.on_tick(lo, hi, t, op, live)
        if self.s3:
            self.s3.on_tick(lo, hi, t, op, live)
        for x in self.extra:
            x.on_tick(lo, hi, t, op, live)
        if self.man:
            self.man.on_tick(lo, hi, t, op, live)

    def setup_alert(self, side, px, sl, tgt, why, t):
        """Daily stop / day target reached: the setup still goes to Telegram as info only - no trade, no paper trade."""
        if self.demo or not CFG["STOP_ALERTS"]:
            return
        seen = self.__dict__.setdefault("alert_seen", set())
        key = (t.date(), side, round(px, 1))
        if key in seen:
            return
        seen.add(key)
        reason = day_stop(t.date(), self) or f"{self.losses} losing trades today"
        tg_text(f"{self.tag}\nℹ️ <b>{self.name}: setup BUY {side} at {px:,.2f}</b> - NOT taken: {reason}\n"
                f"Setup: {why}\nSL (spot) {sl:,.2f}   Target (spot) {tgt:,.2f}\nNo trade, no paper trade. Info only.")

    def all_bots(self):
        """This symbol's bots: Strategy 1, Strategy 2, Strategy 3, manual."""
        return [b for b in (self, self.s2, self.s3, *self.extra, self.man) if b]

    # ---- first break of the day high / day low after 10:00 (Strategy 1)
    def dh_arm(self, w, a):
        """After a candle close: the FIRST candle after 10:00 that goes above the day high is never bought (it may be a
        fake break). The next DH_BARS candle(s) may buy a CE when price goes above that candle's high and the 15-min
        MACD is above its signal line. Stop = low of the breaking candle. The mirror (first break of the day low) is a PE."""
        c = w[-1]
        self.dh = [x for x in self.dh if x["until"] > c["t"] and x["day"] == c["t"].date()]
        today = [x for x in w if x["t"].date() == c["t"].date()]
        if len(today) < 2 or self.name in CFG["DH_SKIP"] or self.name in CFG["S1_SKIP"] or \
                (not self.demo and c["t"].time() < self.sess["entry_from"]):
            return
        hi, lo, atr = max(x["h"] for x in today[:-1]), min(x["l"] for x in today[:-1]), a["atr"] or 1
        until = c["t"] + dt.timedelta(minutes=5 * (CFG["DH_BARS"] + 1))
        tried = self.__dict__.setdefault("dh_tried", set())
        new = CFG["S1_SL_PTS"] >= 0                    # stop at the 15-min candle of the break (old: the 5-min candle)
        for side, broke, lvl, trig, stop in (("CE", c["h"] > hi, hi, c["h"], s1_stop(w, 1) if new else c["l"] - 0.1 * atr),
                                             ("PE", c["l"] < lo, lo, c["l"], s1_stop(w, -1) if new else c["h"] + 0.1 * atr)):
            if not broke or (c["t"].date(), side) in tried or self.res_blocked(side, c["t"].date()):
                continue
            tried.add((c["t"].date(), side))           # only the first break of the day counts
            self.dh = [x for x in self.dh if x["side"] != side]
            self.dh.append({"side": side, "level": lvl, "trig": trig, "stop": stop, "until": until, "atr": atr,
                            "day": c["t"].date(), "t": c["t"]})

    def dh_tick(self, lo, hi, t, op):
        hi_ = lo if hi is None else hi
        now = t or now_ist()
        for x in list(self.dh):
            d = 1 if x["side"] == "CE" else -1
            if now < x["t"] + dt.timedelta(minutes=5) or now >= x["until"]:
                continue                               # never in the breaking candle itself; only the next candle(s)
            trig = x["trig"]
            if ((hi_ if d == 1 else lo) - trig) * d <= 0:
                continue
            seen = (op if op is not None else lo) if hi is not None else lo
            px = trig if (seen - trig) * d <= 0 else seen
            self.dh.remove(x)
            if (px - trig) * d > 0.5 * x["atr"]:
                continue                               # opened too far past it: don't chase
            self.dh_enter(x, px, now, ("re-entry after the booked level broke" if x.get("re") else
                                       "next candle went above the breaking candle's high") if d == 1 else
                          ("re-entry after the booked level broke" if x.get("re") else
                           "next candle went below the breaking candle's low"))
            break

    # ---- box cross (Strategy 1): the last BOX_BARS candles sit in a tight box -> buy the moment price crosses it
    def box_arm(self, w, a):
        """After each candle close: is there a tight box (height <= BOX_MAX x the average candle of the 20 before it)?"""
        self.box = None
        n, c = CFG["BOX_BARS"], w[-1]
        if not CFG["BOX_RULE"] or self.name in CFG["BOX_SKIP"] or self.name in CFG["S1_SKIP"] or len(w) < n + 20:
            return
        box = w[-n:]
        if box[0]["t"].date() != c["t"].date() or (self.box_used and box[0]["t"] <= self.box_used):
            return                                     # a box lies inside one day, and after the last box trade
        avg = sum(x["h"] - x["l"] for x in w[-n - 20:-n]) / 20
        hi, lo = max(x["h"] for x in box), min(x["l"] for x in box)
        if avg <= 0 or hi - lo > CFG["BOX_MAX"] * avg:
            return
        self.box = {"hi": hi, "lo": lo, "day": c["t"].date(), "t": box[0]["t"], "atr": (a or {}).get("atr") or avg}

    def box_break_arm(self, w, a):
        """First-break-only mode: a 5-min candle going past the box is the signal candle (never bought itself). The next
        candle(s) buy when price goes past its high (PE: low), like the first break of the day; stop from s1_stop."""
        x, c = self.box, w[-1]
        if not x or x["day"] != c["t"].date():
            return
        for side, d, lvl in (("CE", 1, x["hi"]), ("PE", -1, x["lo"])):
            if ((c["h"] if d == 1 else c["l"]) - lvl) * d > 0:
                self.box, self.box_used = None, c["t"]
                self.dh = [y for y in self.dh if y["side"] != side]
                self.dh.append({"side": side, "level": lvl, "trig": c["h"] if d == 1 else c["l"], "stop": s1_stop(w, d),
                                "until": c["t"] + dt.timedelta(minutes=5 * (CFG["DH_BARS"] + 1)), "atr": a["atr"] or 1,
                                "day": c["t"].date(), "t": c["t"], "box": (x["lo"], x["hi"])})
                return

    def box_tick(self, lo, hi, t, op):
        if CFG["S1_FIRST_ONLY"]:
            return                                     # box breaks are armed at the candle close (box_break_arm)
        x, now = self.box, t or now_ist()
        if not x or x["day"] != now.date():
            return
        hi_ = lo if hi is None else hi
        seen = (op if op is not None else lo) if hi is not None else lo
        for d, lvl, sl in ((1, x["hi"], x["lo"]), (-1, x["lo"], x["hi"])):
            if ((hi_ if d == 1 else lo) - lvl) * d > 0:
                px = lvl if (seen - lvl) * d <= 0 else seen
                if CFG["S1_SL_PTS"] >= 0:                  # stop past the breaking candle, not the far side of the box
                    cur = self.cur if self.cur and self.cur["t"].date() == now.date() and not self.demo else None
                    tick = {"t": cur["t"] if cur else now, "l": min(lo, px, cur["l"]) if cur else min(lo, px),
                            "h": max(hi_, px, cur["h"]) if cur else max(hi_, px)}
                    done = [y for y in self.cs if y["t"] < tick["t"]]
                    sl = s1_stop(done, d, tick)            # the 15-min candle the box break happens in
                self.box, self.box_used = None, now
                self.box_enter(d, px, sl, x, now)
                return

    def box_enter(self, d, px, sl, x, t):
        side = "CE" if d == 1 else "PE"
        risk = (px - sl) * d
        per_pt = CFG["DELTA"] * self.inst["lot"] * self.inst["lots"]
        skip = None
        if self.trade:
            skip = "already in a trade"
        elif not self.demo and not (self.sess["entry_from"] <= t.time() < self.sess["late"]):
            skip = "outside entry hours"
        elif paused(self.name) or not strat_on(1, self.name):
            skip = "calls paused / Strategy 1 off"
        elif day_stop(t.date(), self) or (CFG["MAX_LOSSES_DAY"] and self.losses >= CFG["MAX_LOSSES_DAY"]):
            skip = "daily stop"
        elif not self.cool(side):
            skip = "cooling down after a loss"
        elif self.res_blocked(side, t.date()):
            skip = "profit already booked on this side today"
        elif risk <= 0:
            skip = "no room"
        elif CFG["S1_NEWS"] and not self.demo and s1_news_side(self.inst["news"]) == -d:
            skip = "news is " + ("bearish" if d == 1 else "bullish") + " - against this box break"
        elif CFG["BOX_MAX_RISK"] and risk * CFG["DELTA"] * self.inst["lot"] > CFG["BOX_MAX_RISK"]:
            skip = f"risk ₹{risk * per_pt:,.0f} above BOX_MAX_RISK"
        if skip:
            if skip in ("daily stop", "2 losses today"):
                self.setup_alert(side, px, sl, px + d * CFG["BOX_RR"] * risk, f"box break {x['lo']:,.0f} - {x['hi']:,.0f}", t)
            log.info("%s S1 box %s skipped: %s", self.name, side, skip)
            return
        lvl = x["hi"] if d == 1 else x["lo"]
        if CFG["S1_PAUSE"] and not self.demo:              # wait for a pause candle; a close back inside the box = fake
            if self.pend is None:
                self.pend = {"side": side, "t": t, "fail": lvl, "sl": sl, "n": 0, "pause": None, "pn": 0,
                             "why": f"Box break {x['lo']:,.0f} - {x['hi']:,.0f}"}
                self.status = f"{side} box break - waiting for a pause candle"
            return
        self.trade = {"side": side, "t": t, "entry": px, "open": True, "sl": sl, "tgt": px + d * CFG["BOX_RR"] * risk,
                      "why": f"Box break: crossed the {CFG['BOX_BARS']}-candle box {'high' if d == 1 else 'low'} {lvl:,.0f} "
                             f"(box {x['lo']:,.0f} - {x['hi']:,.0f})", "rs": risk * per_pt, "r0": risk,
                      "fixed": True, "box": True}
        self.trades.append(self.trade)
        self.signal_now = side
        if LIVE and not self.demo:
            LIVE.on_signal(self, self.trade)
        note = self.paper.open(self, self.trade) if self.paper and paper_auto() else ""
        tr = self.trade
        atm = round(px / self.inst["step"]) * self.inst["step"]
        msg = "\n".join([
            self.tag,
            f"{'🟢 <b>BUY CE (Call)</b>' if side == 'CE' else '🔴 <b>BUY PE (Put)</b>'} — {self.name} {px:,.2f}  📦 BOX BREAK",
            f"Option: {opt_label(px, self.inst['step'], side)}" + (f"  exp {self.expiry}" if self.expiry else ""),
            f"Setup: price {'went above' if d == 1 else 'went below'} the {CFG['BOX_BARS'] * CFG['TF_MIN'] // 60}-hour box "
            f"{x['lo']:,.0f} - {x['hi']:,.0f} (bought on the cross, not after the candle).",
            f"SL (spot): <b>{tr['sl']:,.2f}</b> (other side of the box)   Target (spot): <b>{tr['tgt']:,.2f}</b>   "
            f"R:R 1:{CFG['BOX_RR']:g}",
            f"Approx. loss if SL hits ({self.inst['lots']} lot x {self.inst['lot']}): ₹{tr['rs']:,.0f}",
            "<i>Not advice. Respect your stoploss.</i>"] + ([note] if note else []))
        if not self.demo:
            tg_photo(self.png, msg)

    def box_text(self):
        if not CFG["BOX_RULE"] or self.name in CFG["BOX_SKIP"] or self.name in CFG["S1_SKIP"]:
            return "Off"
        x = self.box
        if not x:
            return "No tight box now"
        return f"Box {x['lo']:,.0f} - {x['hi']:,.0f}: CE above {x['hi']:,.0f}, PE below {x['lo']:,.0f}"

    def dh_text(self):
        """Dashboard: where the day-high rule stands today."""
        if self.name in CFG["DH_SKIP"] or self.name in CFG["S1_SKIP"]:
            return f"Off for {self.name}"
        if self.booked:
            b = self.booked
            return f"Profit booked at {b['level']:,.0f}: no {b['side']} until it breaks (then a smaller lot)"
        if self.dh:
            x = self.dh[-1]
            return f"{x['side']}: break seen, buy above {x['trig']:,.0f} on the next candle (SL {x['stop']:,.0f})"
        m = self.macd15()
        day = (self.cs[-1]["t"] if self.cs else now_ist()).date()
        done = [s for s in ("CE", "PE") if (day, s) in self.__dict__.get("dh_tried", set())]
        return (f"Waiting for the first break after {self.sess['entry_from']:%H:%M}" if not done else "Used today: " + ", ".join(done)) + \
            ("" if m is None else f"  |  15-min MACD {'above' if m > 0 else 'below'} signal")

    def macd15(self):
        """15-min MACD minus its signal line (finished 15-min candles), or None."""
        cs = self.cs[-900:]
        bars = agg(cs, 15, self.sess["open"])
        if bars and cs and cs[-1]["t"] + dt.timedelta(minutes=5) < bars[-1]["t"] + dt.timedelta(minutes=15):
            bars = bars[:-1]
        h = macd_hist_s([b["c"] for b in bars]) if len(bars) >= 35 else []
        return h[-1] if h else None

    def dh_enter(self, x, px, t, why):
        side, d = x["side"], 1 if x["side"] == "CE" else -1
        risk = (px - x["stop"]) * d
        lots = max(1, int(self.inst["lots"] * CFG["RE_LOT_PCT"] / 100)) if x.get("re") else self.inst["lots"]
        per_pt = CFG["DELTA"] * self.inst["lot"] * lots
        vols = [c.get("v") or 0 for c in self.cs[-3:]]
        skip = None
        if self.trade:
            skip = "already in a trade"
        elif not self.demo and not (self.sess["entry_from"] <= t.time() < self.sess["late"]):
            skip = "outside entry hours"
        elif paused(self.name) or not strat_on(1, self.name):
            skip = "calls paused / Strategy 1 off"
        elif day_stop(t.date(), self) or (CFG["MAX_LOSSES_DAY"] and self.losses >= CFG["MAX_LOSSES_DAY"]):
            skip = "daily stop"
        elif CFG["S1_FIRST_ONLY"] and self.strat == 1 and                 len([y for y in self.trades if y["t"].date() == t.date()]) >= CFG["S1_MAX_DAY"]:
            skip = f"{CFG['S1_MAX_DAY']} S1 entries already today"
        elif CFG["S1_FIRST_ONLY"] and self.strat == 1 and                 any(y["t"].date() == t.date() and not y["open"] and (y.get("pts") or 0) < 0 for y in self.trades):
            skip = "an S1 entry hit its stop-loss today: no more S1 today"
        elif not self.cool(side):
            skip = "cooling down after a loss"
        elif risk <= 0.3 * x["atr"]:
            skip = "stop too close"
        elif risk * CFG["DELTA"] * self.inst["lot"] > CFG["DH_MAX_RISK"]:
            skip = f"risk ₹{risk * CFG['DELTA'] * self.inst['lot']:,.0f} per lot above DH_MAX_RISK"
        elif all(vols) and not vols[-1] >= vols[-2]:
            skip = "volume not rising"                 # only where the feed has volume (indices have none)
        elif CFG["DH_MACD"] and ((m15 := self.macd15()) is None or m15 * d <= 0):
            skip = "15-min MACD not above its signal" if d == 1 else "15-min MACD not below its signal"
        elif CFG["DH_TREND"] and self.a and None not in (self.a["e9"][self.a["i"]], self.a["e21"][self.a["i"]]) and \
                (self.a["e9"][self.a["i"]] - self.a["e21"][self.a["i"]]) * d <= 0:
            skip = "EMA 9 not above EMA 21" if d == 1 else "EMA 9 not below EMA 21"
        if skip:
            if skip in ("daily stop", "2 losses today"):
                self.setup_alert(side, px, x["stop"], px + d * CFG["RR"] * risk, f"day-{'high' if d == 1 else 'low'} break, {why}", t)
            log.info("%s S1 day-%s re-entry %s skipped: %s", self.name, "high" if d == 1 else "low", side, skip)
            return
        lvl = "day high" if d == 1 else "day low"
        self.trade = {"side": side, "t": t, "entry": px, "open": True, "sl": x["stop"], "tgt": px + d * CFG["RR"] * risk,
                      "why": (f"Booked level {x['level']:,.0f} broken, {why} (smaller lot)" if x.get("re") else
                              f"Box break {x['box'][0]:,.0f} - {x['box'][1]:,.0f}, {why}" if x.get("box") else
                              f"First break of the {lvl} {x['level']:,.0f}, {why}"), "rs": risk * per_pt, "r0": risk,
                      "lots": lots, "sl_only": CFG["S1_FIRST_ONLY"] and self.strat == 1,
                      "fib": fib_levels(self.cs, t.date(), d, px) if CFG["S1_FIB_STEPS"] and CFG["S1_FIRST_ONLY"] else []}
        self.set_res(self.trade)
        self.trades.append(self.trade)
        self.signal_now = side
        if LIVE and not self.demo:
            LIVE.on_signal(self, self.trade)
        note = self.paper.open(self, self.trade) if self.paper and paper_auto() else ""
        step, tr = self.inst["step"], self.trade
        atm = round(px / step) * step
        msg = "\n".join([
            self.tag,
            f"{'🟢 <b>BUY CE (Call)</b>' if side == 'CE' else '🔴 <b>BUY PE (Put)</b>'} — {self.name} {px:,.2f}",
            f"Option: {opt_label(px, self.inst['step'], side)}" + (f"  exp {self.expiry}" if self.expiry else ""),
            f"Setup: {tr['why']} (5-min). No entry on the breaking candle (it can be a fake break); "
            f"15-min MACD {'above' if d == 1 else 'below'} its signal.",
            *([f"Smaller size: {lots} lot (profit already booked today)"] if x.get("re") else []),
            f"SL (spot): <b>{tr['sl']:,.2f}</b> ({'low' if d == 1 else 'high'} of the breaking candle)   " + tgt_text(tr),
            f"Approx. loss if SL hits ({lots} lot x {self.inst['lot']}): ₹{tr['rs']:,.0f}",
            "<i>Not advice. Respect your stoploss.</i>"] + ([note] if note else []))
        if not self.demo:
            tg_photo(self.png, msg)

    # ---- Strategy 1 targets = resistance (CE) / support (PE): 15-min and 1-hr swing points, yesterday's and the
    # day before's high (low). Price halts there -> book. Price breaks it -> stay in with a tight stop, next level.
    def res_mode(self):
        return self.strat == 1 and CFG["S1_EXIT"] == "res"

    @staticmethod
    def swings(bars, k=2):
        hs, ls = [], []
        for i in range(k, len(bars) - k):
            w = bars[i - k:i + k + 1]
            if bars[i]["h"] == max(x["h"] for x in w):
                hs.append(bars[i]["h"])
            if bars[i]["l"] == min(x["l"] for x in w):
                ls.append(bars[i]["l"])
        return hs, ls

    def res_levels(self, side, px, t, atr):
        """[(level, label)] beyond px (CE: above, PE: below), nearest first; levels closer than 0.25 ATR are merged
        (the daily one wins, then 1-hr, then 15-min)."""
        d = 1 if side == "CE" else -1
        cs = [c for c in self.cs[-75 * 6:] if c["t"] <= t]
        rank = {"15-min": 0, "1-hr": 1}
        raw = []
        for bars, lab in ((agg(cs[-75 * 3:], 15, self.sess["open"]), "15-min"), (agg(cs, 60, self.sess["open"]), "1-hr")):
            hs, ls = self.swings(bars)
            raw += [(v, lab) for v in (hs if d == 1 else ls)]
        for k, x in enumerate(self.prior_levels(t.date())):
            raw.append((x[0] if d == 1 else x[1], ("yesterday's " if k == 0 else "2-days-ago ") + ("high" if d == 1 else "low")))
        out = []
        for v, lab in sorted({r for r in raw if (r[0] - px) * d > 0}, key=lambda r: r[0] * d):
            if out and abs(v - out[-1][0]) < 0.25 * atr:
                if rank.get(lab, 2) > rank.get(out[-1][1], 2):
                    out[-1] = (v, lab)
                continue
            out.append((v, lab))
        return out

    def set_res(self, tr):
        if not self.res_mode():
            return
        d = 1 if tr["side"] == "CE" else -1
        r0 = tr.get("r0") or abs(tr["entry"] - tr["sl"]) or 1
        atr = (self.a or {}).get("atr") or r0
        lv = [list(x) for x in self.res_levels(tr["side"], tr["entry"], tr["t"], atr)
              if (x[0] - tr["entry"]) * d >= CFG["RES_MIN_R"] * r0]
        if not lv:
            lv = [[tr["entry"] + d * CFG["RR"] * r0, f"1:{CFG['RR']:g} level (no resistance found)"]]
        tr["res"] = lv
        tr["tgt"], tr["tgt_why"] = lv[0]

    def res_check(self, c, a):
        """Candle close: did price halt at the target level (book) or break it (tight stop, next level)?"""
        tr = self.trade
        if not tr or not self.res_mode() or not a or tr.get("fixed"):
            return None
        if "res" not in tr:
            self.set_res(tr)
        lv, d, atr = tr["res"], 1 if tr["side"] == "CE" else -1, a["atr"] or 1
        if not lv:
            return None
        lvl, lab = lv[0]
        word = "" if lab.startswith("1:") else " resistance" if d == 1 else " support"
        if ((c["h"] if d == 1 else c["l"]) - lvl) * d < -0.15 * atr:
            return None                                # not there yet
        if (c["c"] - lvl) * d > 0:                     # closed beyond it: broken, stay in with a tight stop
            lv.pop(0)
            tr["caution"] = True
            if lv:
                tr["tgt"], tr["tgt_why"] = lv[0]
            else:
                tr["tgt_why"] = "no more levels: the stop trails"
            return (f"{self.tag}\n🚀 <b>{self.name} {tr['side']}: {lab}{word} {lvl:,.0f} broken</b> - staying in with a "
                    f"tight stop (under the last 2 candles).\n" +
                    (f"Next target: {lv[0][1]} {lv[0][0]:,.0f}" if lv else "No more levels: the stop keeps trailing."))
        if (c["c"] - tr["entry"]) * d <= 0:
            return None                                # halted but not in profit: the stop decides
        day = c["t"].date()
        self.booked = {"side": tr["side"], "level": lvl, "day": day}
        return self.close_trade(c["c"], f"Profit booked: price halted at {lab}{word} {lvl:,.0f}", c["t"])

    def res_blocked(self, side, day):
        b = getattr(self, "booked", None)
        return bool(b and b["side"] == side and b["day"] == day)

    def res_rebreak(self, w, a):
        """After a booking at a level: no new trade on that side until a candle closes beyond that level; then the
        next candle may re-enter (smaller lot) above that candle's high."""
        b, c = getattr(self, "booked", None), w[-1]
        if not b:
            return
        if b["day"] != c["t"].date():
            self.booked = None
            return
        d = 1 if b["side"] == "CE" else -1
        if (c["c"] - b["level"]) * d <= 0:
            return
        self.booked = None
        atr = a["atr"] or 1
        self.dh = [x for x in self.dh if x["side"] != b["side"]]
        self.dh.append({"side": b["side"], "level": b["level"], "trig": c["h"] if d == 1 else c["l"],
                        "stop": (s1_stop(w, d) if CFG["S1_SL_PTS"] >= 0 else c["l"] - 0.1 * atr if d == 1 else c["h"] + 0.1 * atr),
                        "atr": atr, "re": True,
                        "until": c["t"] + dt.timedelta(minutes=5 * (CFG["DH_BARS"] + 1)), "day": c["t"].date(), "t": c["t"]})

    def res_text(self, px, t, atr, n=3):
        """Dashboard: the next resistance levels above the price."""
        lv = self.res_levels("CE", px, t, atr)[:n] if self.cs else []
        return "  |  ".join(f"{lab.replace(' high', '')} {v:,.0f}" for v, lab in lv) or "-"

    # ---- resistance of the last 2 days
    def prior_levels(self, day):
        """(1st last day high, low), (2nd last day high, low) before `day`, from the candles."""
        days, out = [], {}
        for c in reversed(self.cs):
            d = c["t"].date()
            if d >= day:
                continue
            if d not in out:
                if len(out) == 2:
                    break
                days.append(d)
                out[d] = [c["h"], c["l"]]
            else:
                out[d][0], out[d][1] = max(out[d][0], c["h"]), min(out[d][1], c["l"])
        return [tuple(out[d]) for d in days]

    def level_book(self, tr, lo, hi, t, live):
        d = 1 if tr["side"] == "CE" else -1
        if "lv" not in tr:
            lv = [x[0] if d == 1 else x[1] for x in self.prior_levels(tr["t"].date())]
            y1 = lv[0] if lv else None                  # yesterday's high (CE) / low (PE)
            y2 = lv[1] if len(lv) > 1 else None         # the day before
            ahead = lambda v: v is not None and (v - tr["entry"]) * d > 0
            # yesterday's level: don't sell there, trail tighter; the day before's level, if it is further away: book 100%
            tr["lv"] = {"care": y1 if ahead(y1) else None,
                        "book": y2 if ahead(y2) and (y1 is None or (y2 - y1) * d > 0) else None}
        book, care = tr["lv"]["book"], tr["lv"]["care"]
        best = hi if d == 1 else lo
        if care is not None and not tr.get("caution") and (best - care) * d >= 0:
            tr["caution"] = True                       # passed yesterday's level: the stop now trails under the last 2 candles
        if book is not None and (best - book) * d >= 0:
            return self.close_trade(book, f"Profit booked at the 2-days-ago high {book:,.0f} (resistance)"
                                    if d == 1 else f"Profit booked at the 2-days-ago low {book:,.0f} (support)", t, live=live)
        return None

    # ---- trailing on candle close: under the last candles once 1R is made; lock 90% when stretched far from VWAP
    def candle_trail(self, c, a):
        tr = self.trade
        if not tr or not CFG["TRAIL"] or not a:
            return None
        d = 1 if tr["side"] == "CE" else -1
        r0 = tr.setdefault("r0", abs(tr["entry"] - tr["sl"])) or 1
        atr = a["atr"] or 1
        tr["best"] = (c["h"] if d == 1 else c["l"]) if tr.get("best") is None else \
            (max if d == 1 else min)(tr["best"], c["h"] if d == 1 else c["l"])
        cands, why = [], None
        if tr.get("caution") or (tr["best"] - tr["entry"]) * d >= CFG["TRAIL_START_R"] * r0:
            n = 2 if tr.get("caution") else max(1, CFG["TRAIL_BARS"])
            cands.append(min(x["l"] for x in self.cs[-n:]) - 0.1 * atr if d == 1 else max(x["h"] for x in self.cs[-n:]) + 0.1 * atr)
            why = f"under the last {n} candles" if d == 1 else f"over the last {n} candles"
        vw = a["vw"][a["i"]]
        gain = (c["c"] - tr["entry"]) * d
        if vw is not None and gain > 0 and (c["c"] - vw) * d >= CFG["STRETCH_ATR"] * atr:
            cands.append(tr["entry"] + d * CFG["STRETCH_LOCK"] * gain)
            why = f"price stretched {abs(c['c'] - vw) / atr:.1f} ATR from VWAP: locking {CFG['STRETCH_LOCK']:.0%} of the profit"
        if not cands:
            return None
        new = max(cands) if d == 1 else min(cands)
        if (new - tr["sl"]) * d <= 1e-9:
            return None                                # never loosen the stop
        per_pt = CFG["DELTA"] * self.inst["lot"] * self.inst["lots"]
        lock = (new - tr["entry"]) * d * per_pt
        tr["sl"] = new
        if lock >= 0:
            tr["lock"] = lock
        if self.paper:
            self.paper.trail(self.pkey, new, tr.get("lock"))
        # Telegram: when price is stretched, or the stop moved at least 1 ATR since the last message
        if "stretched" not in (why or "") and abs(new - tr.get("sl_said", tr["entry"] - d * r0)) < atr:
            return None
        tr["sl_said"] = new
        return (f"{self.tag}\n🔒 <b>{self.name} {tr['side']}: trailing SL moved to {new:,.2f}</b> ({why})\n"
                + (f"Locks about ₹{lock:,.0f} ({tr.get('lots', self.inst['lots'])} lot, estimate). " if lock >= 0 else "") +
                (f"Target {tr['tgt']:,.2f} ({tr['tgt_why']})." if tr.get("tgt_why") else "Trade stays open; no fixed target."))

    def keep_rules(self):
        """Save the open trade's exit rules with the paper trade and the live position."""
        tr = self.trade
        if not tr or self.demo:
            return
        rules = pack_rules(tr)
        if self.paper:
            self.paper.keep(self.pkey, rules)
        if LIVE:
            cur = getattr(self, "base", self).cur
            LIVE.keep(self.pkey, tr["t"].isoformat(), tr["sl"], rules, cur and cur["c"])

    saved_rules = staticmethod(unpack_rules)

    def default_rules(self, tr):
        """Exit rules of an open trade saved by a version that didn't store them."""
        if self.strat == 1 and CFG["S1_FIRST_ONLY"]:
            d = 1 if tr["side"] == "CE" else -1
            return {"sl_only": True, "fib": fib_levels(self.cs, tr["t"].date(), d, tr["entry"]) if CFG["S1_FIB_STEPS"] else []}
        return {}

    def day_state(self, rows):
        """After a restart: today's state that only lived in memory (rows = today's trades of this strategy)."""
        if self.strat != 1:
            return
        day = self.day
        cs = [c for c in self.cs if c["t"].date() == day]
        tried = self.__dict__.setdefault("dh_tried", set())
        for side, f, d in (("CE", "h", 1), ("PE", "l", -1)):     # which side already had its first break
            won = max((y["exit_t"] for y in rows if y["side"] == side and not y["open"] and y["pts"] >= 0), default=None)
            best = None
            for c in cs:
                if best is not None and (c[f] - best) * d > 0 and c["t"].time() >= self.sess["entry_from"] and \
                        (won is None or c["t"] > won):
                    tried.add((day, side))
                best = c[f] if best is None or (c[f] - best) * d > 0 else best

    def tick_exits(self, lo, hi=None, t=None, op=None, live=True):
        self.check_exits(lo, hi, t, op, live)
        self.keep_rules()

    def check_exits(self, lo, hi=None, t=None, op=None, live=True):
        """SL / target check on every price (lo/hi = candle range in demo, op = its open for gaps)."""
        if t is None and not self.demo:
            t = now_ist()                              # real exit time, not the start of the 5-min candle
        tr = self.trade
        if not tr:
            self.sell_req = None
            return
        if self.sell_req is not None:
            # only the trade the user chose: never a newer one opened since
            if self.sell_req == tr["t"]:
                self.sell_req = None
                msg = self.close_trade(lo if hi is None else (op if op is not None else lo), "Sold manually", t, live=live)
                if not self.demo:
                    tg_text(msg)
                return
            self.sell_req = None
        gap = lo if hi is None else op               # price actually seen when a stop is jumped over
        sl_fill = tr["sl"] if gap is None else min(tr["sl"], gap) if tr["side"] == "CE" else max(tr["sl"], gap)
        hi = lo if hi is None else hi
        msg = None
        stop_why = f"Trailing stop (locked about ₹{tr['lock']:,.0f})" if tr.get("lock") is not None else             ("Stoploss at entry (breakeven)" if tr["sl"] == tr["entry"] else
             f"Stoploss moved up at Fibonacci {('R' if tr['side'] == 'CE' else 'S')}{tr.get('fib_k')} hit") if tr.get("be") else "Stoploss hit"
        fixed = ((CFG["EXIT_MODE"] == "target" and not self.res_mode()) or tr.get("fixed")) and not tr.get("sl_only")
        if tr.get("close_stop"):
            pass                                       # Groww ORB: the stop is a 1-minute CLOSE past it (on_tick)
        elif tr["side"] == "CE":
            if lo <= tr["sl"]:
                msg = self.close_trade(tr["sl"], stop_why, t, sl_fill, live)
            elif fixed and hi >= tr["tgt"]:
                msg = self.close_trade(tr["tgt"], "Target hit", t, live=live)
        else:
            if hi >= tr["sl"]:
                msg = self.close_trade(tr["sl"], stop_why, t, sl_fill, live)
            elif fixed and lo <= tr["tgt"]:
                msg = self.close_trade(tr["tgt"], "Target hit", t, live=live)
        if not msg and tr.get("sl_only"):              # no target, profit booking or trailing: only the stop-loss,
            d = 1 if tr["side"] == "CE" else -1        # which steps at the Fibonacci levels (and / or breakeven at xR)
            lv, k = tr.get("fib") or [], tr.get("fib_k", 0)
            while k < len(lv) and ((hi if d == 1 else lo) - lv[k]) * d >= 0:
                k += 1
            if k > tr.get("fib_k", 0):
                new = tr["entry"] if k == 1 else lv[k - 2]   # R1 -> entry; R2 -> R1; R3 -> R2 ...
                tr["fib_k"] = k
                if (new - tr["sl"]) * d > 0:           # never moves back
                    tr["sl"], tr["be"] = new, True
                    if self.paper:
                        self.paper.trail(self.pkey, tr["sl"], None)
                    name = ("R" if d == 1 else "S") + str(k)
                    if not CFG["TG_QUIET"] and not self.demo:
                        tg_text(f"🛡 <b>{self.name}</b> {tr['side']}: price reached Fibonacci {name} {lv[k - 1]:,.2f} - "
                                f"stop-loss moved to {new:,.2f}" + (" (the entry: no loss now)" if k == 1 else ""))
            if CFG["S1_BREAKEVEN_R"] > 0 and self.strat == 1 and not tr.get("be") and tr.get("r0") and                     ((hi if d == 1 else lo) - tr["entry"]) * d >= CFG["S1_BREAKEVEN_R"] * tr["r0"]:
                tr["sl"], tr["be"] = tr["entry"], True
                if self.paper:
                    self.paper.trail(self.pkey, tr["sl"], None)
                msg = None if CFG["TG_QUIET"] else (f"🛡 <b>{self.name}</b> {tr['side']}: up {CFG['S1_BREAKEVEN_R']:g}R - "
                                                    f"stop-loss moved to the entry {tr['entry']:,.2f} (no loss now)")
        elif not msg and CFG["TP_RS_LOT"] > 0:
            # take profit at Rs TP_RS_LOT for each lot (estimated: spot points x delta x lot size)
            d = 1 if tr["side"] == "CE" else -1
            tp = tr["entry"] + d * CFG["TP_RS_LOT"] / (CFG["DELTA"] * self.inst["lot"])
            if (hi if d == 1 else lo) * d >= tp * d:
                msg = self.close_trade(tp, f"Profit ₹{CFG['TP_RS_LOT']:,.0f} a lot booked", t, live=live)
        if not msg and CFG["BOOK_LEVELS"] and not self.res_mode() and not tr.get("fixed") and not tr.get("sl_only"):
            msg = self.level_book(tr, lo, hi, t, live)
        if not msg and not tr.get("sl_only"):
            # after the stop check: within one candle the low may have come before the high
            msg = self.trail(tr, hi if tr["side"] == "CE" else lo)
            if CFG["TG_QUIET"]:
                msg = None                           # "stop moved": shown on the dashboard, not sent
        if msg and not self.demo:
            tg_text(msg)

    def to_mcx(self, ratio, label):
        """Move everything still at the WTI x USD/INR level onto the MCX level, once (so the chart doesn't jump)."""
        k = lambda v: None if v is None else v * ratio
        with self.lock:
            for c in self.cs + ([self.cur] if self.cur else []) + self.old60:
                if c.get("src") != "mcx":
                    c["o"], c["h"], c["l"], c["c"] = k(c["o"]), k(c["h"]), k(c["l"]), k(c["c"])
            for tr in self.trades:
                for f in ("entry", "sl", "tgt", "best", "exit_px", "r0", "book_at"):
                    if tr.get(f) is not None:
                        tr[f] = k(tr[f])
                if tr.get("fib"):
                    tr["fib"] = [k(v) for v in tr["fib"]]
            if self.paper:
                with self.paper.lock:
                    x = self.paper.find(self.pkey)
                    if x:
                        x["spot_in"], x["sl"], x["tgt"] = k(x["spot_in"]), k(x["sl"]), k(x["tgt"])
                        self.paper.save()
            self.mcx_ratio, self.src = ratio, f"MCX {label} (live from broker)"
            self.vcache.clear()
        log.info("%s: now on MCX prices (%s), older candles x %.4f", self.name, label, ratio)

    def trail(self, tr, best):
        """Move the stop-loss up (CE) / down (PE) when the best profit reaches a step. Returns the message or None."""
        if not CFG["TRAIL"]:
            return None
        d = 1 if tr["side"] == "CE" else -1
        tr["best"] = best if tr.get("best") is None else (max if d == 1 else min)(tr["best"], best)
        per_pt = CFG["DELTA"] * self.inst["lot"]       # the Rs steps are per 1 lot: more lots don't tighten the stop
        lots = tr.get("lots", self.inst["lots"])
        lock = trail_lock((tr["best"] - tr["entry"]) * d * per_pt)
        if lock is None:
            return None
        new = tr["entry"] + d * lock / per_pt
        if (new - tr["sl"]) * d <= 1e-9:
            return None                              # never loosen the stop
        lock *= lots
        tr["sl"], tr["lock"] = new, lock
        if self.paper:
            self.paper.trail(self.pkey, new, lock)
        # Telegram only when the stop has moved at least 1 ATR since the last message (it can move every few ticks)
        atr = (self.a or {}).get("atr") or 0
        said = tr.get("sl_said")
        if said is not None and abs(new - said) < atr:
            return None
        tr["sl_said"] = new
        return (f"{self.tag}\n🔒 <b>{self.name} {tr['side']}: trailing SL moved to {new:,.2f}</b>\n"
                f"Locks about ₹{lock:,.0f} profit ({lots} lot, estimate). Best so far {tr['best']:,.2f}" +
                (f", target {tr['tgt']:,.2f} ({tr['tgt_why']})" if tr.get("tgt_why") else
                 f", target {tr['tgt']:,.2f}" if CFG["EXIT_MODE"] == "target" else ". No fixed target: the stop keeps trailing."))

    # ---- the ENTER / DON'T ENTER message (same order as the Pine script)
    def guide(self, a):
        now = now_ist()
        t = now.time() if not self.demo else dt.time(12, 0)
        early, late, sqoff = self.time_flags(t)
        tr = self.trade
        day_ok = CFG["MAX_LOSSES_DAY"] == 0 or self.losses < CFG["MAX_LOSSES_DAY"]
        b = a["bias"]
        risk_rs = a["rs_pe"] if b == -1 else a["rs_ce"]
        room = a["room_ce"] if b == 1 else a["room_pe"] if b == -1 else False
        if self.signal_now:
            st, msg = 2, f"BUY {self.signal_now} NOW"
            why = f"Signal on candle close  |  SL {fmt(tr['sl'])}  |  Target {fmt(tr['tgt'])}" if tr else ""
        elif tr:
            st, msg = 3, "IN TRADE - DON'T ADD MORE"
            why = f"Follow your plan  |  SL {fmt(tr['sl'])}  |  Target {fmt(tr['tgt'])}"
        elif paused(self.name):
            st, msg = 1, "CALLS PAUSED"
            why = "New BUY calls are paused. Press Start on the dashboard or send /resume"
        elif self.strat == 1 and self.name in CFG["S1_SKIP"]:
            st, msg = 1, "STRATEGY 3 (MCX) ONLY"
            why = f"Strategy 1 doesn't trade {self.name}. Strategy 3: " + (self.s3.text() if self.s3 else "off")
        elif not strat_on(1, self.name):
            st, msg = 1, "STRATEGY 1 OFF"
            why = f"Strategy 1 is switched off or blocked for {self.name} on the dashboard (Intraday page)" + (" - Strategy 2 still runs" if self.s2 and strat_on(2, self.name) else "")
        else:
            st, msg = 0, "DON'T ENTER NOW"
            ef, lt = self.sess["entry_from"], self.sess["late"]
            if not self.demo and (now.weekday() >= 5 or not (self.sess["open"] <= t < self.sess["close"])):
                why = "Market closed - showing the last session"
            elif t < ef:
                why = f"Before {ef:%H:%M} - let the market settle"
            elif late or sqoff:
                why = f"After {lt:%H:%M} - too late for a new trade"
            elif day_stop(now.date(), self):
                why = f"DAILY STOP: {day_stop(now.date(), self)} - no new trades today"
            elif not day_ok:
                why = f"{self.losses} losing trades today - stop for today, protect your capital"
            elif (b == 1 and not self.cool("CE")) or (b == -1 and not self.cool("PE")):
                why = "Just took a loss on this side - cooling down, no revenge trade"
            elif a["regime"] in (2, 3):
                why = ("CHOPPY market - " if a["regime"] == 2 else "SIDEWAYS market - ") + a["reg_why"]
            elif (b == 1 and a["regime"] == -1) or (b == -1 and a["regime"] == 1):
                why = f"Bias says {'CE' if b == 1 else 'PE'} but market is {a['reg_txt']} - don't fight the trend"
            elif b != 0 and not a["adx_ok"]:
                why = f"Choppy / sideways market (ADX {a['adx']:.0f} < {CFG['ADX_MIN']}) - signals fail here"
            elif b == 0:
                why = f"No clear direction (score {a['score']:+d}/{CFG['BIAS_MAX']}) - need +{CFG['BIAS_THR']} or -{CFG['BIAS_THR']}"
            elif (b == 1 and a["trend4"] < 3) or (b == -1 and a["trend4"] > -3):
                why = (f"4-check (Trendline, VWAP, EMA 9/21, Prev close) is {a['trend4']:+d}/4 - need "
                       f"{'+3' if b == 1 else '-3'} to agree with the {'CE' if b == 1 else 'PE'} bias")
            elif risk_rs / self.inst["lots"] > CFG["MAX_RISK"]:
                why = f"Estimated delta risk Rs {risk_rs:,.0f} is above your max {CFG['MAX_RISK']:,.0f} - wait for a pullback"
            elif not room:
                why = (f"Too close to resistance {fmt(a['res'])} - no room to target" if b == 1
                       else f"Too close to support {fmt(a['sup'])} - no room to target")
            else:
                st, msg = 1, "WAIT FOR SIGNAL"
                why = ("CE side - wait for a pullback to VWAP / support / trendline and a GREEN candle close" if b == 1
                       else "PE side - wait for a pullback to VWAP / resistance / trendline and a RED candle close")
        return st, msg, why

    def four_text(self, a, with_pcr=True, plain=False):
        p = a["info"]["pcr"]
        pcr_txt = ("neutral" if p == 0 else ("bullish" if p == 1 else "bearish") if a["sug4"] == 0
                   else "AGREES" if p == a["sug4"] else "DISAGREES - be careful")
        side = "BUY CE side" if a["sug4"] == 1 else "BUY PE side" if a["sug4"] == -1 else "MIXED - no trade"
        return (f"4-CHECK:  Trendline {ARW(a['s_tl'])}   VWAP {ARW(a['s']['vwap'])}   EMA 9/21 {ARW(a['s']['ema'])}   "
                f"{'PDC (Previous Day Close)' if plain else 'Prev close'} {ARW(a['s']['prev'])}   =  {a['trend4']:+d}/4  ->  {side}"
                + (f"   |   PCR {fmt(a['pcr'])} {pcr_txt}" if with_pcr else ""))

    def status_msg(self):
        a = self.a
        st, msg, why = self.guide(a)
        icon = ["⛔", "⏳", "✅", "📌"][st]
        b = a["bias"]
        lines = [f"📊 <b>{self.name} {self.spot or a['price']:,.2f}</b>  ({fmt(a['chg'])}%)   ⏰ {now_ist():%H:%M}",
                 f"{icon} <b>{msg}</b>", why,
                 f"MARKET: <b>{a['reg_txt']}</b>  ({a['reg_det_plain']})",
                 f"BIAS: <b>{'BUY CE SIDE' if b == 1 else 'BUY PE SIDE' if b == -1 else 'NO TRADE - WAIT'}</b> ({a['score']:+d}/{CFG['BIAS_MAX']}, need {CFG['BIAS_THR']})",
                 f"PCR: <b>{fmt(a['pcr'])}</b> " + ("bullish" if a["info"]["pcr"] > 0 else "bearish" if a["info"]["pcr"] < 0 else "neutral") + " (info only)",
                 f"Resistance <b>{fmt(a['res'], 0)}</b> | Support <b>{fmt(a['sup'], 0)}</b>",
                 f"Psy (Psychological levels) {a['psy_below']:,.0f} / {a['psy_above']:,.0f}   (nearest {a['near_psy']:,.0f})",
                 f"PDH (Previous Day High) {fmt(a['pdh'], 0)} | PDL (Previous Day Low) {fmt(a['pdl'], 0)} | "
                 f"PDC (Previous Day Close) {fmt(a['pdc'], 0)}",
                 f"VWAP {fmt(a['vw'][-1])} {'Above' if a['price'] > a['vw'][-1] else 'Below'} | EMA 9/21 "
                 f"{'Up' if a['s']['ema'] > 0 else 'Down'} | RSI {fmt(a['rsi'][-1], 0)}",
                 self.four_text(a, plain=True).replace("   ", " ")]
        if self.trade:
            tr = self.trade
            lines.append(f"📌 In trade: {tr['side']} from {tr['entry']:,.2f} | SL {tr['sl']:,.2f} | T {tr['tgt']:,.2f}")
        return "\n".join(lines)

    def send_status(self, force=False):
        """Status message. In "change" mode it goes out only when the side or the state changes (never the same twice),
        at most every STATUS_GAP_MINUTES, and not while the market is closed."""
        if not self.a or CFG["STATUS_MODE"] == "off" and not force:
            return False
        st, msg, why = self.guide(self.a)
        if not force and CFG["STATUS_MODE"] != "every":
            if why.startswith("Market closed"):
                return False
            day = now_ist().date()
            sig = (day, st, msg, self.a["bias"] if st == 1 else 0, self.trade and self.trade["side"],
                   self.trade and self.trade["t"])
            seen = self.__dict__.setdefault("status_seen", set())
            if sig == self.status_sig or sig in seen or time.time() - self.status_sent < CFG["STATUS_GAP_MINUTES"] * 60:
                return False                           # nothing new: the same state was already sent today
            seen.add(sig)
            self.status_seen = {x for x in seen if x[0] == day}
            self.status_sig = sig
        self.status_sent = time.time()
        with self.lock:
            png = self.png
        tg_photo(png, self.status_msg())
        return True

    # ---- timeframes
    def bars(self, tf):
        """All candles of a timeframe (5 / 15 / 60 minutes; 0 = 1 second and 1 = 1 minute from live ticks)."""
        if tf == 5:
            return self.cs
        if tf in TICK_TF:
            with self.lock:
                ticks = list(self.ticks)
            out = []
            for t, px in ticks:
                b = floor_t(t, tf, self.sess["open"])
                if out and out[-1]["t"] == b:
                    o = out[-1]
                    o["h"], o["l"], o["c"] = max(o["h"], px), min(o["l"], px), px
                else:
                    out.append({"t": b, "o": px, "h": px, "l": px, "c": px, "vw": None})
            return out[-3600:]                            # 1 s: the last hour
        bars = agg(self.cs, tf, self.sess["open"])
        if tf == 60 and self.old60 and bars:
            first = bars[0]["t"].date()
            bars = [b for b in self.old60 if b["t"].date() < first] + bars
        return bars

    def key(self, tf):
        if tf in TICK_TF:                                 # full reload once a minute; the live bar fills in between
            return f"{tf}-{now_ist():%H%M}-{len(self.ticks) > 0}"
        return f"{tf}-{len(self.cs)}-{self.cs[-1]['t'].isoformat() if self.cs else ''}"

    def view(self, tf):
        """(window, analysis) for a timeframe."""
        if tf == 5:
            return self.a_cs, self.a
        k = ("view", self.key(tf), None if self.pcr is None else round(self.pcr, 2))
        if k not in self.vcache:
            w = self.bars(tf)[-600:]
            self.vcache[k] = (w, analyze(w, self.pcr, self.inst))
        return self.vcache[k]

    def full_json(self, tf):
        """Whole history + indicator lines for one timeframe (loaded once, then on each new candle)."""
        k = ("full", self.key(tf))
        if k in self.vcache:
            return self.vcache[k]
        with self.lock:
            bars = list(self.bars(tf))
        if len(bars) < 2:
            return {"ready": False}
        S = compute(bars)
        ts = lambda t: int((t - dt.datetime(1970, 1, 1)).total_seconds())

        def ser(arr, gap_day=False):
            out = []
            for j, c in enumerate(bars):
                v = arr[j]
                if v is None or (gap_day and j and c["t"].date() != bars[j - 1]["t"].date()):
                    out.append({"time": ts(c["t"])})          # whitespace keeps both panes aligned
                else:
                    out.append({"time": ts(c["t"]), "value": round(v, 2)})
            return out

        d = {"ready": True, "key": self.key(tf), "tf": tf,
             "candles": [{"time": ts(c["t"]), "open": round(c["o"], 2), "high": round(c["h"], 2),
                          "low": round(c["l"], 2), "close": round(c["c"], 2)} for c in bars],
             "vwap": ser(S["vw"], gap_day=tf != 60), "ema9": ser(S["e9"]), "ema21": ser(S["e21"]),
             "bbu": ser(S["bbu"]), "bbm": ser(S["bbm"]), "bbl": ser(S["bbl"]),
             "rsi": ser(S["rsi"]), "pdc": ser(S["pdc"]), "pdh": ser(S["pdh"]), "pdl": ser(S["pdl"]),
             "st": ser([None if S["st"][j] is None else (bars[j]["l"] if S["st"][j] > 0 else bars[j]["h"]) for j in range(len(bars))])}
        self.vcache[k] = d
        return d

    # ---- dashboard data (refreshed every 3 s)
    def state_json(self, tf=5):
        with self.lock:
            cur = dict(self.cur) if self.cur else None
        if tf in TICK_TF and len(self.bars(tf)) < 2:
            return {"ready": False, "why": "1s / 1m candles start when live prices come in (market hours)"}
        cs, a = self.view(tf) if tf not in TICK_TF else (None, None)
        overlays = True
        if not a:                                 # too few candles on this timeframe: panels from 5-min
            cs, a, overlays = self.a_cs, self.a, False
            if not a:
                return {"ready": False}
        ts = lambda t: int((t - dt.datetime(1970, 1, 1)).total_seconds())
        r2 = lambda x: None if x is None else round(x, 2)
        fl = lambda t: floor_t(t, tf, self.sess["open"])
        live = None
        if tf in TICK_TF:
            tb = self.bars(tf)
            if tb:
                c = tb[-1]
                live = {"time": ts(c["t"]), "open": round(c["o"], 2), "high": round(c["h"], 2),
                        "low": round(c["l"], 2), "close": round(c["c"], 2)}
        elif cur:
            b = fl(cur["t"])
            part = [c for c in self.cs[-15:] if fl(c["t"]) == b] + [cur]
            tfbars = self.bars(tf)
            if not tfbars or b >= tfbars[-1]["t"]:
                live = {"time": ts(b), "open": round(part[0]["o"], 2), "high": round(max(x["h"] for x in part), 2),
                        "low": round(min(x["l"] for x in part), 2), "close": round(cur["c"], 2)}
        n = len(cs)
        tls = []
        for kind, tl in (("sup", a["stl"]), ("res", a["rtl"])):
            if tl and overlays:
                v1 = tl_value(tl, n - 1)
                tls.append({"kind": kind, "broken": tl["broken"],
                            "title": ("Support TL " if kind == "sup" else "Resistance TL ") + ("BROKEN" if tl["broken"] else ""),
                            "points": [{"time": ts(cs[tl["b1"]]["t"]), "value": r2(tl["p1"])},
                                       {"time": ts(cs[n - 1]["t"]), "value": r2(v1)}]})
        markers = []
        # Strategy 1 trades, then Strategy 2 trades (labelled "S2", entry line in purple)
        both = [(tr, "") for tr in self.trades] + [(tr, "S2 ") for tr in (self.s2.trades if self.s2 else [])] + \
               [(tr, "S3 ") for tr in (self.s3.trades if self.s3 else [])] + \
               [(tr, x.short + " ") for x in self.extra for tr in x.trades] + \
               [(tr, "MANUAL ") for tr in (self.man.trades if self.man else [])]
        for tr, pre in both:
            up = tr["side"] == "CE"
            markers.append({"time": ts(fl(tr["t"])), "position": "belowBar" if up else "aboveBar",
                            "color": ("#76ff03" if up else "#ff1744") if not pre else ("#e040fb" if up else "#ff80ab"),
                            "shape": "arrowUp" if up else "arrowDown", "text": pre + "BUY " + tr["side"]})
            if not tr["open"] and tr.get("exit_t"):
                win = tr["pts"] >= 0
                markers.append({"time": ts(fl(tr["exit_t"])), "position": "aboveBar" if up else "belowBar",
                                "color": "#43a047" if win else "#e53935", "shape": "circle",
                                "text": f"{pre}EXIT {tr['side']} {tr['pts']:+.1f} pts"})
        for m in self.tl_marks:
            markers.append({"time": ts(fl(m["t"])), "position": "belowBar" if m["kind"] == "sup" else "aboveBar",
                            "color": "#ff9800", "shape": "square", "text": "TL break"})
        markers.sort(key=lambda m: m["time"])
        last_t = live["time"] if live else ts(self.bars(tf)[-1]["t"])
        segs = []
        for tr, pre in both:
            t0 = ts(fl(tr["t"]))
            t1 = ts(fl(tr["exit_t"])) if not tr["open"] else last_t
            if t1 <= t0:
                t1 = t0 + tf * 60
            for key, col, style in (("entry", "#e040fb" if pre else "#2196f3", 0), ("sl", "#ff1744", 2), ("tgt", "#76ff03", 2)):
                segs.append({"color": col, "style": style, "points": [{"time": t0, "value": r2(tr[key])},
                                                                       {"time": t1, "value": r2(tr[key])}]})
            if not tr["open"]:
                segs.append({"color": "#76ff03" if tr["pts"] >= 0 else "#ff1744", "style": 1,
                             "points": [{"time": t0, "value": r2(tr["entry"])}, {"time": t1, "value": r2(tr["exit_px"])}]})
        st, msg, why = self.guide(a)
        return {"ready": True, "key": self.key(tf), "tf": tf, "live": live,
                "trendlines": tls, "markers": markers, "segments": segs, "zones": a["zones"] if overlays else [],
                "levels": {"support": a["sup"], "resistance": a["res"], "psy": [a["psy_below"], a["psy_above"]],
                           "psy_major": a["psy_major"]},
                "banner": {"state": st, "msg": msg, "why": why, "signal": self.signal_now,
                           "market": f"MARKET: {a['reg_txt']}   ({a['reg_det']})", "regime": a["regime"],
                           "four": self.four_text(a, with_pcr=False), "sug4": a["sug4"]},
                "src": self.src, "spot": self.spot or a["price"], "chg": r2(a["chg"]), "updated": now_ist().strftime("%d-%b %H:%M:%S"),
                "table": self.table_rows(a), "scanner": self.scanner_table(self.a)}

    def table_rows(self, a):
        b, s, info, tr = a["bias"], a["s"], a["info"], self.trade
        mc, bb = info["macd_cross"], info["bb"]
        macd_txt = ("-" if mc is None else f"Crossed {'up' if mc[0] > 0 else 'down'} "
                    + ("now" if mc[1] == 0 else f"{mc[1]} candle{'s' if mc[1] > 1 else ''} ago")) + \
            (", bullish" if info["macd"] > 0 else ", bearish" if info["macd"] < 0 else ", fading")
        col = lambda v: "up" if v > 0 else "dn" if v < 0 else "nt"
        vw = a["vw"][-1]
        cur_risk = a["risk_pe"] if b == -1 else a["risk_ce"]
        cur_rs = a["rs_pe"] if b == -1 else a["rs_ce"]
        rs_now = tr["rs"] if tr else cur_rs
        rw = (abs(tr["tgt"] - tr["entry"]) if tr else cur_risk * CFG["RR"]) * CFG["DELTA"] * self.inst["lot"] * self.inst["lots"]
        day_ok = self.losses < CFG["MAX_LOSSES_DAY"]
        all_n, all_rs = day_totals(now_ist().date(), self)
        stop_now = day_stop(now_ist().date(), self)
        t = now_ist().time()
        early = t < self.sess["entry_from"] and not self.demo
        sv, rv = a["sv"], a["rv"]
        tl_txt = (("Sup " + fmt(sv) + (" BROKEN" if a["stl"]["broken"] else "")) if sv else "Sup -") + "  |  " + \
                 (("Res " + fmt(rv) + (" BROKEN" if a["rtl"]["broken"] else "")) if rv else "Res -")
        left = [
            ["BIAS", f"{'BUY CE SIDE' if b == 1 else 'BUY PE SIDE' if b == -1 else 'NO TRADE - WAIT'}  ({a['score']:+d}/{CFG['BIAS_MAX']}, need {CFG['BIAS_THR']})", col(b)],
            ["vs Prev close", f"{fmt(a['pdc'])}  {fmt(a['chg'])}%", col(a["chg"] or 0)],
            ["VWAP", f"{fmt(vw)}  {'Above' if a['price'] > vw else 'Below'}", col(s["vwap"])],
            ["EMA 9/21", "Uptrend" if s["ema"] > 0 else "Downtrend", col(s["ema"])],
            ["Opening range", "Forming..." if a["orh"] is None or a["inor"] else f"{fmt(a['orl'])} - {fmt(a['orh'])}", col(s["or"])],
            ["RSI 14", f"{fmt(a['rsi'][-1], 0)}  {'Bullish' if s['rsi'] > 0 else 'Bearish' if s['rsi'] < 0 else 'Neutral'}", col(s["rsi"])],
            ["15-min trend", "Up" if s["htf"] > 0 else "Down" if s["htf"] < 0 else "-", col(s["htf"])],
            [f"Bollinger {CFG['BB_LEN']}, {CFG['BB_MULT']:g} (info only)", "-" if bb[0] is None else f"{fmt(bb[0])} - {fmt(bb[2])}  " +
             ("Above upper band" if a["price"] > bb[2] else "Below lower band" if a["price"] < bb[0] else "Inside"),
             "nt" if bb[0] is not None and not bb[0] <= a["price"] <= bb[2] else "w"],
            ["PCR (info only)", "-" if a["pcr"] is None else
             f"{fmt(a['pcr'])}  {'Bullish' if info['pcr'] > 0 else 'Bearish' if info['pcr'] < 0 else 'Neutral'}", col(info["pcr"])],
            ["MACD hist (info only)", macd_txt, col(info["macd"])],
            ["+DI/-DI (info only)", f"{info['pdi']:.0f} / {info['mdi']:.0f}  " +
             ("Buyers strong" if info["dmi"] > 0 else "Sellers strong" if info["dmi"] < 0 else
              "Equal" if a["adx"] >= CFG["ADX_MIN"] else f"No trend (ADX below {CFG['ADX_MIN']})"), col(info["dmi"])],
            ["ADX / losses today", f"{a['adx']:.0f} {'trending' if a['adx_ok'] else 'choppy'}  |  {self.losses} / {CFG['MAX_LOSSES_DAY']}",
             "up" if a["adx_ok"] and day_ok else "or"],
            ["All symbols today", f"{all_n} / {CFG['MAX_LOSSES_ALL'] or '-'} losses  |  ₹{all_rs:+,.0f}"
             + ("  DAILY STOP" if stop_now else ""), "dn" if stop_now else "w"],
            ["Trendlines", tl_txt, col(a["s_tl"])],
        ]
        right = [
            ["Status", f"Before {self.sess['entry_from']:%H:%M} - NO ENTRY" if early and not tr else self.status, "up" if tr and tr["side"] == "CE" else "dn" if tr else "w"],
            ["Entry (spot)", fmt(tr["entry"]) if tr else "-", "w"],
            ["Stoploss (spot)", (fmt(tr["sl"]) + (f"  trailing, locks ₹{tr['lock']:,.0f}" if tr.get("lock") is not None else ""))
             if tr else f"{fmt(a['sl_pe'] if b == -1 else a['sl_ce'])} (if entered now)", "dn"],
            ["Target (spot)", (fmt(tr["tgt"]) + (f"  {tr['tgt_why']}" if tr.get("tgt_why") else "")) if tr else "-", "up"],
            [f"Est. delta risk ({self.inst['lots']} x {self.inst['lot']})", f"{rs_now:,.0f}  " + ("TOO HIGH - skip/reduce" if rs_now / self.inst["lots"] > CFG["MAX_RISK"] else "OK"),
             "dn" if rs_now / self.inst["lots"] > CFG["MAX_RISK"] else "up"],
            ["Est. delta reward Rs", f"{rw:,.0f}   R:R 1:{CFG['RR']:g}", "up"],
            ["Spot SL points", f"{fmt(abs(tr['entry'] - tr['sl']) if tr else cur_risk)}  (ATR {fmt(a['atr'])})", "w"],
            ["Resistance", fmt(a["res"]), "dn"],
            *([["S1 targets above", self.res_text(a["price"], self.cs[-1]["t"] if self.cs else now_ist(), a["atr"] or 1), "dn"]]
              if self.res_mode() else []),
            ["Support", fmt(a["sup"]), "up"],
            ["Psychology", f"{a['psy_below']:,.0f} / {a['psy_above']:,.0f}", "nt"],
            *([["Price source", self.src, "up" if self.mcx_ratio and self.src.startswith("MCX") else "or"]] if self.src else []),
            ["Entry rule", f"DON'T ENTER BEFORE {self.sess['entry_from']:%H:%M} - wait" if early
             else f"After {self.sess['entry_from']:%H:%M} - entries allowed", "or" if early else "up"],
            *([["S1 day-high rule", self.dh_text(), "or" if self.booked else "w"]] if CFG["DH_RULE"] else []),
            ["S1 box", self.box_text(), "or" if self.box else "w"],
            *([["S3 MCX range", self.s3.text(), "or" if self.s3.rng and not self.s3.rng["used"] else "w"]] if self.s3 else []),
            *[[x.strat_name, x.text(), "w"] for x in self.extra],
            ["Expiry", self.expiry_text(), "or" if self.is_expiry(now_ist().date()) else "w"],
            ["5-min candle", a["pattern"], "w"],
            ["Updated", now_ist().strftime("%H:%M:%S") + " IST", "mu"],
        ]
        return {"left": left, "right": right}

    def scanner_table(self, a=None):
        t = now_ist().time()
        rows = []
        for name, bot in BOTS.items():
            if bot is self:
                continue                      # shown in the banner + table already
            ba = bot.a
            if not ba:
                rows.append([name, "-", None, "-", 0, "Loading…"])
                continue
            last = next((tr for tr in reversed(bot.trades)), None)
            ago = bot.bars_since(last["t"]) if last else None
            sig = ("CE candidate" if last["side"] == "CE" else "PE candidate") if last else "-"
            early = t < bot.sess["entry_from"] and t >= bot.sess["open"] and not self.demo
            rows.append([name, fmt(bot.spot or ba["price"]), ba["chg"],
                         f"{ba['score']:+d}/{CFG['BIAS_MAX']}", ba["bias"],
                         "Before entry time - no entry" if early else sig + (f"  ({ago} bars ago)" if last else "")])
        for name, r in SCAN_ROWS:
            if r is None:
                rows.append([name, "-", None, "-", 0, "No data - check symbol"])
                continue
            sg = ("CE candidate" if r["last"] == 1 else "PE candidate" if r["last"] == -1 else "-")
            early = SESS_EQ["open"] <= t < SESS_EQ["entry_from"] and not self.demo
            rows.append([name, fmt(r["price"]), r["chg"], f"{r['score']:+d}/{CFG['BIAS_MAX']}", r["bias"],
                         "Before 10 AM - no entry" if early else sg + (f"  ({r['ago']} bars ago)" if r["ago"] is not None else "")])
        return rows

    # ---- expiry day
    def expiry_date(self):
        if self.expiry:
            try:
                return dt.datetime.strptime(self.expiry, "%d-%b-%Y").date()
            except ValueError:
                pass
        wd = self.inst.get("expiry_weekday")
        if wd is not None:
            d = now_ist().date()
            return d + dt.timedelta(days=(wd - d.weekday()) % 7)
        return None

    def is_expiry(self, d):
        return self.demo or (self.expiry_date() == d)

    def expiry_text(self):
        e = self.expiry_date()
        if not e:
            return "-"
        days = (e - now_ist().date()).days
        return f"{e:%d-%b}  " + ("TODAY - expiry day!" if days == 0 else f"in {days} day(s)")

    def expiry_check(self, a, w):
        """Expiry-day momentum alert: break of the day's high/low with trend + cheap OTM strike."""
        if not CFG["EXPIRY_ALERTS"] or paused(self.name):
            return None
        c, p = w[-1], w[-2]
        d, t = c["t"].date(), c["t"].time()
        if self.sess["exp_from"] is None:
            return None
        if not self.is_expiry(d) or not (self.demo or self.sess["exp_from"] <= t < self.sess["exp_to"]):
            return None
        today = [x for x in w[:-1] if x["t"].date() == d]
        if len(today) < 6:
            return None
        day_hi, day_lo = max(x["h"] for x in today), min(x["l"] for x in today)
        s = a["s"]
        ce = (c["c"] > day_hi and c["c"] > c["o"] and c["c"] > p["h"] and s["ema"] > 0 and s["vwap"] > 0
              and a["adx"] >= CFG["EXPIRY_ADX"])
        pe = (c["c"] < day_lo and c["c"] < c["o"] and c["c"] < p["l"] and s["ema"] < 0 and s["vwap"] < 0
              and a["adx"] >= CFG["EXPIRY_ADX"])
        if not (ce or pe):
            return None
        side = "CE" if ce else "PE"
        sent = self.exp_alerts.setdefault(d, {"CE": [], "PE": []})[side]
        if len(sent) >= CFG["EXPIRY_MAX_ALERTS"] or (sent and self.bars_since(sent[-1]) < 6):
            return None
        sent.append(c["t"])
        step, price = self.inst["step"], c["c"]
        strike = (math.floor(price / step) + 1) * step if side == "CE" else (math.ceil(price / step) - 1) * step
        row = self.chain.get(float(strike)) or {}
        prem = row.get("ce_ltp" if side == "CE" else "pe_ltp")
        cheap = prem is not None and 0 < prem <= self.inst["cheap"]
        walls = ""
        if self.chain:
            near = {k: v for k, v in self.chain.items() if abs(k - price) <= 10 * step}
            if near:
                cw = max(near, key=lambda k: near[k]["ce_oi"])
                pw = max(near, key=lambda k: near[k]["pe_oi"])
                walls = f"\nCall wall (most call sellers) {cw:,.0f} | Put wall (most put sellers) {pw:,.0f}"
                if side == "CE" and price > cw:
                    walls += "\n🔥 Price above the CALL WALL - call writers trapped (short covering)"
                if side == "PE" and price < pw:
                    walls += "\n🔥 Price below the PUT WALL - put writers trapped"
        return "\n".join([
            f"💥 <b>EXPIRY MOVE - {self.name} {side}</b>  ({'breaks day HIGH' if ce else 'breaks day LOW'} {day_hi if ce else day_lo:,.2f})",
            f"Spot {price:,.2f}   ADX (trend strength) {a['adx']:.0f}   VWAP {'above' if ce else 'below'}   EMA 9/21 {'up' if ce else 'down'}",
            f"Strike to watch: <b>{strike:,.0f} {side}</b>" + (f" @ ₹{prem:.2f}" + (" (cheap)" if cheap else " (not cheap)") if prem else ""),
            f"Expiry: {self.expiry_text()}" + walls,
            "⚠️ <i>Expiry options can multiply fast but very often go to ZERO. Use only money you can lose, "
            "small size, strict SL. Not advice.</i>"])



# ============================================================ Strategy 2 (paper only)
def ema_line(v, n):
    out, e, k = [], None, 2 / (n + 1)
    for x in v:
        e = x if e is None else x * k + e * (1 - k)
        out.append(e)
    return out


class Strategy2(Bot):
    """15-minute chart, paper only, two triggers (both 1:2 target + the trailing stop):
    PULLBACK: price above a rising 20 EMA and session VWAP; a red pullback candle that holds above VWAP;
              entry on a break of its high; stop = its low.
    MACD:     MACD crosses above its signal; the next candle holds the cross; entry in the candle after that
              on a break of the holding candle's high; stop = low of the two candles.
    PE is the mirror. Skipped when the stop is under S2_MIN_RISK_ATR x ATR, the target over S2_MAX_TGT_ATR x ATR,
    or (where NSE gives them) the ATM option's IV / bid-ask spread is too high."""
    strat, tag = 2, TAG(2)

    def __init__(self, base):
        super().__init__(base.name, demo=base.demo)
        self.base, self.pkey = base, base.name + "-S2"
        self.armed = []                                # setups waiting for their trigger
        self.done15 = None                             # last 15-minute candle already looked at

    @property
    def cs(self):
        return self.base.cs

    @cs.setter
    def cs(self, v):
        pass                                           # candles belong to the base bot

    @property
    def a(self):
        return self.base.a

    @a.setter
    def a(self, v):
        pass

    def bars15(self):
        """Finished 15-minute candles of the last ~10 days."""
        cs = self.cs[-900:]
        bars = agg(cs, 15, self.sess["open"])
        if bars and cs and cs[-1]["t"] + dt.timedelta(minutes=5) < bars[-1]["t"] + dt.timedelta(minutes=15):
            bars = bars[:-1]                           # still forming
        return bars

    def step(self, notify=True, enter=True):
        """After each 5-minute close: when a 15-minute candle has finished, look for new setups."""
        if not CFG["STRATEGY2"] or not self.cs:
            return
        c = self.cs[-1]
        if self.day != c["t"].date():
            if self.trade and self.day is not None:
                self.out(self.close_trade(self.cs[-2]["c"] if len(self.cs) > 1 else c["c"], "Square-off time", self.cs[-2]["t"]), notify)
            self.day, self.losses = c["t"].date(), 0
        if self.trade and not self.demo and c["t"].time() >= self.sess["sqoff"]:
            self.out(self.close_trade(c["c"], "Square-off time", c["t"]), notify)
        if self.trade:
            self.out(self.candle_trail(c, self.a), notify and not CFG["TG_QUIET"])
        bars = self.bars15()
        if len(bars) < 40 or (self.done15 and bars[-1]["t"] <= self.done15):
            return
        self.done15 = bars[-1]["t"]
        self.armed = [x for x in self.armed if x["until"] > c["t"]]
        if not enter:
            return
        cl = [x["c"] for x in bars]
        ema = ema_line(cl, 20)
        vw = vwap_s(bars)
        m = [p - q for p, q in zip(ema_line(cl, 12), ema_line(cl, 26))]
        sig = ema_line(m, 9)
        atr = atr_adx_s(bars, 14)[0][-1] or (bars[-1]["h"] - bars[-1]["l"]) or 1
        k, P = len(bars) - 1, bars[-1]
        until = P["t"] + dt.timedelta(minutes=30)      # only during the next 15-minute candle
        for d, side in ((1, "CE"), (-1, "PE")):
            # pullback that holds above (below) VWAP in a rising (falling) 20 EMA
            trend = (ema[k] - ema[k - 1]) * d > 0 and (P["c"] - ema[k]) * d > 0 and (P["c"] - vw[k]) * d > 0
            pull = (P["o"] - P["c"]) * d > 0 and ((P["l"] - vw[k]) if d == 1 else (vw[k] - P["h"])) >= -0.1 * atr
            if trend and pull and (cl[k - 1] - vw[k - 1]) * d > 0:
                self.arm(side, P["h"] if d == 1 else P["l"], (P["l"] - 0.1 * atr) if d == 1 else (P["h"] + 0.1 * atr),
                         "S2 Pullback above VWAP" if d == 1 else "S2 Pullback below VWAP", until, atr)
            # MACD cross on the candle before, held on this one
            cross = (m[k - 2] - sig[k - 2]) * d <= 0 < (m[k - 1] - sig[k - 1]) * d
            if cross and (m[k] - sig[k]) * d > 0:
                lo, hi = min(P["l"], bars[k - 1]["l"]), max(P["h"], bars[k - 1]["h"])
                self.arm(side, P["h"] if d == 1 else P["l"], (lo - 0.1 * atr) if d == 1 else (hi + 0.1 * atr),
                         "S2 MACD cross up" if d == 1 else "S2 MACD cross down", until, atr)

    def arm(self, side, trigger, stop, why, until, atr):
        self.armed = [x for x in self.armed if not (x["side"] == side and x["why"] == why)]
        self.armed.append({"side": side, "trigger": trigger, "stop": stop, "why": why, "until": until, "atr": atr})

    def on_tick(self, lo, hi=None, t=None, op=None, live=True):
        self.tick_exits(lo, hi, t, op, live)
        if self.trade or not self.armed or not CFG["STRATEGY2"]:
            return
        hi_ = lo if hi is None else hi
        now = t or now_ist()
        for x in list(self.armed):
            d = 1 if x["side"] == "CE" else -1
            if now >= x["until"]:
                self.armed.remove(x)
                continue
            if ((hi_ if d == 1 else lo) - x["trigger"]) * d < 0:
                continue                               # not broken yet
            self.armed.remove(x)
            seen = (op if op is not None else lo) if hi is not None else lo
            px = x["trigger"] if (seen - x["trigger"]) * d <= 0 else seen
            if (px - x["trigger"]) * d > 0.5 * x["atr"]:
                continue                               # jumped too far past the trigger: don't chase
            self.enter(x, px, now)
            break

    def enter(self, x, px, t):
        side, d = x["side"], 1 if x["side"] == "CE" else -1
        risk = (px - x["stop"]) * d
        skip = None
        if self.trade or (not self.demo and not (self.sess["entry_from"] <= t.time() < self.sess["entry_to"])):
            skip = "outside entry hours"
        elif paused(self.name):
            skip = "calls paused"
        elif not strat_on(2, self.name):
            skip = "Strategy 2 switched off or blocked here"
        elif day_stop(t.date(), self):
            skip = "daily stop"
        elif CFG["MAX_LOSSES_DAY"] and self.losses >= CFG["MAX_LOSSES_DAY"]:
            skip = "2 losses today"
        elif risk < CFG["S2_MIN_RISK_ATR"] * x["atr"]:
            skip = "stop too close (ATR)"
        elif CFG["RR"] * risk > CFG["S2_MAX_TGT_ATR"] * x["atr"]:
            skip = "target not realistic (ATR)"
        elif risk * CFG["DELTA"] * self.inst["lot"] > CFG["MAX_RISK"]:
            skip = "risk above MAX_RISK"
        chk = self.chain_check(side, px)
        if not skip and chk.startswith("❌"):
            skip = chk[2:]
        if skip:
            if skip in ("daily stop", "2 losses today"):
                self.setup_alert(side, px, x["stop"], px + d * CFG["RR"] * risk, x["why"], t)
            log.info("%s S2 %s %s skipped: %s", self.name, side, x["why"], skip)
            return
        self.trade = {"side": side, "t": t, "entry": px, "open": True, "sl": x["stop"], "tgt": px + d * CFG["RR"] * risk,
                      "why": x["why"], "rs": risk * CFG["DELTA"] * self.inst["lot"] * self.inst["lots"], "r0": risk}
        self.trades.append(self.trade)
        self.signal_now = side
        self.live_signal()
        note = self.paper.open(self, self.trade) if self.paper and paper_auto() else ""
        step, tr = self.inst["step"], self.trade
        atm = round(px / step) * step
        msg = "\n".join([
            self.tag,
            f"{'🟢 <b>BUY CE (Call)</b>' if side == 'CE' else '🔴 <b>BUY PE (Put)</b>'} — {self.name} {px:,.2f}",
            f"Option: {opt_label(px, step, side)}" + (f"  exp {self.base.expiry}" if self.base.expiry else ""),
            f"Setup: {x['why']} (15-min chart)",
            f"SL (spot): <b>{tr['sl']:,.2f}</b>   " + tgt_text(tr),
            f"Approx. loss if SL hits ({self.inst['lots']} lot x {self.inst['lot']}): ₹{tr['rs']:,.0f}   ATR(15m) {x['atr']:.1f}",
            chk, "<i>Paper test strategy. Not advice.</i>"] + ([note] if note else []))
        self.out(msg, True)

    def live_signal(self):
        """Offer a fresh trade to live trading (it takes only the strategies switched on for real money)."""
        tr = self.trade
        if LIVE and not self.demo and not tr.get("short") and abs(now_ist() - tr["t"]) < dt.timedelta(minutes=7):
            LIVE.on_signal(self, tr)

    def chain_check(self, side, px):
        """ATM option IV and bid-ask spread from NSE's option chain, when there's a fresh one."""
        b = self.base
        if not b.chain or time.time() - b.chain_t > CFG["PAPER_LTP_SECONDS"]:
            return "IV / spread: not checked (no fresh option chain)"
        atm = float(round(px / self.inst["step"]) * self.inst["step"])
        row, p = b.chain.get(atm) or {}, side.lower()
        iv, bid, ask = row.get(p + "_iv"), row.get(p + "_bid"), row.get(p + "_ask")
        if not (bid and ask and ask >= bid):
            return "IV / spread: not checked (no quote)"
        spread = (ask - bid) / ((ask + bid) / 2) * 100
        if spread > CFG["S2_MAX_SPREAD_PCT"]:
            return f"❌ spread {spread:.1f}% too wide"
        if iv and iv > CFG["S2_MAX_IV"]:
            return f"❌ IV {iv:.0f}% too high"
        return f"IV {iv or 0:.0f}% · spread {spread:.1f}% · bid {bid:.2f} / ask {ask:.2f}"

    def out(self, msg, notify):
        if msg and notify:                              # same rule as Strategy 1's messages
            tg_photo(self.base.png, msg)


class Strategy3(Strategy2):
    """MCX (crude, gold), paper only: the 16:00-18:30 range (before the US session) is marked; the first time price
    crosses it between 18:30 and 22:00 -> BUY CE above the range high (PE below the low), at that price, inside the
    candle. SL = other side of the range, target S3_RR (1.5) x risk, one trade a day. The Rs steps trail too.
    S3_CONFIRM=1 (default): a finished 15-min candle must close past the range, green for CE / red for PE, with RSI past
    50, MACD above (below) its signal line and the close above (below) VWAP. Buy when price goes past that candle's high
    (low); stop = its low (high). Up to S3_MAX_DAY (2) a day; a re-entry needs a new signal candle after the exit."""
    strat, tag, strat_name = 3, TAG(3), "Strategy 3 (MCX)"

    def __init__(self, base):
        super().__init__(base)
        self.pkey = base.name + "-S3"
        self.rng = None                                # today's range: {"day", "hi", "lo", "used"}
        self.arm3 = None                               # confirmed 15-min signal candle waiting for its break
        self.sig3 = None                               # time of the last 15-min candle checked

    def day_state(self, rows):
        if rows and self.rng:
            self.rng["used"] = True

    def step(self, notify=True, enter=True):
        if not self.cs:
            return
        c = self.cs[-1]
        if self.day != c["t"].date():
            if self.trade and self.day is not None:
                self.out(self.close_trade(self.cs[-2]["c"] if len(self.cs) > 1 else c["c"], "Square-off time", self.cs[-2]["t"]), notify)
            self.day, self.losses = c["t"].date(), 0
        if self.trade and not self.demo and c["t"].time() >= self.sess["sqoff"]:
            self.out(self.close_trade(c["c"], "Square-off time", c["t"]), notify)
        day = c["t"].date()
        if (self.rng is None or self.rng["day"] != day) and \
                (c["t"] + dt.timedelta(minutes=CFG["TF_MIN"])).time() >= CFG["S3_TO"] and c["t"].time() < CFG["S3_LAST"]:
            rg = [x for x in self.cs[-200:] if x["t"].date() == day and CFG["S3_FROM"] <= x["t"].time() < CFG["S3_TO"]]
            if len(rg) >= 6:
                self.rng = {"day": day, "hi": max(x["h"] for x in rg), "lo": min(x["l"] for x in rg), "used": False}
                if notify and enter and not self.demo and strat_on(3, self.name) and not paused(self.name):
                    self.out(f"{self.tag}\n📐 <b>{self.name}: today's range {self.rng['lo']:,.0f} - {self.rng['hi']:,.0f}</b> "
                             f"({CFG['S3_FROM']:%H:%M}-{CFG['S3_TO']:%H:%M})\nBUY CE if price goes above {self.rng['hi']:,.0f}, "
                             f"BUY PE if it goes below {self.rng['lo']:,.0f} (until {CFG['S3_LAST']:%H:%M}). Paper.", notify)
        if CFG["S3_CONFIRM"]:
            self.signal3(c)

    def signal3(self, c):
        """At each finished 15-min candle in the window: a green candle (PE: red) closing past the range with RSI(14) past 50, the MACD above
        its signal line and the close past VWAP arms an entry above the candle's high (PE: below its low)."""
        x = self.rng
        if not x or x["day"] != c["t"].date() or self.trade or not (CFG["S3_TO"] <= c["t"].time() < CFG["S3_LAST"]):
            return
        bars = agg(self.cs[-900:], 15, self.sess["open"])
        if not bars or c["t"] + dt.timedelta(minutes=CFG["TF_MIN"]) < bars[-1]["t"] + dt.timedelta(minutes=15):
            return                                     # the 15-min candle is not finished yet
        b = bars[-1]
        if b["t"] == self.sig3 or b["t"].time() < CFG["S3_TO"]:
            return
        self.sig3 = b["t"]
        today = [t for t in self.trades if t["t"].date() == c["t"].date()]
        last_out = max((t.get("exit_t") or t["t"] for t in today), default=None)
        if len(today) >= CFG["S3_MAX_DAY"] or (last_out and b["t"] < last_out):
            return
        cl = [y["c"] for y in bars]
        rsi, h = rsi_s(cl)[-1], macd_hist_s(cl)[-1]
        vw = vwap_s([y for y in self.cs if y["t"].date() == c["t"].date()])[-1]
        if rsi is None or h is None:
            return
        for d, lvl in ((1, x["hi"]), (-1, x["lo"])):
            if (b["c"] - lvl) * d > 0 and (b["c"] - b["o"]) * d > 0 and (rsi - 50) * d > 0 and h * d > 0 and (b["c"] - vw) * d > 0:
                self.arm3 = {"d": d, "trig": b["h"] if d == 1 else b["l"], "t": b["t"], "day": b["t"].date(),
                             "sl": (b["l"] - CFG["S3_SL_PTS"]) if d == 1 else (b["h"] + CFG["S3_SL_PTS"]),
                             "until": b["t"] + dt.timedelta(minutes=45), "rsi": rsi, "vw": vw}
                return

    def on_tick(self, lo, hi=None, t=None, op=None, live=True):
        had = self.trade
        self.tick_exits(lo, hi, t, op, live)
        x, now = self.rng, t or now_ist()
        if CFG["S3_CONFIRM"]:
            a = self.arm3
            if (had and not self.trade) or self.trade or not a or a["day"] != now.date():
                return
            if now >= a["until"] or (not self.demo and now.time() >= CFG["S3_LAST"]):
                self.arm3 = None
                return
            hi_ = lo if hi is None else hi
            if now >= a["t"] + dt.timedelta(minutes=15) and ((hi_ if a["d"] == 1 else lo) - a["trig"]) * a["d"] > 0:
                seen = (op if op is not None else lo) if hi is not None else lo
                self.arm3 = None
                self.enter3(a["d"], a["trig"] if (seen - a["trig"]) * a["d"] <= 0 else seen, a["sl"], now, a)
            return
        if (had and not self.trade) or self.trade or not x or x["used"] or x["day"] != now.date():
            return
        if not self.demo and not (CFG["S3_TO"] <= now.time() < CFG["S3_LAST"]):
            return
        hi_ = lo if hi is None else hi
        seen = (op if op is not None else lo) if hi is not None else lo
        for d, lvl, sl in ((1, x["hi"], x["lo"]), (-1, x["lo"], x["hi"])):
            if ((hi_ if d == 1 else lo) - lvl) * d > 0:
                x["used"] = True                       # one try a day
                self.enter3(d, lvl if (seen - lvl) * d <= 0 else seen, sl, now)
                return

    def enter3(self, d, px, sl, t, sig=None):
        side, risk = ("CE" if d == 1 else "PE"), (px - sl) * d
        per_pt = CFG["DELTA"] * self.inst["lot"] * self.inst["lots"]
        skip = None
        if paused(self.name) or not strat_on(3, self.name):
            skip = "calls paused / Strategy 3 off"
        elif day_stop(t.date(), self):
            skip = "daily stop"
        elif risk <= 0:
            skip = "no room"
        elif CFG["S3_MAX_RISK"] and risk * CFG["DELTA"] * self.inst["lot"] > CFG["S3_MAX_RISK"]:
            skip = f"risk ₹{risk * per_pt:,.0f} above S3_MAX_RISK"
        if skip:
            if skip in ("daily stop", "2 losses today"):
                self.setup_alert(side, px, sl, px + d * CFG["S3_RR"] * risk, "MCX range break", t)
            log.info("%s S3 %s skipped: %s", self.name, side, skip)
            return
        self.trade = {"side": side, "t": t, "entry": px, "open": True, "sl": sl, "tgt": px + d * CFG["S3_RR"] * risk,
                      "why": f"MCX range break: {'above' if d == 1 else 'below'} the {CFG['S3_FROM']:%H:%M}-{CFG['S3_TO']:%H:%M} "
                             f"range {self.rng['lo']:,.0f} - {self.rng['hi']:,.0f}" +
                             (f", 15-min {sig['t']:%H:%M} candle closed past it (RSI {sig['rsi']:.0f}, MACD "
                              f"{'above' if d == 1 else 'below'} signal, {'above' if d == 1 else 'below'} VWAP "
                              f"{sig['vw']:,.0f}); price went past its {'high' if d == 1 else 'low'}" if sig else ""),
                      "rs": risk * per_pt, "r0": risk, "fixed": True}
        self.trades.append(self.trade)
        note = self.paper.open(self, self.trade) if self.paper and paper_auto() else ""
        tr = self.trade
        msg = "\n".join([
            self.tag,
            f"{'🟢 <b>BUY CE (Call)</b>' if side == 'CE' else '🔴 <b>BUY PE (Put)</b>'} — {self.name} {px:,.2f} (paper)",
            f"Option: {opt_label(px, self.inst['step'], side)}",
            f"Setup: {tr['why']}",
            f"SL (spot): <b>{tr['sl']:,.2f}</b> ({'15-min signal candle ' + ('low' if d == 1 else 'high') if sig else 'other side of the range'})   Target (spot): <b>{tr['tgt']:,.2f}</b>   "
            f"R:R 1:{CFG['S3_RR']:g}",
            f"Approx. loss if SL hits ({self.inst['lots']} lot x {self.inst['lot']}): ₹{tr['rs']:,.0f}",
            "<i>Not advice. Respect your stoploss.</i>"] + ([note] if note else []))
        if not self.demo:
            self.out(msg, True)

    def text(self):
        x = self.rng
        if not CFG["STRATEGY3"]:
            return "Off"
        if not x or x["day"] != (self.cs[-1]["t"].date() if self.cs else None):
            return f"Range forms {CFG['S3_FROM']:%H:%M}-{CFG['S3_TO']:%H:%M}"
        return (f"Range {x['lo']:,.0f} - {x['hi']:,.0f}: " +
                ("used today" if x["used"] else f"CE above {x['hi']:,.0f}, PE below {x['lo']:,.0f} (till {CFG['S3_LAST']:%H:%M})"))


class Manual(Strategy2):
    """Option bought by hand from the chart (paper only): same stop and trailing as the strategies."""
    strat, tag, strat_name = 4, TAG(4), "Manual (chart)"

    def __init__(self, base):
        super().__init__(base)
        self.pkey = base.name + "-M"

    def step(self, notify=True, enter=True):
        if not self.cs:
            return
        c = self.cs[-1]
        if self.day != c["t"].date():
            if self.trade and self.day is not None:
                self.out(self.close_trade(self.cs[-2]["c"] if len(self.cs) > 1 else c["c"], "Square-off time", self.cs[-2]["t"]), notify)
            self.day, self.losses = c["t"].date(), 0
        if self.trade and not self.demo and c["t"].time() >= self.sess["sqoff"]:
            self.out(self.close_trade(c["c"], "Square-off time", c["t"]), notify)
        if self.trade:
            self.out(self.candle_trail(c, self.a), notify and not CFG["TG_QUIET"])

    def on_tick(self, lo, hi=None, t=None, op=None, live=True):
        self.tick_exits(lo, hi, t, op, live)

    def buy(self, side):
        """Open a paper option at the latest price. Returns (message, error)."""
        b = self.base
        if self.trade:
            return None, f"{self.name}: a manual {self.trade['side']} is already open. Sell it first (Paper panel)."
        if not self.paper:
            return None, "Paper trading is off (PAPER=0)."
        if not b.cs or not b.a:
            return None, "No prices yet."
        now = now_ist()
        if not self.demo and (now.weekday() >= 5 or not (self.sess["open"] <= now.time() < self.sess["sqoff"])):
            return None, f"{self.name}: market closed."
        px = b.cur["c"] if b.cur else b.cs[-1]["c"]
        d, atr = (1 if side == "CE" else -1), b.a["atr"] or 1
        risk = 1.5 * atr
        per_pt = CFG["DELTA"] * self.inst["lot"] * self.inst["lots"]
        t = now if not self.demo else b.cs[-1]["t"]
        self.trade = {"side": side, "t": t, "entry": px, "open": True, "sl": px - d * risk, "tgt": px + d * CFG["RR"] * risk,
                      "why": "Bought by hand from the chart", "rs": risk * per_pt, "r0": risk}
        self.trades.append(self.trade)
        note = self.paper.open(self, self.trade)
        if "SKIPPED" in (note or ""):
            self.trades.pop()
            self.trade = None
            return None, note.replace("📝 Paper: ", "")
        tr, step = self.trade, self.inst["step"]
        msg = "\n".join([
            self.tag,
            f"{'🟢 <b>BUY CE (Call)</b>' if side == 'CE' else '🔴 <b>BUY PE (Put)</b>'} — {self.name} {px:,.2f} (paper, from the dashboard)",
            f"Option: {opt_label(px, step, side)}" + (f"  exp {b.expiry}" if b.expiry else ""),
            f"SL (spot): <b>{tr['sl']:,.2f}</b> (1.5 ATR)   " + tgt_text(tr),
            f"Approx. loss if SL hits: ₹{tr['rs']:,.0f}", note])
        if not self.demo:
            tg_text(msg)
        return msg, None


class PaperStrat(Strategy2):
    """Base for paper-only strategies: square-off, trailing, one trade at a time, entry hours, Telegram message.
    A subclass gives signal() -> (direction, stop, why, price, time, target R) or None."""
    strat, tag, strat_name, short, rr_key = 0, "", "", "", "RR"

    def __init__(self, base):
        super().__init__(base)
        self.pkey = base.name + "-" + self.short
        self.last = None                               # last trade text for the dashboard

    def step(self, notify=True, enter=True):
        if not self.cs:
            return
        c = self.cs[-1]
        if self.day != c["t"].date():
            if self.trade and self.day is not None:
                self.out(self.close_trade(self.cs[-2]["c"] if len(self.cs) > 1 else c["c"], "Square-off time", self.cs[-2]["t"]), notify)
            self.day, self.losses = c["t"].date(), 0
            self.new_day()
        if self.trade and not self.demo and c["t"].time() >= self.sess["sqoff"]:
            self.out(self.close_trade(c["c"], "Square-off time", c["t"]), notify)
        if self.trade and self.strat not in (8, 9) and not self.trade.get("sl_only"):
            self.out(self.candle_trail(c, self.a), notify and not CFG["TG_QUIET"])
        self.try_enter(self.signal(), notify, enter)

    def try_enter(self, sig, notify=True, enter=True):
        if not sig or self.trade or not enter:
            return
        d, sl, why, px, t = sig
        if not self.demo and not (self.entry_from() <= t.time() < self.sess["late"]):
            return
        if paused(self.name) or not strat_on(self.strat, self.name) or day_stop(t.date(), self):
            return
        risk = (px - sl) * d
        if risk <= px * getattr(self, "min_risk", 0.0005):   # too tight to survive normal wiggle
            return
        side = "CE" if d == 1 else "PE"
        self.trade = {"side": side, "t": t, "entry": px, "open": True, "sl": sl, "tgt": px + d * CFG[self.rr_key] * risk,
                      "why": why, "rs": risk * CFG["DELTA"] * self.inst["lot"] * self.inst["lots"], "r0": risk, "fixed": True}
        if self.strat == 8:
            self.trade.update(short=True, tgt=self.base.trade["tgt"])
            side = "SELL " + ("PE" if d == 1 else "CE")
        self.trades.append(self.trade)
        self.last = f"{side} at {px:,.0f} ({t:%d %b %H:%M})"
        if notify or self.strat == 9:                      # S9_ALERTS=0 hides its messages, not its trades
            self.live_signal()
        note = self.paper.open(self, self.trade) if self.paper and paper_auto() else ""
        tr = self.trade
        msg = "\n".join([
            self.tag,
            {"CE": "🟢 <b>BUY CE (Call)</b>", "PE": "🔴 <b>BUY PE (Put)</b>", "SELL PE": "🟢 <b>SELL PE (Put)</b>",
             "SELL CE": "🔴 <b>SELL CE (Call)</b>"}[side] + f" — {self.name} {px:,.2f} (paper)",
            f"Option: {opt_label(px, self.inst['step'], side)}",
            f"Setup: {why}",
            f"SL (spot): <b>{tr['sl']:,.2f}</b>   " + (getattr(self, "EXIT_NOTE", "") or tgt_text(tr)),
            f"Approx. loss if SL hits ({self.inst['lots']} lot x {self.inst['lot']}): ₹{tr['rs']:,.0f}",
            "<i>Paper test strategy. Not advice.</i>"] + ([note] if note else []))
        if not self.demo:
            self.out(msg, notify)

    def new_day(self):
        pass

    def entry_from(self):
        return self.sess["entry_from"]

    def signal(self):
        return None

    def on_tick(self, lo, hi=None, t=None, op=None, live=True):
        self.tick_exits(lo, hi, t, op, live)

    def text(self):
        return ("Off" if not CFG[self.cfg_key] else self.rule_text() + " (paper)") + (f" · last {self.last}" if self.last else "")


class Strategy5(PaperStrat):
    """RSI support pullback (paper only), the trader's own GOLDM method. 15-minute candles:
    CE: RSI(14) was at or below S5_RSI_LO in the last 4 candles, the low of those candles touched support (lowest low of
        the ~10 hours before them, from 0.6 ATR under it to S5_NEAR ATR above), and this candle is green and closes above
        support and above the previous candle's high. Stop = the 4-candle low - 0.1 ATR. Target S5_RR x risk.
    PE: the mirror at resistance with RSI at or above S5_RSI_HI.
    Backtest (Dec 2026, estimates): it lost on gold and on NIFTY / BANKNIFTY / SENSEX. Here to collect real paper results."""
    strat, tag, strat_name, short, rr_key, cfg_key = 5, TAG(5), "Strategy 5 (RSI support)", "S5", "S5_RR", "STRATEGY5"

    @staticmethod
    def enabled(name):
        return CFG["STRATEGY5"] and name in CFG["S5_SYMBOLS"]

    def signal(self):
        bars = self.bars15()
        if len(bars) < 60 or bars[-1]["t"] == self.done15:
            return None
        self.done15 = bars[-1]["t"]
        sig = s5_signal(bars)
        return sig and (*sig, bars[-1]["c"], bars[-1]["t"] + dt.timedelta(minutes=15))

    def rule_text(self):
        return f"RSI {CFG['S5_RSI_LO']:g}/{CFG['S5_RSI_HI']:g} at support / resistance"


class Strategy6(PaperStrat):
    """Opening-range breakout (paper only), from the day-trader-skill repo (trader-entry + trader-exit).
    Range = the first ORB_MIN minutes. CE on the first 5-min candle that CLOSES above the range high (a wick is not
    enough); PE on the first close below the range low (the repo trades longs only; PE is the mirror for options).
    Stop = range midpoint, but at most S6_SL_PCT % from the entry (not in the repo). Target S6_RR (2) x risk. Out by square-off. One trade a day."""
    strat, tag, strat_name, short, rr_key, cfg_key = 6, TAG(6), "Strategy 6 (opening range)", "S6", "S6_RR", "STRATEGY6"

    @staticmethod
    def enabled(name):
        return CFG["STRATEGY6"] and name in CFG["S6_SYMBOLS"]

    def new_day(self):
        self.orr, self.used = None, False

    def day_state(self, rows):
        if rows:
            self.used = True                           # one trade a day, also after a restart

    def entry_from(self):                              # the repo enters right after the range, not at 10:00
        return (dt.datetime.combine(dt.date.today(), self.sess["open"]) + dt.timedelta(minutes=CFG["ORB_MIN"])).time()

    def signal(self):
        c = self.cs[-1]
        if getattr(self, "used", False):
            return None
        day, op = c["t"].date(), self.sess["open"]
        end = (dt.datetime.combine(day, op) + dt.timedelta(minutes=CFG["ORB_MIN"])).time()
        if c["t"].time() < end:
            return None
        if getattr(self, "orr", None) is None:
            rg = [x for x in self.cs[-120:] if x["t"].date() == day and op <= x["t"].time() < end]
            if len(rg) < max(1, CFG["ORB_MIN"] // 5):
                self.used = True                       # missed the open: no range today
                return None
            self.orr = (max(x["h"] for x in rg), min(x["l"] for x in rg))
        hi, lo = self.orr
        mid = (hi + lo) / 2
        t = c["t"] + dt.timedelta(minutes=5)
        for d, lvl in ((1, hi), (-1, lo)):
            if (c["c"] - lvl) * d > 0:
                self.used = True
                far = c["c"] * CFG["S6_SL_PCT"] / 100
                near = CFG["S6_SL_PCT"] > 0 and (c["c"] - mid) * d > far
                return d, c["c"] - d * far if near else mid, f"Opening-range breakout: 5-min close {'above' if d == 1 else 'below'} the first " \
                               f"{CFG['ORB_MIN']} min {'high' if d == 1 else 'low'} {lvl:,.2f} (range {lo:,.2f} - {hi:,.2f}, stop " + \
                               (f"{CFG['S6_SL_PCT']:g} % from the entry)" if near else "at its middle)"), c["c"], t
        return None

    def rule_text(self):
        o = getattr(self, "orr", None)
        return (f"Range {o[1]:,.0f} - {o[0]:,.0f}: CE on a close above, PE below" if o else
                f"Range = first {CFG['ORB_MIN']} min; CE on a close above it, PE below")


class Strategy7(PaperStrat):
    """20-day level breakout (paper only), from the day-trader-skill repo ("level" setup, scanner's breakout_20d).
    CE on the first 5-min candle that CLOSES above the highest daily close of the last 20 days; PE on a close below the
    lowest. Stop = S7_ATR x the 14-candle ATR. Target S7_RR (2) x risk. One trade a day per side."""
    strat, tag, strat_name, short, rr_key, cfg_key = 7, TAG(7), "Strategy 7 (20-day level)", "S7", "S7_RR", "STRATEGY7"

    @staticmethod
    def enabled(name):
        return CFG["STRATEGY7"] and name in CFG["S7_SYMBOLS"]

    def new_day(self):
        self.lv, self.done = None, set()
        closes = {}
        for x in self.cs[:-1]:
            if x["t"].date() < self.cs[-1]["t"].date():
                closes[x["t"].date()] = x["c"]
        days = sorted(closes)[-20:]
        if len(days) >= 20:
            self.lv = (max(closes[d] for d in days), min(closes[d] for d in days))

    def day_state(self, rows):
        self.done |= {1 if y["side"] == "CE" else -1 for y in rows}

    def signal(self):
        c = self.cs[-1]
        lv = getattr(self, "lv", None)
        if not lv:
            return None
        A = (self.a or {}).get("atr") or 0
        if not A:
            return None
        t = c["t"] + dt.timedelta(minutes=5)
        for d, lvl in ((1, lv[0]), (-1, lv[1])):
            if d not in self.done and (c["c"] - lvl) * d > 0:
                self.done.add(d)
                return d, c["c"] - d * CFG["S7_ATR"] * A, \
                    f"20-day breakout: 5-min close {'above the 20-day closing high' if d == 1 else 'below the 20-day closing low'} " \
                    f"{lvl:,.2f} (stop {CFG['S7_ATR']:g} ATR)", c["c"], t
        return None

    def rule_text(self):
        lv = getattr(self, "lv", None)
        return f"CE above {lv[0]:,.0f}, PE below {lv[1]:,.0f} (20-day closes)" if lv else "needs 20 days of candles"


def s5_signal(bars):
    """(direction, stop, why) for Strategy 5 on finished 15-minute candles, or None."""
    i = len(bars) - 1
    look = CFG["S5_LOOK"]
    if i < look + 5:
        return None
    cl = [b["c"] for b in bars]
    r = rsi_s(cl)
    A = atr_adx_s(bars, 14)[0][i]
    if not A or r[i] is None or any(x is None for x in r[i - 3:i + 1]):
        return None
    c, p = bars[i], bars[i - 1]
    recent, past = bars[i - 3:i + 1], bars[i - look:i - 3]
    sup, res = min(x["l"] for x in past), max(x["h"] for x in past)
    lo4, hi4 = min(x["l"] for x in recent), max(x["h"] for x in recent)
    rmin, rmax = min(r[i - 3:i + 1]), max(r[i - 3:i + 1])
    near = CFG["S5_NEAR"]
    if rmin <= CFG["S5_RSI_LO"] and sup - 0.6 * A <= lo4 <= sup + near * A and c["c"] > c["o"] and c["c"] > sup and c["c"] > p["h"]:
        sl = lo4 - 0.1 * A
        if 0 < c["c"] - sl <= 3 * A:
            return 1, sl, f"RSI {rmin:.0f} at support {sup:,.0f}, green candle closed back above it"
    if rmax >= CFG["S5_RSI_HI"] and res - near * A <= hi4 <= res + 0.6 * A and c["c"] < c["o"] and c["c"] < res and c["c"] < p["l"]:
        sl = hi4 + 0.1 * A
        if 0 < sl - c["c"] <= 3 * A:
            return -1, sl, f"RSI {rmax:.0f} at resistance {res:,.0f}, red candle closed back below it"
    return None


class Strategy8(PaperStrat):
    """Option SELLING (paper only): every Strategy 1 trade is copied as a sale of the opposite ATM option
    (Strategy 1 BUY CE -> SELL PE, BUY PE -> SELL CE), with the same spot stop, target and exits, so the paper
    report shows buying vs selling on the same signals. A sale blocks margin (SELL_MARGIN_PCT of spot x quantity)."""
    strat, tag, strat_name, short, rr_key, cfg_key = 8, TAG(8), "Strategy 8 (selling S1)", "S8", "RR", "STRATEGY8"

    @staticmethod
    def enabled(name):
        return CFG["STRATEGY8"] and name in CFG["S8_SYMBOLS"]

    def new_day(self):
        self.copied = set()

    def day_state(self, rows):
        self.copied = {y["t"] for y in self.base.trades}     # never copy an old Strategy 1 entry after a restart

    def step(self, notify=True, enter=True):
        self.sync(notify)
        super().step(notify, enter)

    def on_tick(self, lo, hi=None, t=None, op=None, live=True):
        self.sync(True, live)                         # exits only when Strategy 1's trade exits (same exit, sold)

    def sync(self, notify, live=True):
        tr = self.trade
        if not tr:
            return
        src = next((x for x in reversed(self.base.trades) if x["t"] == tr["t"]), None)
        if src is None or not src["open"]:
            px = src["exit_px"] if src else (self.cs[-1]["c"] if self.cs else tr["entry"])
            why = src["exit_why"] if src else "Strategy 1 trade gone"
            msg = self.close_trade(px, why, src["exit_t"] if src else None, live=live)
            if not self.demo:
                self.out(msg, notify)

    def signal(self):
        src = self.base.trade
        if not src or src["t"] in getattr(self, "copied", set()):
            return None
        self.copied.add(src["t"])
        d = 1 if src["side"] == "CE" else -1
        return d, src["sl"], "SELL " + ("PE" if d == 1 else "CE") + " on Strategy 1's " + src["side"] + " signal: " + src["why"], \
            src["entry"], src["t"]

    def entry_from(self):
        return dt.time(0, 0)                          # Strategy 1 already checked its own hours

    def rule_text(self):
        return "copies Strategy 1 trades as option SALES (BUY CE -> SELL PE)"


def s9_signal(m1, bias):
    """Scalp on finished 1-minute candles. All four must agree:
    CROSSOVER: EMA 9 crossed above EMA 21 in the last 3 candles and is still above;
    MACD:      MACD (12, 26, 9) histogram above zero;
    RSI:       RSI 14 between S9_RSI_LO and S9_RSI_HI (momentum, not overbought);
    TRENDLINE: the line through the last 15 closes slopes up;
    and this candle is green and closes above the previous candle's high, with the 5-minute bias not bearish.
    Stop = this candle's low. PE is the mirror (RSI between 100 - HI and 100 - LO). Returns (direction, stop, why) or None."""
    if len(m1) < 40:
        return None
    c = [x["c"] for x in m1]
    e9, e21, e12, e26 = ema_s(c, 9), ema_s(c, 21), ema_s(c, 12), ema_s(c, 26)
    macd = [None if a is None or b is None else a - b for a, b in zip(e12, e26)]
    vals = [x for x in macd if x is not None]
    sig = ema_s(vals, 9)
    sig = [None] * (len(macd) - len(vals)) + sig
    k = len(m1) - 1
    if None in (e9[k], e21[k], macd[k], sig[k]) or any(e9[i] is None or e21[i] is None for i in range(k - 3, k + 1)):
        return None
    hist = macd[k] - sig[k]
    r = rsi_s(c, 14)[k]
    n = 15
    ys = c[-n:]
    xm, ym = (n - 1) / 2, sum(ys) / n
    slope = sum((i - xm) * (y - ym) for i, y in enumerate(ys)) / sum((i - xm) ** 2 for i in range(n))
    cur, prev = m1[k], m1[k - 1]
    lo, hi = CFG["S9_RSI_LO"], CFG["S9_RSI_HI"]
    up_x = any(e9[i - 1] <= e21[i - 1] and e9[i] > e21[i] for i in range(k - 2, k + 1))
    dn_x = any(e9[i - 1] >= e21[i - 1] and e9[i] < e21[i] for i in range(k - 2, k + 1))
    info = f"MACD hist {hist:+.1f}, RSI {r:.0f}, trendline {slope:+.2f}/min"
    if abs(hist) < c[-1] * CFG["S9_MIN_HIST_PCT"] / 100:    # weak MACD: a flat, choppy market
        return None
    if up_x and e9[k] > e21[k] and hist > 0 and lo <= r <= hi and slope > 0 and bias >= 0 and \
            cur["c"] > cur["o"] and cur["c"] > prev["h"]:
        return 1, cur["l"], f"Scalp CE: 1-min EMA 9/21 cross up, {info}, green close above the last high"
    if dn_x and e9[k] < e21[k] and hist < 0 and 100 - hi <= r <= 100 - lo and slope < 0 and bias <= 0 and \
            cur["c"] < cur["o"] and cur["c"] < prev["l"]:
        return -1, cur["h"], f"Scalp PE: 1-min EMA 9/21 cross down, {info}, red close below the last low"
    return None


class Strategy9(PaperStrat):
    """SCALPING (paper only) on 1-minute candles built from the live price feed.
    Entry: s9_signal on each finished 1-minute candle (EMA 9/21 crossover, MACD, RSI and trendline all agree),
    with the 5-minute bias not against it.
    Stop = the low of the signal candle, the candle before the entry (CE; PE: its high). It NEVER moves.
    No fixed target (S9_RR=0): once a finished 1-minute candle's low is above the entry, price breaking that low books
    the profit (PE: the high, below the entry).
    Skipped if the stop is further than S9_MAX_RISK_PCT % of price. Optional time exit S9_MAX_MIN (0 = off).
    At most S9_MAX_TRADES a day per symbol, S9_COOL_MIN minutes between trades. Not backtested: there is no free
    1-minute history, so this collects its own paper results."""
    strat, tag, strat_name, short, rr_key, cfg_key = 9, TAG(9), "Strategy 9 (scalping)", "S9", "S9_RR", "STRATEGY9"

    @staticmethod
    def enabled(name):
        return CFG["STRATEGY9"] and name in CFG["S9_SYMBOLS"]

    def new_day(self):
        self.done1, self.n_today, self.free_at = None, 0, None

    def day_state(self, rows):
        self.n_today = len(rows)
        last = max((y["exit_t"] for y in rows if not y["open"]), default=None)
        self.free_at = last and last + dt.timedelta(minutes=CFG["S9_COOL_MIN"])

    def signal(self):
        return None                                    # entries come from on_tick, once a minute

    def on_tick(self, lo, hi=None, t=None, op=None, live=True):
        now = t if self.demo else now_ist()
        self.tick_exits(lo, hi, now, op, live)          # real exit time (not the start of the 5-min candle)
        tr = self.trade
        if tr and tr.get("book_at") is not None and (lo - tr["book_at"]) * (1 if tr["side"] == "CE" else -1) <= 0:
            self.out(self.close_trade(tr["book_at"], "Profit booked: a candle broke the previous candle's "
                                      + ("low" if tr["side"] == "CE" else "high"), now), CFG["S9_ALERTS"])
            return
        if self.trade and CFG["S9_MAX_MIN"] and (now - self.trade["t"]).total_seconds() >= CFG["S9_MAX_MIN"] * 60:
            self.out(self.close_trade(lo, f"Scalp time exit ({CFG['S9_MAX_MIN']} min)", now), CFG["S9_ALERTS"])
            return
        if self.trade and not self.demo and now.time() >= self.sess["sqoff"]:
            self.out(self.close_trade(lo, "Square-off time", now), CFG["S9_ALERTS"])
            return
        m1 = self.base.bars(1)[:-1]                    # finished 1-minute candles only
        if not m1 or m1[-1]["t"] == getattr(self, "done1", None):
            return
        if getattr(self, "day", None) != m1[-1]["t"].date():
            self.day, self.losses = m1[-1]["t"].date(), 0
            self.new_day()
        self.done1 = m1[-1]["t"]
        tr = self.trade
        if tr and m1[-1]["t"] > tr.get("bar1", tr["t"]):  # profit exit level = low (CE) / high (PE) of the candle just closed,
            lvl = m1[-1]["l"] if tr["side"] == "CE" else m1[-1]["h"]   # only once it is past the entry (the SL never moves)
            if (lvl - tr["entry"]) * (1 if tr["side"] == "CE" else -1) >= tr["entry"] * CFG["S9_BOOK_MIN_PCT"] / 100:
                tr["book_at"] = lvl                     # far enough past the entry that the option profit covers costs
            return
        if self.trade or self.n_today >= CFG["S9_MAX_TRADES"] or (self.free_at and now < self.free_at):
            return
        a = self.base.a or {}
        if a.get("adx", 0) < CFG["S9_MIN_ADX"]:          # choppy (no trend on 5 min): scalps keep getting stopped out
            return
        sig = s9_signal(m1[-60:], a.get("bias", 0))
        if not sig:
            return
        d, sl, why = sig
        px = m1[-1]["c"]
        if abs(px - sl) > px * CFG["S9_MAX_RISK_PCT"] / 100:
            log.info("%s S9 %s skipped: stop too far", self.name, "CE" if d == 1 else "PE")
            return
        before = self.trade
        self.try_enter((d, sl, why, px, (m1[-1]["t"] + dt.timedelta(minutes=1)) if self.demo else now), CFG["S9_ALERTS"])
        if self.trade is not before and self.trade:
            self.n_today += 1
            self.trade["bar1"] = m1[-1]["t"]              # the signal candle: profit levels come from candles after it
            if not CFG["S9_RR"]:                          # no fixed target: far away, the trailing stop exits
                self.trade["tgt"] = px + d * 10 * abs(px - sl)
            self.keep_rules()

    def close_trade(self, px, why, t=None, fill=None, live=True):
        msg = super().close_trade(px, why, t, fill, live)
        self.free_at = (t or now_ist()) + dt.timedelta(minutes=CFG["S9_COOL_MIN"])
        return msg

    min_risk = 0.0001                                  # a 1-minute candle stop is small on purpose

    def entry_from(self):
        return dt.time(9, 20)

    def rule_text(self):
        tgt = "no fixed target" if not CFG["S9_RR"] else f"target {CFG['S9_RR']:g}R"
        return ("1-min EMA 9/21 cross + MACD + RSI + trendline, with the 5-min bias; fixed stop at the signal candle low / high; profit "
                f"booked when a candle breaks the previous one; {tgt}; max {CFG['S9_MAX_TRADES']} a day")


class GrowwORB(PaperStrat):
    """Groww ORB (paper only), from "Opening Range Breakout Strategy Backtested on Nifty" (Backtested by Groww, ORB
    part 1: 1,668 NIFTY sessions, Jan 2020 - Sep 2026, spot points before costs). The range is the high / low of the
    first OR_MIN minutes from 09:15. Signals are 1-minute CLOSES (5-minute closes if there are no live ticks yet).
    Stop = the other side of the range, hit only by a 1-minute close past it. No target: out at square-off. Not in the
    video: SL lock (SL_LOCK_STRATS), see sl_lock. One trade a day. Each subclass is the filtered setup the video picked for its range length."""
    rr_key, min_risk, OR_MIN = "S6_RR", 0.0001, 60

    @property
    def EXIT_NOTE(self):
        at, keep = CFG["SL_LOCK_AT"], CFG["SL_LOCK_KEEP"]
        return "(needs a 1-min close past it)   No target: out at square-off" + (
            f". Up ₹{at:,.0f} a lot: the stop locks ₹{keep:,.0f} a lot" if at and self.strat in CFG["SL_LOCK_STRATS"] else "") + (
            f". Above ₹{CFG['PROFIT_LOCK']:,.0f} profit: the stop locks that" if CFG["PROFIT_LOCK"] else "")

    def sl_lock(self, px, live=True):
        """Price px puts the trade SL_LOCK_AT Rs a lot up: move the stop past the entry, from now on hit by a touch.
        Above PROFIT_LOCK Rs for the whole trade (the lots of the real trade when there is one): the stop locks that profit.
        Real money follows: its exit is this trade's exit."""
        tr, at, keep = self.trade, CFG["SL_LOCK_AT"], CFG["SL_LOCK_KEEP"]
        if not tr:
            return
        d, per_pt = 1 if tr["side"] == "CE" else -1, CFG["DELTA"] * self.inst["lot"]
        gain, lots = (px - tr["entry"]) * d * per_pt, tr.get("lots", self.inst["lots"])       # gain: Rs a lot
        n = (LIVE.lots_of(self.pkey) if LIVE and not self.demo else 0) or lots
        if CFG["PROFIT_LOCK"] and gain * n > CFG["PROFIT_LOCK"]:
            keep = CFG["PROFIT_LOCK"] / n
        elif not at or gain < at or self.strat not in CFG["SL_LOCK_STRATS"]:
            return
        new = tr["entry"] + d * keep / per_pt
        if (new - tr["sl"]) * d <= 1e-9:
            return                                     # never loosen the stop
        tr["sl"], tr["lock"], tr["close_stop"] = new, keep * lots, False
        if self.paper:
            self.paper.trail(self.pkey, new, tr["lock"])
            if live and not self.demo:                 # a restart must not check prices from before the lock against it
                self.paper.mark(self.pkey, now_ist())
        self.keep_rules()
        if live and not self.demo and not CFG["TG_QUIET"]:
            tg_text(f"{self.tag}\n🔒 <b>{self.name} {tr['side']}: SL moved to {new:,.2f}</b>\nLocks about ₹{keep:,.0f} a lot (estimate)")

    @classmethod
    def enabled(cls, name):
        return CFG[cls.cfg_key] and name in CFG["GROWW_SYMBOLS"]

    def new_day(self):
        self.orr, self.used, self.first, self.inside, self.done1 = None, False, None, False, None

    can_enter = True

    def step(self, notify=True, enter=True):
        self.can_enter = enter                         # at startup the last candle is old: never enter on it
        try:
            super().step(notify, enter)
        finally:
            self.can_enter = True

    def default_rules(self, tr):
        d = 1 if tr["side"] == "CE" else -1
        return {"sl_only": True, "close_stop": True, "fib": [], "tgt": tr["entry"] + d * 100 * abs(tr["entry"] - tr["sl"])}

    def day_state(self, rows):
        """After a restart: one trade a day still counts; else go through today's 5-min closes again without entering,
        so a break / retest already seen (or missed while the bot was off) is known."""
        self.new_day()
        if rows:
            self.used = True
            return
        for c in [x for x in self.cs if x["t"].date() == self.day]:
            now = c["t"] + dt.timedelta(minutes=5)
            if now <= self.range_end(self.day):
                continue
            r = self.get_range(self.day)
            if not r:
                return
            if self.rule(1 if c["c"] > r["hi"] else -1 if c["c"] < r["lo"] else 0, r, now):
                self.used = True
            if self.used:
                return

    def range_end(self, day):
        return dt.datetime.combine(day, self.sess["open"]) + dt.timedelta(minutes=self.OR_MIN)

    def entry_from(self):
        return self.range_end(dt.date.today()).time()

    def get_range(self, day):
        if self.orr is None:
            rg = [x for x in self.cs[-200:] if x["t"].date() == day and
                  self.sess["open"] <= x["t"].time() < self.range_end(day).time()]
            if len(rg) < max(1, self.OR_MIN // 5):
                return None
            hi, lo = max(x["h"] for x in rg), min(x["l"] for x in rg)
            self.orr = {"hi": hi, "lo": lo, "pct": (hi - lo) / rg[0]["o"] * 100}
        return self.orr

    def signal(self):
        c = self.cs[-1]
        if self.has_ticks(c["t"].date()):
            return None                                # live: 1-minute candles in on_tick
        self.bar(dict(c, t=c["t"] + dt.timedelta(minutes=5)), notify=True)
        return None

    def has_ticks(self, day):
        m1 = self.base.bars(1)
        return bool(m1) and m1[-1]["t"].date() == day

    def on_tick(self, lo, hi=None, t=None, op=None, live=True):
        self.tick_exits(lo, hi, t, op, live)           # manual sells and a locked stop: the first stop needs a 1-minute close
        if self.trade:
            self.sl_lock(lo if hi is None else hi if self.trade["side"] == "CE" else lo, live)
        m1 = self.base.bars(1)[:-1]                    # finished 1-minute candles
        if not m1 or m1[-1]["t"] == getattr(self, "done1", None):
            return
        if getattr(self, "day", None) != m1[-1]["t"].date():
            self.day, self.losses = m1[-1]["t"].date(), 0
            self.new_day()
        self.done1 = m1[-1]["t"]
        self.bar(dict(m1[-1], t=m1[-1]["t"] + dt.timedelta(minutes=1)), notify=True)

    def bar(self, c, notify=True, live=True):
        """One finished candle; c["t"] = its END time (the entry / exit time)."""
        tr, cl, now = self.trade, c["c"], c["t"]
        if tr:
            d = 1 if tr["side"] == "CE" else -1
            if not tr.get("close_stop"):
                return                                 # locked stop: a touch sells it (on_tick)
            if (cl - tr["sl"]) * d < 0:
                self.out(self.close_trade(cl, f"Stoploss: candle closed {'below' if d == 1 else 'above'} the {self.stop_name(tr)}"
                                          f" {tr['sl']:,.2f}", now, live=live), notify)
            elif not live:                             # candles missed while the bot was off
                self.sl_lock(c["h"] if d == 1 else c["l"], live=False)
            return
        day = now.date()
        if not self.can_enter or getattr(self, "used", True) or now <= self.range_end(day):
            return
        r = self.get_range(day)
        if not r:
            self.used = True
            return
        side = 1 if cl > r["hi"] else -1 if cl < r["lo"] else 0
        sig = self.rule(side, r, now)
        if sig:
            d, why = sig
            self.used = True
            self.try_enter((d, self.first_stop(d, r), why, cl, now), notify)
            if self.trade and self.trade["t"] == now:
                self.trade.update(sl_only=True, close_stop=True, fib=[], tgt=cl + d * 100 * abs(cl - self.trade["sl"]))
                self.keep_rules()

    def first_stop(self, d, r):
        return r["lo"] if d == 1 else r["hi"]

    def stop_name(self, tr):
        return "range low" if tr["side"] == "CE" else "range high"

    def rule(self, side, r, now):
        return None

    def fmt(self, r):
        return f"{self.OR_MIN}-min range {r['lo']:,.2f} - {r['hi']:,.2f} ({r['pct']:.2f} %)"

    def rule_text(self):
        o = getattr(self, "orr", None)
        return (self.fmt(o) + ": " if o else f"Range = first {self.OR_MIN} min: ") + self.RULE


class Strategy10(GrowwORB):
    """60-min breakout: the first 1-min close past the range, if the range is > GROWW_PCT % of the open and it comes
    before 12:00 (video: 648 trades, about 7,000 points; unfiltered 1,579 trades, 8,346 points, 51 % win rate)."""
    strat, tag, strat_name, short, cfg_key = 10, TAG(10), "Strategy 10 (Groww ORB 60-min breakout)", "S10", "STRATEGY10"
    OR_MIN, RULE = 60, "first 1-min close past it, range > 0.5 %, before 12:00; stop = " + ("other side" if CFG["S10_STOP"] != "mid" else "middle of the range")

    def first_stop(self, d, r):
        """Not in the video: the middle of the range (one-year estimate: more profit and a smaller worst fall than the other side)."""
        return super().first_stop(d, r) if CFG["S10_STOP"] != "mid" else (r["hi"] + r["lo"]) / 2

    def stop_name(self, tr):
        return super().stop_name(tr) if CFG["S10_STOP"] != "mid" else "stop"

    def rule(self, side, r, now):
        if not side:
            return None
        self.used = True                               # only the first breakout of the day counts
        if r["pct"] <= CFG["GROWW_PCT"] or now.time() >= CFG["GROWW_NOON"]:
            return None
        return side, f"Groww ORB 60-min breakout: 1-min close {'above' if side == 1 else 'below'} the {self.fmt(r)}"


class Strategy11(GrowwORB):
    """30-min retest: after the first 1-min close past the range, a close back inside, then a close past the SAME side
    again = entry; range <= GROWW_PCT % and entry within GROWW_RETEST_MIN of the first break (video: about 6,487 points)."""
    strat, tag, strat_name, short, cfg_key = 11, TAG(11), "Strategy 11 (Groww ORB 30-min retest)", "S11", "STRATEGY11"
    OR_MIN, RULE = 30, "break, back inside, close past the same side again within 60 min; range <= 0.5 %; stop = other side"

    def rule(self, side, r, now):
        if self.first is None:
            if side:
                self.first = (side, now)
                if r["pct"] > CFG["GROWW_PCT"]:
                    self.used = True                   # big range: the retest did badly
            return None
        f, t0 = self.first
        if now - t0 > dt.timedelta(minutes=CFG["GROWW_RETEST_MIN"]):
            self.used = True
            return None
        if not side:
            self.inside = True
        elif side == f and self.inside:
            return f, (f"Groww ORB 30-min retest: broke {'above' if f == 1 else 'below'} at {t0:%H:%M}, came back inside, "
                       f"1-min close past it again; {self.fmt(r)}")
        elif side == -f:
            self.used = True                           # crossed the whole range: not a retest
        return None


class Strategy12(GrowwORB):
    """5-min reversal: the first 1-min close past one side, back inside, then a 1-min close past the OTHER side = entry
    that way, before 12:00. Stop = the side broken first (video: 599 trades, about 5,424 points)."""
    strat, tag, strat_name, short, cfg_key = 12, TAG(12), "Strategy 12 (Groww ORB 5-min reversal)", "S12", "STRATEGY12"
    OR_MIN, RULE = 5, "break one side, back inside, close past the other side before 12:00; stop = the side broken first"

    def rule(self, side, r, now):
        if now.time() >= CFG["GROWW_NOON"]:
            self.used = True
            return None
        if self.first is None:
            if side:
                self.first = (side, now)
            return None
        f, t0 = self.first
        if not side:
            self.inside = True
        elif side == -f and self.inside:
            return -f, (f"Groww ORB 5-min reversal: broke {'above' if f == 1 else 'below'} at {t0:%H:%M}, failed, 1-min close "
                        f"{'below' if f == 1 else 'above'} the other side; {self.fmt(r)}")
        return None


PAPER_STRATS = [Strategy5, Strategy6, Strategy7, Strategy8, Strategy9, Strategy10, Strategy11, Strategy12]          # paper-only strategies added to every bot that allows them


def attach_s2(bot):
    if CFG["STRATEGY2"] and bot.name not in CFG["S2_SKIP"] and getattr(bot, "s2", None) is None:
        bot.s2 = Strategy2(bot)
        bot.s2.paper = bot.paper
    if CFG["STRATEGY3"] and bot.name in CFG["S3_SYMBOLS"] and getattr(bot, "s3", None) is None:
        bot.s3 = Strategy3(bot)
        bot.s3.paper = bot.paper
    for cls in PAPER_STRATS:
        if cls.enabled(bot.name) and not any(isinstance(x, cls) for x in bot.extra):
            x = cls(bot)
            x.paper = bot.paper
            bot.extra.append(x)
    if getattr(bot, "man", None) is None:
        bot.man = Manual(bot)
        bot.man.paper = bot.paper
    return bot


def bot_by_pkey(k):
    """The bot that owns paper record k (NIFTY, NIFTY-S2, NIFTY-M)."""
    for b in BOTS.values():
        for x in b.all_bots():
            if x.pkey == k:
                return x
    return None


# ============================================================ demo (fake data)
def walk(n, px, seed, sess=None):
    sess = sess or SESS_EQ
    op, cl = sess["open"], sess["close"]
    per_day = int((dt.datetime.combine(dt.date.today(), cl) - dt.datetime.combine(dt.date.today(), op)).total_seconds() // 300)
    rnd = random.Random(seed)
    out, tt, drift = [], dt.datetime.combine(now_ist().date() - dt.timedelta(days=n // per_day + 1), op), 0.0
    for k in range(n):
        if k % 22 == 0:
            drift = rnd.choice([-7, -4, 0, 4, 7]) * px / 26000
        o = px
        c = o + drift + rnd.gauss(0, 11 * px / 26000)
        out.append({"t": tt, "o": o, "h": max(o, c) + abs(rnd.gauss(0, 6 * px / 26000)),
                    "l": min(o, c) - abs(rnd.gauss(0, 6 * px / 26000)), "c": c, "vw": None})
        px = c
        tt += dt.timedelta(minutes=5)
        if tt.time() >= cl or tt.time() < op:
            tt = dt.datetime.combine(tt.date() + dt.timedelta(days=1), op)
    return out


def run_demo_all(candles=900, notify_last=40):
    global SCAN_ROWS, PAPER
    PAPER = Paper() if CFG["PAPER"] else None        # in memory only: demo never touches the real paper file
    start_px = {"NIFTY": 26000, "BANKNIFTY": 58000, "FINNIFTY": 27000, "SENSEX": 85000, "CRUDEOIL": 5600, "GOLD": 130000}
    for j, name in enumerate(CFG["SYMBOLS"]):
        bot = BOTS[name] = Bot(name, demo=True)
        bot.paper = PAPER
        attach_s2(bot)
        allc = walk(candles, float(start_px.get(name, 20000)), 11 + j, bot.sess)
        step = bot.inst["step"]
        for k, c in enumerate(allc):
            bot.on_tick(c["l"], c["h"], c["t"])
            bot.cs.append(c)
            bot.pcr = 1.0 + 0.35 * math.sin(k / 18 + j)
            atm = round(c["c"] / step) * step         # fake option chain so the expiry alert has premiums
            bot.chain = {float(atm + q * step): {"ce_oi": 1e5 * (1 + abs(q)), "pe_oi": 1e5 * (1 + abs(q + 1)),
                                                  "ce_ltp": max(1.0, 18 - 7 * q), "pe_ltp": max(1.0, 18 + 7 * q)}
                         for q in range(-10, 11)}
            if len(bot.cs) >= 40:
                bot.on_close(notify=(name == "NIFTY" and k >= candles - notify_last), draw=(k == candles - 1))
        last = bot.cs[-1]
        bot.cur = {"t": last["t"] + dt.timedelta(minutes=5), "o": last["c"], "h": last["c"] + 6,
                   "l": last["c"] - 4, "c": last["c"] + 3, "vw": None}
        bot.spot = bot.cur["c"]
    names = [("RELIANCE", 1400), ("HDFCBANK", 990), ("ICICIBANK", 1390), ("SBIN", 960)]
    SCAN_ROWS = [(nm, scan_symbol(walk(candles, px, 100 + j))) for j, (nm, px) in enumerate(names)]
    return BOTS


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


# ============================================================ news + trend suggestions (Telegram)
GN = "https://news.google.com/rss/search?hl=en-IN&gl=IN&ceid=IN:en&q="
NEWS_FEEDS = {
    "market": [x for x in E("NEWS_MARKET_FEEDS", GN + "Nifty+OR+Sensex+OR+%22stock+market%22+when:1d,"
               "https://economictimes.indiatimes.com/markets/rssfeeds/1977021501.cms,"
               "https://www.moneycontrol.com/rss/marketreports.xml").split(",") if x],
    "crude": [x for x in E("NEWS_CRUDE_FEEDS", GN + "%22crude+oil%22+price+when:1d,"
              "https://economictimes.indiatimes.com/markets/commodities/rssfeeds/1808152121.cms").split(",") if x],
    "gold": [x for x in E("NEWS_GOLD_FEEDS", GN + "%22gold+price%22+when:1d").split(",") if x],
}
# headline keywords -> rough mood (+ = good for prices, - = bad). Simple and transparent, not a forecast.
MOOD_WORDS = {
    "market": ({"rally", "rallies", "surge", "surges", "soar", "soars", "jump", "jumps", "gain", "gains", "climb",
                "climbs", "rise", "rises", "higher", "record high", "rebound", "rebounds", "recover", "recovers",
                "bull", "bulls", "bullish", "buying", "inflows", "rate cut", "upgrade", "positive", "strong", "green"},
               {"fall", "falls", "slump", "slumps", "crash", "crashes", "plunge", "plunges", "drop", "drops",
                "decline", "declines", "lower", "sell-off", "selloff", "selling", "outflows", "weak", "bear",
                "bears", "bearish", "slide", "slides", "tumble", "tumbles", "loss", "losses", "fear", "fears",
                "war", "tension", "tensions", "rate hike", "downgrade", "red", "worst", "sink", "sinks"}),
    "crude": ({"rise", "rises", "rally", "jump", "jumps", "surge", "surges", "gain", "gains", "higher", "climb",
               "climbs", "supply cut", "output cut", "cuts output", "opec+ cut", "sanctions", "tension", "tensions",
               "war", "attack", "draw", "drawdown", "inventories fall", "stocks fall", "shortage", "bullish"},
              {"fall", "falls", "drop", "drops", "slump", "slumps", "plunge", "plunges", "decline", "declines",
               "lower", "slide", "slides", "glut", "surplus", "build", "inventories rise", "stocks rise",
               "output hike", "raise output", "boost output", "demand worries", "weak demand", "ceasefire",
               "bearish", "tumble", "tumbles", "sink", "sinks"}),
    "gold": ({"rise", "rises", "rally", "jump", "jumps", "surge", "surges", "gain", "gains", "higher", "record",
              "safe haven", "safe-haven", "rate cut", "weak dollar", "dollar falls", "tension", "tensions", "war",
              "central bank buying", "bullish"},
             {"fall", "falls", "drop", "drops", "slump", "slumps", "plunge", "plunges", "decline", "declines", "lower",
              "slide", "slides", "strong dollar", "dollar rises", "rate hike", "profit booking", "profit-taking",
              "ceasefire", "bearish", "tumble", "tumbles", "sink", "sinks"}),
}
_news_cache = {}


def fetch_news(kind, limit=6):
    hit = _news_cache.get(kind)
    if hit and time.time() - hit[0] < 300:
        return hit[1]
    items, seen = [], set()
    cutoff = now_ist() - dt.timedelta(hours=24)
    for url in NEWS_FEEDS.get(kind, []):
        try:
            r = requests.get(url, headers={"User-Agent": NSE.HEADERS["User-Agent"]}, timeout=10)
            root = ET.fromstring(r.content)
        except Exception as e:  # noqa
            log.debug("news %s: %s", url, e)
            continue
        for it in root.iter("item"):
            title = html.unescape((it.findtext("title") or "").strip())
            link = (it.findtext("link") or "").strip()
            src = (it.findtext("source") or "").strip()
            if not src:
                src = re.sub(r"^www\.", "", re.sub(r"^https?://([^/]+).*$", r"\1", url))
            if " - " in title and title.rsplit(" - ", 1)[1].strip() == src:
                title = title.rsplit(" - ", 1)[0]          # Google News adds " - Source"
            try:
                t = parsedate_to_datetime(it.findtext("pubDate")).astimezone(IST).replace(tzinfo=None)
            except Exception:  # noqa
                t = now_ist()
            key = re.sub(r"[^a-z0-9]", "", title.lower())[:60]
            if not title or key in seen or t < cutoff:
                continue
            seen.add(key)
            items.append({"title": title, "link": link, "src": src, "t": t})
    items.sort(key=lambda x: x["t"], reverse=True)
    items = items[:limit]
    _news_cache[kind] = (time.time(), items)
    return items


STOCK_MOOD = (MOOD_WORDS["market"][0] | {"wins", "bags", "order win", "new order", "record profit", "profit rises",
                                         "profit jumps", "beats estimates", "outperform", "buyback", "bonus issue"},
              MOOD_WORDS["market"][1] | {"fraud", "raid", "raids", "probe", "penalty", "fined", "default", "resigns",
                                         "resignation", "misses estimates", "underperform", "block deal", "stake sale",
                                         "profit falls", "ban", "banned", "lawsuit", "pledge"})


def stock_news(nse, sym, company):
    """(mood score, headlines) for one company over 3 days. Raises when the news can't be loaded."""
    name = re.sub(r"\b(ltd|limited)\b\.?", "", company, flags=re.I).strip(" .")
    first = re.findall(r"[a-z0-9&]+", name.lower())[:2]
    r = requests.get("https://news.google.com/rss/search", timeout=15,
                     params={"hl": "en-IN", "gl": "IN", "ceid": "IN:en", "q": f'"{name}" share when:3d'},
                     headers={"User-Agent": NSE.HEADERS["User-Agent"]})
    r.raise_for_status()
    cutoff, items, seen = now_ist() - dt.timedelta(days=3), [], set()
    for it in ET.fromstring(r.content).iter("item"):
        title = html.unescape((it.findtext("title") or "").strip())
        src = (it.findtext("source") or "").strip()
        try:
            t = parsedate_to_datetime(it.findtext("pubDate")).astimezone(IST).replace(tzinfo=None)
        except Exception:  # noqa
            continue                                   # no date: could be old news
        text = title.rsplit(" - ", 1)[0] if src and title.endswith(" - " + src) else title
        words = set(re.findall(r"[a-z0-9&]+", text.lower()))
        key = re.sub(r"[^a-z0-9]", "", text.lower())[:60]
        if t < cutoff or key in seen or not (all(w in words for w in first) or sym.lower() in words):
            continue
        seen.add(key)
        items.append({"title": text, "src": src, "t": t})
    items = sorted(items, key=lambda x: x["t"], reverse=True)[:8]
    score, _ = news_mood(items, words=STOCK_MOOD)
    # headlines that moved the score come first
    lines = [f"{x['title']} ({x['src']}, {x['t']:%d %b})" for x in sorted(items, key=lambda x: -abs(x["mood"]))]
    filings = nse.get("/api/corporate-announcements", {"index": "equities", "symbol": sym}) if nse else None
    for f in (filings if isinstance(filings, list) else [])[:20]:
        try:
            t = dt.datetime.strptime(f["an_dt"], "%d-%b-%Y %H:%M:%S")
        except (KeyError, ValueError, TypeError):
            continue
        if t >= cutoff and f.get("desc"):
            lines.insert(1, f"NSE filing: {f['desc']} ({t:%d %b})")
            break
    return score, lines


def news_mood(items, kind=None, words=None):
    up, dn = words or MOOD_WORDS[kind]
    score = 0
    for it in items:
        t = " " + re.sub(r"[^a-z0-9+\- ]", " ", it["title"].lower()) + " "
        u = sum(1 for w in up if f" {w} " in t)
        d = sum(1 for w in dn if f" {w} " in t)
        it["mood"] = (u > d) - (d > u)
        score += it["mood"]
    label = "🟢 positive" if score >= 2 else "🔴 negative" if score <= -2 else "⚪ mixed"
    return score, label


S1_MOOD = {}         # news kind -> (time read, mood score) for the Strategy 1 news gate
NEWS_FIXED = None    # tests / backtests: force the news side (1, -1 or 0)


def _s1_mood_refresh(kind):
    try:
        S1_MOOD[kind] = (time.time(), news_mood(fetch_news(kind), kind)[0])
    except Exception as e:                                  # no news = no clear side
        log.warning("S1 news mood %s: %s", kind, e)


def s1_news_side(kind):
    """+1 bullish news, -1 bearish, 0 no clear side. Read in the background so a slow feed never holds a candle."""
    if NEWS_FIXED is not None:
        return NEWS_FIXED
    hit = S1_MOOD.get(kind)
    if hit is None or time.time() - hit[0] >= CFG["S1_NEWS_MINUTES"] * 60:
        S1_MOOD[kind] = (time.time(), hit[1] if hit else 0)
        if hit is None:
            _s1_mood_refresh(kind)                          # first read: wait for it once
        else:
            threading.Thread(target=_s1_mood_refresh, args=(kind,), daemon=True).start()
    sc, m = S1_MOOD[kind][1], CFG["S1_NEWS_MIN"]
    return 1 if sc >= m else -1 if sc <= -m else 0


def s1_news_gate(bot, side, a):
    """The Strategy 1 trigger allowed for this side now, or None.
    News on this side: any trigger. News against it: none. No clear news: trendline / Fibonacci only."""
    lo = side.lower()
    if not CFG["S1_NEWS"] or bot.demo:
        return a["why_" + lo]
    s, n = (1 if side == "CE" else -1), s1_news_side(bot.inst["news"])
    if n == s:
        return a["why_" + lo] and a["why_" + lo] + (" + news bullish" if s == 1 else " + news bearish")
    if n == -s:
        return None
    return a["tf_" + lo]


def side_hint(bot, mood):
    """One line: trend + which side (CE / PE) fits + strike to watch + what to do now."""
    a = bot.a
    if not a:
        return f"<b>{bot.name}</b>: loading…"
    price = bot.spot or a["price"]
    b = a["bias"]
    st, msg, why = bot.guide(a)
    step = bot.inst["step"]
    atm = round(price / step) * step
    if b == 0:
        side_txt = "no clear side - WAIT"
    else:
        side = "CE" if b == 1 else "PE"
        prem = (bot.chain.get(float(atm)) or {}).get("ce_ltp" if side == "CE" else "pe_ltp")
        side_txt = (f"<b>{'BUY CE (call)' if side == 'CE' else 'BUY PE (put)'} side</b> - watch {atm:,.0f} {side}"
                    + (f" @ ₹{prem:.2f}" if prem else ""))
        if (side == "CE" and mood <= -2) or (side == "PE" and mood >= 2):
            side_txt += "  ⚠️ news is against this side"
        elif (side == "CE" and mood >= 2) or (side == "PE" and mood <= -2):
            side_txt += "  ✅ news agrees"
    return (f"<b>{bot.name}</b> {price:,.2f} ({fmt(a['chg'])}%)  {a['reg_txt']}\n"
            f"   Bias {a['score']:+d}/{CFG['BIAS_MAX']} → {side_txt}\n   Now: {['⛔', '⏳', '✅', '📌'][st]} {msg}")


def news_message():
    kinds = sorted({b.inst["news"] for b in BOTS.values()})
    news = {k: fetch_news(k) for k in kinds}
    mood = {k: news_mood(news[k], k) for k in kinds}
    lines = [f"📰 <b>NEWS &amp; TREND</b>   ⏰ {now_ist():%d-%b %H:%M} IST"]
    lines.append("   ".join(f"{'Stocks' if k == 'market' else 'Crude'} news mood: <b>{mood[k][1]}</b> ({mood[k][0]:+d})"
                           for k in kinds))
    lines.append("")
    for b in BOTS.values():
        open_now = b.demo or (now_ist().weekday() < 5 and b.sess["open"] <= now_ist().time() < b.sess["close"])
        lines.append(side_hint(b, mood[b.inst["news"]][0]) + ("" if open_now else "   (market closed)"))
    for k in kinds:
        if not news[k]:
            continue
        lines.append("")
        lines.append(f"<b>{'Market' if k == 'market' else 'Crude oil'} headlines</b>")
        for it in news[k][:5]:
            dot = "🟢" if it.get("mood", 0) > 0 else "🔴" if it.get("mood", 0) < 0 else "▫️"
            lines.append(f"{dot} <a href=\"{html.escape(it['link'], quote=True)}\">{html.escape(it['title'])}</a>"
                         f" <i>({html.escape(it['src'])}, {it['t']:%H:%M})</i>")
    lines.append("")
    lines.append(f"<i>Side = indicators (bias /{CFG['BIAS_MAX']}). News mood = headline keywords, rough. "
                 "Enter only on a BUY alert, with a stop-loss. Not advice.</i>")
    return "\n".join(lines)


NEWS_SENT = set()          # headlines already sent today


def news_due():
    """True when there are headlines that haven't been sent yet (so the same news isn't sent again)."""
    kinds = sorted({b.inst["news"] for b in BOTS.values()})
    keys = {re.sub(r"[^a-z0-9]", "", it["title"].lower())[:60] for k in kinds for it in fetch_news(k)[:5]}
    new = keys - NEWS_SENT
    if not new:
        return False
    if len(NEWS_SENT) > 500:
        NEWS_SENT.clear()
    NEWS_SENT.update(keys)
    return True


def daily_candles(ticker):
    """About a year of daily candles (Yahoo), finished sessions only."""
    df = yf_frame(ticker, "1y", "1d")
    n = now_ist()
    out = []
    for ts, r in df.iterrows():
        d = ts.date()
        if d >= n.date() and n.time() < CLOSE_T:
            continue                                  # today's session isn't finished
        out.append({"t": dt.datetime.combine(d, dt.time()), "o": float(r["Open"]), "h": float(r["High"]),
                    "l": float(r["Low"]), "c": float(r["Close"])})
    return out


def premarket_report(chat=None):
    """Before 09:15: one chart + outlook per symbol, then the headlines and global cues."""
    n = now_ist()
    news = fetch_news("market", limit=8)
    score, label = news_mood(news, "market")
    cues = []
    for nm, tk in premarket.GLOBAL:
        try:
            df = yf_frame(tk, "5d", "1d")
            if len(df) >= 2:
                a, b = float(df["Close"].iloc[-2]), float(df["Close"].iloc[-1])
                cues.append((nm, b, (b / a - 1) * 100))
        except Exception as e:  # noqa
            log.debug("premarket cue %s: %s", tk, e)
    idx = [m for nm, _, m in cues if nm not in ("Crude (WTI)", "USD/INR")]
    gp = sum(idx) / len(idx) if idx else None
    for name in CFG["PREMARKET_SYMBOLS"]:
        inst = INSTRUMENTS.get(name)
        if not inst:
            continue
        try:
            days = daily_candles(inst["yahoo"])
            a = premarket.analyse(days, inst["step"])
            if not a:
                continue
            png = premarket.chart_png(days, a, f"{name} daily  ·  pre-market {n:%d-%b-%Y}")
            tg_photo(png, premarket.caption(name, a, score, label, gp, n), chat)
        except Exception as e:  # noqa
            log.warning("premarket %s: %s", name, e)
    lines = [f"🌍 <b>GLOBAL CUES &amp; NEWS</b>   {n:%d-%b %H:%M} IST"]
    lines += [f"{'🟢' if m >= 0 else '🔴'} {nm}: {px:,.2f} ({m:+.2f}%)" for nm, px, m in cues] or ["(global prices unavailable)"]
    lines += ["", f"News mood: <b>{label}</b> ({score:+d})"]
    for it in news[:6]:
        dot = "🟢" if it.get("mood", 0) > 0 else "🔴" if it.get("mood", 0) < 0 else "▫️"
        lines.append(f"{dot} <a href=\"{html.escape(it['link'], quote=True)}\">{html.escape(it['title'])}</a>"
                     f" <i>({html.escape(it['src'])})</i>")
    tg_text("\n".join(lines), chat)


def premarket_loop():
    """Sends the pre-market report once each weekday at PREMARKET_TIME (before the 09:15 open)."""
    path = os.path.join(CFG["DATA_DIR"], "premarket_day.txt")
    hh, mm = map(int, CFG["PREMARKET_TIME"].split(":"))
    while True:
        n = now_ist()
        try:
            with open(path, encoding="utf-8") as f:
                done = f.read().strip()
        except OSError:
            done = ""
        if n.weekday() < 5 and dt.time(hh, mm) <= n.time() < OPEN_T and done != n.date().isoformat():
            try:
                with open(path, "w", encoding="utf-8") as f:
                    f.write(n.date().isoformat())
                premarket_report()
            except Exception as e:  # noqa
                log.warning("premarket: %s", e)
        time.sleep(30)


def news_loop():
    last = 0
    while True:
        n = now_ist()
        open_any = n.weekday() < 5 and any(b.sess["open"] <= n.time() < b.sess["close"] for b in BOTS.values())
        if open_any and time.time() - last >= CFG["NEWS_MINUTES"] * 60:
            try:
                if news_due():
                    tg_text(news_message())
            except Exception as e:  # noqa
                log.warning("news: %s", e)
            last = time.time()
        time.sleep(20)


# ============================================================ Telegram commands
ALIASES = {"crude": "CRUDEOIL", "crudeoil": "CRUDEOIL", "oil": "CRUDEOIL", "bank": "BANKNIFTY", "bn": "BANKNIFTY",
           "gold": "GOLD", "goldm": "GOLD",
           "fin": "FINNIFTY", "nifty50": "NIFTY"}
HELP = ("🤖 <b>Commands</b>\n"
        "/status - one-line view of every symbol\n"
        "/news - headlines + which side (CE / PE) fits now\n"
        "/premarket - daily chart outlook, levels, RSI, global cues + news (sent by itself at 09:00)\n"
        "/nifty /banknifty /finnifty /sensex /crude /gold - full status with chart\n"
        "/paper - paper trading results\n"
        "/pause - stop new BUY calls (owner only); /resume - start them again\n"
        "/liveoff - switch live trading off; /exitall - sell every live position (owner only)\n"
        "/stocks - NIFTY 200 long-term chart setups\n"
        "/defence - all defence stocks\n"
        "/rsi - stocks whose daily RSI crossed below 30 or above 50, and what they did since\n"
        "/stock HAL or /stock tata motors - any NSE share with its daily chart\n"
        "/options - stock option ideas (paper test)\n"
        "/optresults - results of those ideas so far\n"
        "/id - show this chat's ID\n"
        "/help - this list")


def summary_message():
    lines = [f"📋 <b>STATUS</b>   ⏰ {now_ist():%H:%M} IST"]
    for b in BOTS.values():
        if not b.a:
            lines.append(f"<b>{b.name}</b>: loading…")
            continue
        st, msg, _ = b.guide(b.a)
        bias = "CE side" if b.a["bias"] == 1 else "PE side" if b.a["bias"] == -1 else "no side"
        lines.append(f"<b>{b.name}</b> {b.spot or b.a['price']:,.2f} ({fmt(b.a['chg'])}%)  {b.a['reg_txt']}  "
                     f"| {bias} ({b.a['score']:+d}/{CFG['BIAS_MAX']}) | {['⛔', '⏳', '✅', '📌'][st]} {msg}")
    return "\n".join(lines)


def stock_command(cmd, text, chat=None):
    if not STOCKS:
        tg_text("The stock scanner is off (STOCK_SCAN=0).", chat)
    elif cmd == "stocks":
        tg_text(STOCKS.stocks_msg(), chat)
    elif cmd in ("defence", "defense"):
        tg_text(STOCKS.defence_msg(), chat)
    elif cmd == "rsi":
        tg_text(STOCKS.rsi_msg(), chat)
    else:
        q = " ".join(text.strip().split()[1:])
        if not q:
            tg_text("Type a symbol or company name too, e.g. /stock HAL or /stock tata motors", chat)
            return
        sym = q.upper().removesuffix(".NS")
        if sym not in STOCKS.all_names():
            found = STOCKS.search(q, 10)
            if len(found) != 1:
                tg_text(f"Several shares match {html.escape(q[:60])}:\n" + "\n".join(
                    f"<code>/stock {html.escape(s)}</code>  {html.escape(n)}" for s, n in found) if found else
                    f"No NSE share found for {html.escape(q[:60])}.", chat)
                return
            sym = found[0][0]
        png = None
        try:
            png = STOCKS.chart(sym)
        except Exception as e:  # noqa
            log.warning("stock chart %s: %s", sym, e)
        tg_photo(png, STOCKS.stock_msg(sym), chat)


def handle_command(text, chat=None):
    cmd = text.strip().split()[0].split("@")[0].lstrip("/").lower() if text.strip() else ""
    sym = ALIASES.get(cmd, cmd.upper())
    if cmd in ("start", "help"):
        tg_text(HELP, chat)
    elif cmd == "news":
        tg_text(news_message(), chat)
    elif cmd == "premarket":
        premarket_report(chat)
    elif cmd == "status":
        tg_text(summary_message(), chat)
    elif cmd in ("stocks", "defence", "defense", "stock", "rsi"):
        stock_command(cmd, text, chat)
    elif cmd in ("options", "optresults"):
        tg_text("Stock option ideas are off (OPT_SCAN=0)." if not OPTIONS else
                OPTIONS.message() if cmd == "options" else OPTIONS.results_message(), chat)
    elif cmd in ("liveoff", "exitall"):
        ids = chat_ids()
        if chat is not None and (not ids or str(chat) != ids[0]):
            tg_text("Only the owner can do this, from their private chat with the bot.", chat)
        elif not LIVE or not LIVE.broker:
            tg_text("Live trading isn't set up.", chat)
        elif cmd == "liveoff":
            LIVE.set(on=False, who="Telegram")
        else:
            n = LIVE.exit_all("/exitall from Telegram")
            tg_text(f"Selling {n} live position(s) now." if n else "No open live positions.", chat)
    elif cmd in ("pause", "resume"):
        ids = chat_ids()
        if chat is not None and (not ids or str(chat) != ids[0]):
            tg_text("Only the owner can pause or start calls, from their private chat with the bot.", chat)
        elif not set_pause(cmd == "pause", "Telegram"):
            tg_text("New BUY calls are already " + ("paused." if cmd == "pause" else "running."), chat)
    elif cmd == "paper":
        tg_text(PAPER.message() if PAPER else "Paper trading is off (PAPER=0).", chat)
    elif sym in BOTS:
        b = BOTS[sym]
        if not b.a:
            tg_text(f"{sym}: still loading data, try again in a minute.", chat)
            return
        with b.lock:
            png = b.png
        tg_photo(png, b.status_msg(), chat)
    else:
        tg_text("I don't know that command.\n" + HELP, chat)


def command_loop():
    tok = CFG["TELEGRAM_TOKEN"]
    if not (tok and chat_ids()):
        return
    url = f"https://api.telegram.org/bot{tok}/getUpdates"
    offset = None
    try:                                   # skip messages sent while the bot was off
        old = requests.get(url, params={"offset": -1, "timeout": 0}, timeout=15).json().get("result", [])
        if old:
            offset = old[-1]["update_id"] + 1
    except Exception:  # noqa
        pass
    while True:
        try:
            r = requests.get(url, params={"timeout": 30, "offset": offset}, timeout=45).json()
            for u in r.get("result", []):
                offset = u["update_id"] + 1
                m = u.get("message") or {}
                cid = str(m.get("chat", {}).get("id"))
                text = m.get("text") or ""
                if text.split("@")[0].strip().lower() == "/id":       # anyone can ask for their chat ID
                    tg_text(f"This chat ID is <code>{cid}</code>\nAdd it to TELEGRAM_CHAT_ID on the server "
                            "(comma-separated) to receive alerts here.", cid)
                    continue
                if cid not in chat_ids():                             # only listed people / groups
                    continue
                if text.startswith("/"):
                    handle_command(text, cid)
        except Exception as e:  # noqa
            log.debug("telegram commands: %s", e)
            time.sleep(5)


# ============================================================ live data feed (all indices)
SCAN_ROWS = []


def company_names():
    return STOCKS.all_names() if STOCKS else stock_scan.load_all(os.path.join(CFG["DATA_DIR"], "all_stocks_cache.json"))[0]


def make_options():
    """The scanner has its own NSE session: requests sessions aren't safe to share between threads."""
    return stock_options.OptionScanner(CFG["DATA_DIR"], pe=CFG["OPT_PE"], max_risk=CFG["OPT_MAX_RISK"],
                                       vol_min=CFG["OPT_VOLUME"], top=CFG["OPT_TOP"])


class Feed:
    def __init__(self, bots):
        self.bots = bots
        self.nse = NSE()
        self.yspot = {}           # name -> (time, price) for indices NSE doesn't list (SENSEX)
        self.basis = {}           # name -> (futures - spot, futures VWAP)
        self.spots = {}           # last NSE index prices

    def side_loop(self, eq):
        """Option chains and futures VWAP on their own thread and NSE session, round robin."""
        nse, names, rr = NSE(), list(eq), 0
        last_chain, last_fut = {}, {}
        while True:
            n = now_ist()
            if n.weekday() >= 5 or not (OPEN_T <= n.time() < CLOSE_T):
                time.sleep(20)
                continue
            rr += 1
            nm = names[rr % len(names)]
            bot, t0 = eq[nm], time.time()
            try:
                if bot.inst["oc"] and t0 - last_chain.get(nm, 0) >= CFG["CHAIN_SECONDS"]:
                    oc = nse.option_chain(bot.inst["oc"])
                    if oc:
                        bot.pcr, bot.chain, bot.expiry = oc["pcr"], oc["chain"], oc["expiry"]
                        bot.chain_t = time.time()
                    last_chain[nm] = t0
                if bot.inst["oc"] and t0 - last_fut.get(nm, 0) >= CFG["FUT_SECONDS"]:
                    fut = nse.futures(bot.inst["oc"])
                    px0 = self.spots.get(bot.inst["nse_index"])
                    if fut and fut["price"] and fut["vwap"] and px0:
                        self.basis[nm] = (fut["price"] - px0, fut["vwap"])
                    last_fut[nm] = t0
            except Exception as e:  # noqa
                log.warning("chain/futures %s: %s", nm, e)
            time.sleep(0.5)

    def yahoo_spot_loop(self, bot):
        """SENSEX price every ~2 s on its own thread, so a slow Yahoo reply never delays NIFTY/BANKNIFTY."""
        while True:
            n = now_ist()
            if n.weekday() >= 5 or not (OPEN_T <= n.time() < CLOSE_T):
                time.sleep(20)
                continue
            px = yahoo_last(bot.inst["yahoo"])
            if px:
                self.yspot[bot.name] = (time.time(), px)
            time.sleep(CFG["SENSEX_SECONDS"])

    def scanner_loop(self):
        global SCAN_ROWS
        pairs = [p.split("=", 1) for p in CFG["SCAN_SYMBOLS"].split(",") if "=" in p]
        last = 0
        while pairs:
            n = now_ist()
            busy = n.weekday() < 5 and OPEN_T <= n.time() < CLOSE_T
            if time.time() - last >= (CFG["SCAN_SECONDS"] if busy else 1800):
                try:
                    data = yahoo_candles([tk for _, tk in pairs])
                    SCAN_ROWS = [(name, scan_symbol(data.get(tk) or [])) for name, tk in pairs]
                except Exception as e:  # noqa
                    log.warning("scanner failed: %s", e)
                last = time.time()
            time.sleep(10)

    def load(self):
        for name, bot in self.bots.items():
            inst = bot.inst
            if inst["oc"]:
                oc = self.nse.option_chain(inst["oc"])          # PCR even before the market opens
                if oc:
                    bot.pcr, bot.chain, bot.expiry = oc["pcr"], oc["chain"], oc["expiry"]
                    bot.chain_t = time.time()
            bot.cs = load_history(name, inst["yahoo"], inst.get("fx"), bot.sess, inst.get("mult", 1.0))
            bot.old60 = load_hourly(inst["yahoo"], inst.get("fx"), bot.sess, inst.get("mult", 1.0))
            if bot.cs:
                bot.on_close(notify=False, enter=False)     # the last candle is old: never enter on it
            if bot.paper:
                bot.paper.restore(bot)
            if bot.s2 and bot.s2.paper:
                bot.s2.paper.restore(bot.s2)
            if bot.s3 and bot.s3.paper:
                bot.s3.paper.restore(bot.s3)
            for x in bot.extra:
                if x.paper:
                    x.paper.restore(x)
            if bot.man and bot.man.paper:
                bot.man.paper.restore(bot.man)
        if LIVE:
            LIVE.restore(self.bots)

    def mcx_loop(self, bot):
        """Crude oil: MCX hours 09:00-23:30/23:55, price = WTI (Yahoo) x USD/INR, every 5 s."""
        fx, was_open = (0, None), False
        while True:
            try:
                now = now_ist()
                t0 = time.time()
                open_now = now.weekday() < 5 and bot.sess["open"] <= now.time() < mcx_close(now.date())
                if not open_now:
                    if was_open:
                        if bot.cur:
                            with bot.lock:
                                bot.cs.append(bot.cur)
                            save_candle(bot.name, bot.cur)
                            bot.cur = None
                            bot.on_close()
                        if bot.trade:
                            tg_text(bot.close_trade(bot.spot or bot.cs[-1]["c"], "Market closed", bot.cs[-1]["t"]))
                        tg_text(f"🔔 {bot.name}: MCX closed {now:%d-%b %H:%M}.")
                        msg = paper_summary()
                        if msg:
                            tg_text(msg)
                    was_open = False
                    time.sleep(30)
                    continue
                if not was_open:
                    tg_text(f"📡 {bot.name} started {now:%d-%b %H:%M} IST (MCX hours, price: "
                            f"{'MCX futures from your broker' if bot.name in broker.MCX_FUT and CFG['MCX_FROM_BROKER'] and LIVE and LIVE.broker else bot.src or 'estimate'}"
                            f"; new trades from {bot.sess['entry_from']:%H:%M})")
                    was_open = True
                if t0 - fx[0] >= 300 or fx[1] is None:
                    fx = (t0, yahoo_last(bot.inst["fx"]) or fx[1])
                usd = yahoo_last(bot.inst["yahoo"])
                est = usd * fx[1] * bot.inst.get("mult", 1.0) if usd and fx[1] else None
                mcx = self.mcx_price(bot)
                if mcx and est and bot.mcx_ratio is None:
                    ratio = mcx[0] / est
                    if 0.8 < ratio < 1.25:                # a wild ratio means a wrong contract or price: ignore it
                        bot.to_mcx(ratio, mcx[1])
                    else:
                        log.warning("MCX price %.1f vs estimate %.1f looks wrong, not used", mcx[0], est)
                        mcx = None
                if mcx and bot.mcx_ratio:
                    self.push(bot, mcx[0], now, None, src="mcx")
                elif est:
                    self.push(bot, est * (bot.mcx_ratio or 1), now, None, src="est")
                if bot.name in CFG["STATUS_SYMBOLS"] and bot.a and t0 - bot.last_status >= CFG["STATUS_MINUTES"] * 60:
                    bot.send_status()
                    bot.last_status = t0
            except Exception as e:  # noqa
                log.warning("%s loop: %s", bot.name, e)
            time.sleep(5)

    def mcx_price(self, bot):
        """(price, contract) from the broker, or None. After a failure, waits a minute before asking again."""
        waits = self.__dict__.setdefault("mcx_waits", {})
        if bot.name not in broker.MCX_FUT or not (CFG["MCX_FROM_BROKER"] and LIVE and LIVE.broker) or \
                time.time() < waits.get(bot.name, 0):      # crude (CRUDEOIL) and gold (GOLDM futures)
            return None
        try:
            got = LIVE.mcx_ltp(bot.name)
            if bot.mcx_ratio:                        # back on real MCX prices after a failure
                bot.src = f"MCX {got[1]} (live from broker)"
            return got
        except Exception as e:  # noqa
            waits[bot.name] = time.time() + 60
            if time.time() - getattr(self, "mcx_warned", 0) > 600:
                self.mcx_warned = time.time()
                log.warning("MCX price from broker failed, using the estimate: %s", e)
            if bot.mcx_ratio:
                bot.src = "WTI × USD/INR scaled to MCX (broker price unavailable)"
            return None

    def push(self, bot, px, now, basis, src=None):
        tf = CFG["TF_MIN"]
        bot.spot = px
        with bot.lock:
            if bot.ticks and bot.ticks[-1][0].date() != now.date():
                bot.ticks.clear()                         # new day
            bot.ticks.append((now, px))
        start = dt.datetime.combine(now.date(), bot.sess["open"])
        b = start + dt.timedelta(minutes=int((now - start).total_seconds() // (tf * 60)) * tf)
        if bot.cs and b <= bot.cs[-1]["t"]:
            return
        if bot.cur is None or b > bot.cur["t"]:
            if bot.cur:
                done = dict(bot.cur)
                with bot.lock:
                    bot.cs.append(done)
                    bot.cs = bot.cs[-9000:]
                save_candle(bot.name, done)
                bot.on_close()
            bot.cur = {"t": b, "o": px, "h": px, "l": px, "c": px, "vw": None}
            if src:
                bot.cur["src"] = src
        else:
            bot.cur["h"], bot.cur["l"], bot.cur["c"] = max(bot.cur["h"], px), min(bot.cur["l"], px), px
            if src and bot.cur.get("src") != src:
                bot.cur["src"] = "est"                      # a mixed candle isn't a pure MCX candle
        if basis:
            bot.cur["vw"] = basis[1] - basis[0]          # futures VWAP moved onto spot
        bot.on_tick(px, t=bot.cur["t"])

    def run(self):
        self.load()
        threading.Thread(target=self.scanner_loop, daemon=True).start()
        for b in self.bots.values():
            if b.sess is SESS_MCX:
                threading.Thread(target=self.mcx_loop, args=(b,), daemon=True).start()
        if CFG["NEWS_MINUTES"] > 0:
            threading.Thread(target=news_loop, daemon=True).start()
        if CFG["PREMARKET"]:
            threading.Thread(target=premarket_loop, daemon=True).start()
        if STOCKS:
            threading.Thread(target=STOCKS.loop, kwargs={"paused": paused}, args=(tg_text, dt.time(*map(int, CFG["STOCK_SCAN_TIME"].split(":"))), now_ist),
                             daemon=True).start()
        if OPTIONS:
            threading.Thread(target=OPTIONS.loop, daemon=True, kwargs={"paused": paused}, args=(
                tg_text, dt.time(*map(int, CFG["OPT_SCAN_TIME"].split(":"))), now_ist, company_names)).start()
        if CFG["TG_COMMANDS"]:
            threading.Thread(target=command_loop, daemon=True).start()
        eq = {k: b for k, b in self.bots.items() if b.sess is SESS_EQ}
        if not eq:
            while True:
                time.sleep(3600)
        self.eq = eq
        names = list(eq)
        while True:
            wait_for_market()
            tg_text(f"📡 Bot started {now_ist():%d-%b %H:%M} IST — {', '.join(names)}\nType /help for commands")
            if not getattr(self, "side_started", False):          # slow requests never hold up the price loop
                self.side_started = True
                threading.Thread(target=self.side_loop, args=(eq,), daemon=True).start()
                for b in eq.values():
                    if not b.inst["nse_index"]:
                        threading.Thread(target=self.yahoo_spot_loop, args=(b,), daemon=True).start()
            while True:
                t0 = time.time()
                now = now_ist()
                if now.time() >= CLOSE_T or now.weekday() >= 5:
                    break
                spots = self.nse.spots()                   # one fast request: every NSE index price
                if spots:
                    self.spots = spots
                for name, b in eq.items():
                    if b.inst["nse_index"]:
                        px = spots.get(b.inst["nse_index"])
                    else:                                  # SENSEX: price from its own thread (Yahoo)
                        at, px = self.yspot.get(name, (0, None))
                        if time.time() - at > 60:
                            px = None                      # stale: don't build candles from an old price
                    if px:
                        self.push(b, px, now, self.basis.get(name))
                    if name in CFG["STATUS_SYMBOLS"] and b.a and t0 - b.last_status >= CFG["STATUS_MINUTES"] * 60:
                        b.send_status()
                        b.last_status = t0
                time.sleep(max(0.0, CFG["POLL_SECONDS"] - (time.time() - t0)))
            for name, b in eq.items():
                if b.cur:
                    with b.lock:
                        b.cs.append(b.cur)
                    save_candle(name, b.cur)
                    b.cur = None
                    b.on_close()
                if b.trade:
                    tg_text(b.close_trade(b.spot or b.cs[-1]["c"], "Market closed", b.cs[-1]["t"]))
            tg_text(f"🔔 Market closed {now_ist():%d-%b}. Bot sleeping till next session.")
            msg = paper_summary()
            if msg:
                tg_text(msg)


# ============================================================ web dashboard
HERE = os.path.dirname(os.path.abspath(__file__))


# ============================================================ HTTPS for the desktop app
def https_files():
    """(certificate, key) for the HTTPS port; made once with openssl (a self-signed certificate: the desktop app
    trusts exactly this one, after you compare its fingerprint). None if it can't be made."""
    cert, key = (os.path.join(CFG["DATA_DIR"], f"https_{x}.pem") for x in ("cert", "key"))
    if not (os.path.exists(cert) and os.path.exists(key)):
        import subprocess
        try:
            subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "3650", "-sha256",
                            "-subj", "/CN=niftybot", "-keyout", key, "-out", cert], check=True, capture_output=True, timeout=60)
            os.chmod(key, 0o600)
        except (OSError, subprocess.SubprocessError) as e:
            log.error("HTTPS off: could not make a certificate with openssl (%s)", e)
            return None
        log.info("HTTPS certificate made. Fingerprint: %s", https_fingerprint(cert))
    return cert, key


def https_fingerprint(cert=None):
    import ssl
    cert = cert or os.path.join(CFG["DATA_DIR"], "https_cert.pem")
    with open(cert, encoding="ascii") as f:
        der = ssl.PEM_cert_to_DER_cert(f.read())
    return ":".join(f"{b:02X}" for b in hashlib.sha256(der).digest())


# desktop app logins: a random token per device, only its hash is kept on the server
APP_LOCK = threading.Lock()


def app_tokens_path():
    return os.path.join(CFG["DATA_DIR"], "app_tokens.json")


def app_tokens():
    try:
        with open(app_tokens_path(), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def write_app_tokens(d):
    p = app_tokens_path()
    tmp = p + ".tmp"
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
        json.dump(d, f)
    os.replace(tmp, p)


def app_token_new(device):
    tok = os.urandom(32).hex()
    with APP_LOCK:
        d = {k: v for k, v in app_tokens().items() if v.get("exp", "") > now_ist().isoformat()}
        d[hashlib.sha256(tok.encode()).hexdigest()] = {"exp": (now_ist() + dt.timedelta(days=30)).isoformat(timespec="seconds"),
                                                       "device": str(device or "")[:40], "at": now_ist().isoformat(timespec="seconds")}
        write_app_tokens(dict(sorted(d.items(), key=lambda kv: kv[1]["at"])[-20:]))
    return tok


def app_token_ok(tok):
    if not tok or len(tok) != 64:
        return False
    v = app_tokens().get(hashlib.sha256(tok.encode()).hexdigest())
    return bool(v) and v.get("exp", "") > now_ist().isoformat()


def app_token_drop(tok):
    with APP_LOCK:
        d = app_tokens()
        if d.pop(hashlib.sha256((tok or "").encode()).hexdigest(), None):
            write_app_tokens(d)


KEY_RE = re.compile(r"[A-Za-z0-9._\-]{20,4000}")


def start_web():
    if not CFG["DASH_PASS"]:
        log.warning("DASH_PASS not set - web dashboard disabled")
        return
    from flask import Flask, Response, jsonify, redirect, request, send_from_directory, session
    app = Flask(__name__)
    app.secret_key = E("DASH_SECRET") or os.urandom(24)
    fails = {}
    page = open(os.path.join(HERE, "static", "dashboard.html"), encoding="utf-8").read()
    login_page = open(os.path.join(HERE, "static", "login.html"), encoding="utf-8").read()

    def bearer():
        """The desktop app's token (only accepted on the HTTPS port)."""
        h = request.headers.get("Authorization", "")
        return h[7:].strip() if request.is_secure and h.startswith("Bearer ") else None

    def ok():
        return session.get("ok") is True or app_token_ok(bearer())

    def too_many(ip):
        return fails.get(ip, (0, 0))[0] >= 5 and time.time() - fails[ip][1] < 600

    @app.route("/api/app/login", methods=["POST"])
    def app_login():
        if not request.is_secure:
            return jsonify({"error": "Use the HTTPS port"}), 403
        ip, b = request.remote_addr, request.get_json(silent=True) or {}
        if too_many(ip):
            return jsonify({"error": "Too many tries, wait 10 minutes"}), 429
        u, p = b.get("u"), b.get("p")
        if isinstance(u, str) and isinstance(p, str) and hmac.compare_digest(u, CFG["DASH_USER"]) and hmac.compare_digest(p, CFG["DASH_PASS"]):
            fails.pop(ip, None)
            log.info("desktop app login from %s (%s)", ip, str(b.get("device", ""))[:40])
            return jsonify({"token": app_token_new(b.get("device")), "user": CFG["DASH_USER"]})
        fails[ip] = (fails.get(ip, (0, 0))[0] + 1, time.time())
        return jsonify({"error": "Wrong user or password"}), 401

    @app.route("/api/app/logout", methods=["POST"])
    def app_logout():
        app_token_drop(bearer())
        return jsonify({"ok": True})

    codes = {}                                       # one-time codes: the app opens the full dashboard without the password

    @app.route("/api/app/webcode", methods=["POST"])
    def app_webcode():
        if not app_token_ok(bearer()):
            return jsonify({"error": "login"}), 401
        now = time.time()
        for k in [k for k, v in list(codes.items()) if v < now]:
            codes.pop(k, None)
        code = os.urandom(24).hex()
        codes[code] = now + 60
        return jsonify({"code": code})

    @app.route("/app/enter")
    def app_enter():
        """The desktop app's Chart & more window: a code from /api/app/webcode (used once, 60 s) logs this window in."""
        exp = codes.pop(request.args.get("c", ""), 0)
        if not request.is_secure or exp < time.time():
            return redirect("/login")
        session["ok"] = True
        session.permanent = True
        return redirect("/")

    @app.route("/api/app/summary")
    def app_summary():
        """Everything the desktop app's Paper screen needs, without chart data."""
        if not ok():
            return jsonify({"error": "login"}), 401
        p = PAPER.view() if PAPER else None
        return send({"paper": p, "paused": paused(), "sym_stop": stopped_syms(), "symbols": list(BOTS),
                     "strategies": strat_list(p), "now": now_ist().isoformat(timespec="seconds")})

    @app.route("/api/live/keys", methods=["POST"])
    def live_keys():
        global LIVE
        if not ok():
            return jsonify({"error": "login"}), 401
        if not request.is_secure:
            return jsonify({"error": "Keys are only accepted over HTTPS (the desktop app)"}), 403
        b = button_body() or {}
        cid, tok = str(b.get("client_id", "")).strip(), str(b.get("token", "")).strip()
        if b.get("confirm") != "KEYS" or not re.fullmatch(r"\d{5,20}", cid) or not KEY_RE.fullmatch(tok):
            return jsonify({"error": "Check the client ID (digits only) and the access token"}), 400
        try:
            if LIVE is None:
                broker.save_keys(CFG["DATA_DIR"], cid, tok)
                LIVE = broker.LiveDesk(dict(CFG, LIVE_BROKER="dhan"), CFG["DATA_DIR"], tg_text)
                LIVE.note(f"🔑 Dhan keys added from the desktop app (client {broker.mask(cid)}). Live trading is OFF until you turn it on.")
            else:
                LIVE.use_keys(cid, tok)
        except broker.BrokerError as e:
            return jsonify({"error": str(e)}), 409
        LIVE.status_t = 0
        v = LIVE.view()
        return jsonify({"ok": True, "status": v["status"], "client": v["client"], "token_until": v["token_until"]})

    @app.route("/login", methods=["GET", "POST"])
    def login():
        err = ""
        if request.method == "POST":
            ip = request.remote_addr
            if fails.get(ip, (0, 0))[0] >= 5 and time.time() - fails[ip][1] < 600:
                return login_page.replace("{err}", "<span class='e'>Too many tries, wait 10 min</span>"), 429
            if hmac.compare_digest(request.form.get("u", ""), CFG["DASH_USER"]) and \
                    hmac.compare_digest(request.form.get("p", ""), CFG["DASH_PASS"]):
                session["ok"] = True
                session.permanent = True
                fails.pop(ip, None)
                return redirect("/")
            fails[ip] = (fails.get(ip, (0, 0))[0] + 1, time.time())
            err = "<span class='e'>Wrong user or password</span>"
        return login_page.replace("{err}", err)

    @app.route("/logout")
    def logout():
        session.clear()
        return redirect("/login")

    @app.route("/")
    def home():
        return page if ok() else redirect("/login")

    @app.route("/favicon.ico")
    def favicon():
        return Response(status=204)

    @app.route("/static/lw.js")
    def lw():
        return send_from_directory(os.path.join(HERE, "static"), "lw.js", max_age=86400)

    def pick():
        sym = request.args.get("sym", "NIFTY").upper()
        return BOTS.get(sym) or next(iter(BOTS.values()))

    def tf_arg():
        try:
            v = int(request.args.get("tf", "5"))
        except ValueError:
            v = 5
        return v if v in (0, 1, 5, 15, 60) else 5

    def send(obj):
        body = json.dumps(obj, separators=(",", ":"), default=str).encode()
        if "gzip" in request.headers.get("Accept-Encoding", "") and len(body) > 2000:
            return Response(gzip.compress(body, 5), mimetype="application/json", headers={"Content-Encoding": "gzip"})
        return Response(body, mimetype="application/json")

    @app.route("/api/state")
    def api():
        if not ok():
            return jsonify({"error": "login"}), 401
        d = pick().state_json(tf_arg())
        d["symbols"] = list(BOTS)
        d["paper"] = PAPER.view() if PAPER else None
        d["paused"] = paused()
        d["sym_stop"] = stopped_syms()
        d["strategies"] = {"1": strat_on(1), "2": strat_on(2), "3": strat_on(3), "s3_ready": bool(CFG["STRATEGY3"]),
                           "s2_ready": bool(CFG["STRATEGY2"]),
                           "s2_skip": sorted(CFG["S2_SKIP"]), "list": strat_list(d["paper"]),
                           "live": LIVE.strats() if LIVE and LIVE.broker else None}
        return send(d)

    @app.route("/api/full")
    def api_full():
        if not ok():
            return jsonify({"error": "login"}), 401
        return send(pick().full_json(tf_arg()))

    @app.route("/paper.csv")
    def paper_csv():
        if not ok():
            return redirect("/login")
        return Response(PAPER.csv_text() if PAPER else "", mimetype="text/csv",
                        headers={"Content-Disposition": "attachment; filename=paper_trades.csv"})

    def button_body():
        """JSON body of a dashboard button, or None. Another website can't press these buttons for you:
        same site only, and a JSON body (a plain form post from elsewhere can't send one)."""
        if app_token_ok(bearer()):                  # the desktop app: a token in a header can't come from another site
            body = request.get_json(silent=True)
            return body if isinstance(body, dict) else None
        origin = request.headers.get("Origin") or request.headers.get("Referer") or ""
        same = origin.split("://", 1)[-1].split("/", 1)[0] == request.host
        body = request.get_json(silent=True)
        return body if same and isinstance(body, dict) else None

    @app.route("/api/pause", methods=["POST"])
    def pause_api():
        if not ok():
            return jsonify({"error": "login"}), 401
        body = button_body()
        if not body or not isinstance(body.get("on"), bool):
            return jsonify({"error": "bad request"}), 400
        set_pause(body["on"], "dashboard")
        return jsonify({"paused": paused()})

    @app.route("/api/symstop", methods=["POST"])
    def symstop_api():
        if not ok():
            return jsonify({"error": "login"}), 401
        body = button_body()
        if not body or not isinstance(body.get("on"), bool) or body.get("sym") not in BOTS:
            return jsonify({"error": "bad request"}), 400
        set_sym_stop(body["sym"], body["on"], "dashboard")
        return jsonify({"sym_stop": stopped_syms()})

    @app.route("/api/stratblock", methods=["POST"])
    def stratblock_api():
        if not ok():
            return jsonify({"error": "login"}), 401
        body = button_body()
        n = body.get("n") if body else None
        if not body or isinstance(n, bool) or not isinstance(n, int) or n not in STRATS or not isinstance(body.get("on"), bool) \
                or not isinstance(body.get("sym"), str) or body["sym"] not in BOTS:
            return jsonify({"error": "bad request"}), 400
        set_strat_block(n, body["sym"], body["on"], "dashboard")
        return jsonify({"n": n, "blocked": [s for a, s in strat_blocks() if a == n]})

    @app.route("/api/live")
    def live_api():
        if not ok():
            return jsonify({"error": "login"}), 401
        d = LIVE.view() if LIVE else {"broker": None}
        d["sl_lock"] = sl_lock_view()
        d["list"] = [{"n": x["n"], "short": x["short"], "name": x["name"], "on": x["on"], "ready": x["ready"], "blocked": x["blocked"], "syms": x["syms"]} for x in strat_list()]
        return send(d)

    def live_do(fn):
        if not ok():
            return jsonify({"error": "login"}), 401
        body = button_body()
        if body is None or not LIVE:
            return jsonify({"error": "bad request" if body is None else "Live trading isn't set up."}), 400
        try:
            return jsonify(dict(ok=True, **(fn(body) or {})))
        except broker.BrokerError as e:
            return jsonify({"error": str(e)}), 409

    @app.route("/api/live/set", methods=["POST"])
    def live_set():
        def go(b):
            on, auto = b.get("on"), b.get("auto")
            if (on is not None and not isinstance(on, bool)) or (auto is not None and not isinstance(auto, bool)) or (on is None and auto is None):
                raise broker.BrokerError("bad request")
            # turning on needs the word typed in the dashboard, so a slip of the finger can't start real trading
            if (on or auto) and b.get("confirm") != ("AUTO" if auto else "LIVE"):
                raise broker.BrokerError("Not confirmed")
            LIVE.set(on=on, auto=auto)
        return live_do(go)

    @app.route("/api/live/strat", methods=["POST"])
    def live_strat():
        def go(b):
            n, on = b.get("n"), b.get("on")
            if isinstance(n, bool) or not isinstance(n, int) or not isinstance(on, bool):
                raise broker.BrokerError("bad request")
            if on and b.get("confirm") != "LIVE":
                raise broker.BrokerError("Not confirmed")
            LIVE.set_strat(n, on)
        return live_do(go)

    @app.route("/api/live/stratsym", methods=["POST"])
    def live_strat_sym():
        def go(b):
            n, sym, on = b.get("n"), b.get("sym"), b.get("on")
            if isinstance(n, bool) or not isinstance(n, int) or not isinstance(sym, str) or not isinstance(on, bool):
                raise broker.BrokerError("bad request")
            if on and b.get("confirm") != "LIVE":
                raise broker.BrokerError("Not confirmed")
            LIVE.set_strat_sym(n, sym, on)
        return live_do(go)

    @app.route("/api/live/limit", methods=["POST"])
    def live_limit():
        def go(b):
            k, v = b.get("key"), b.get("value")
            if not isinstance(k, str):
                raise broker.BrokerError("bad request")
            LIVE.set_start(v) if k == "start" else LIVE.set_limit(k, v)
        return live_do(go)

    @app.route("/api/live/lots", methods=["POST"])
    def live_lots():
        def go(b):
            sym, n = b.get("sym"), b.get("n")
            if not isinstance(sym, str) or isinstance(n, bool) or not isinstance(n, int):
                raise broker.BrokerError("bad request")
            if n > 0 and b.get("confirm") != "LIVE":
                raise broker.BrokerError("Not confirmed")
            LIVE.set_lots(sym, n)
        return live_do(go)

    @app.route("/api/live/place", methods=["POST"])
    def live_place():
        return live_do(lambda b: LIVE.place_pending(bot_by_pkey))

    @app.route("/api/live/exit", methods=["POST"])
    def live_exit():
        return live_do(lambda b: LIVE.exit_now(str(b.get("id"))))

    @app.route("/api/live/forget", methods=["POST"])
    def live_forget():
        return live_do(lambda b: LIVE.forget(str(b.get("id"))))

    @app.route("/api/live/exitall", methods=["POST"])
    def live_exitall():
        return live_do(lambda b: {"n": LIVE.exit_all()})

    @app.route("/kite/login")
    def kite_login():
        if not ok():
            return redirect("/login")
        if not LIVE or not isinstance(LIVE.broker, broker.Kite):
            return "Zerodha isn't set up (LIVE_BROKER=zerodha).", 400
        return redirect(LIVE.broker.login_url())

    @app.route("/kite/callback")
    def kite_callback():
        if not ok():                                  # only your logged-in dashboard can save a Zerodha login
            return redirect("/login")
        if not LIVE or not isinstance(LIVE.broker, broker.Kite):
            return "Zerodha isn't set up.", 400
        tok = request.args.get("request_token", "")
        if request.args.get("status") != "success" or not re.fullmatch(r"[A-Za-z0-9]{6,64}", tok):
            return "Zerodha login was cancelled or failed.", 400
        try:
            LIVE.broker.finish_login(tok)
        except Exception as e:  # noqa
            log.warning("kite login: %s", e)
            return "Zerodha login failed. Check KITE_API_SECRET and try again.", 502
        LIVE.status_t = 0
        LIVE.note("Zerodha login done for today (lasts until about 06:00).", alert=False)
        return redirect("/")

    @app.route("/api/strategy", methods=["POST"])
    def strategy_api():
        if not ok():
            return jsonify({"error": "login"}), 401
        body = button_body()
        if not body or body.get("n") not in STRATS or not isinstance(body.get("on"), bool):
            return jsonify({"error": "bad request"}), 400
        set_strat(body["n"], body["on"], "dashboard")
        return jsonify({str(n): strat_on(n) for n in STRATS})

    @app.route("/api/limits", methods=["GET", "POST"])
    def limits_api():
        if not ok():
            return jsonify({"error": "login"}), 401
        if request.method == "POST":
            body = button_body()
            if not body or not isinstance(body.get("limits"), dict):
                return jsonify({"error": "bad request"}), 400
            good, msg = set_limits(body["limits"], "dashboard")
            if not good:
                return jsonify({"error": msg}), 400
        n, rs = day_totals(now_ist().date())
        return jsonify({"limits": limits_view(), "today": {"losses": n, "pnl": rs}, "stop": day_stop(now_ist().date())})

    @app.route("/api/sllock", methods=["GET", "POST"])
    def sl_lock_api():
        if not ok():
            return jsonify({"error": "login"}), 401
        if request.method == "POST":
            body = button_body()
            if not body or any(isinstance(body.get(k), bool) or not isinstance(body.get(k), (int, float)) for k in ("at", "keep")) or \
                    isinstance(body.get("big"), bool) or not isinstance(body.get("big", 0), (int, float)):
                return jsonify({"error": "bad request"}), 400
            try:
                set_sl_lock(body["at"], body["keep"], "dashboard", body.get("big"))
            except ValueError as e:
                return jsonify({"error": str(e)}), 400
        return jsonify(sl_lock_view())

    @app.route("/api/paper/trades")
    def paper_trades_api():
        """Paper trades of some days (?from=2026-12-14&to=2026-12-15), or the latest ones without dates."""
        if not ok():
            return jsonify({"error": "login"}), 401
        if not PAPER:
            return jsonify({"error": "Paper trading is off"}), 400
        d1, d2 = request.args.get("from") or None, request.args.get("to") or None
        try:
            d1, d2 = (dt.datetime.strptime(z, "%Y-%m-%d").date().isoformat() if z else None for z in (d1 or d2, d2 or d1))
        except ValueError:
            return jsonify({"error": "Use dates like 2026-12-14"}), 400
        if d1 and d1 > d2:
            d1, d2 = d2, d1
        return send(PAPER.between(d1, d2))

    @app.route("/api/paper/add", methods=["POST"])
    def paper_add_api():
        """Add money to the paper account from the dashboard (trades are kept)."""
        if not ok():
            return jsonify({"error": "login"}), 401
        body = button_body()
        amt = body.get("amount") if body else None
        if not PAPER:
            return jsonify({"error": "Paper trading is off"}), 400
        if isinstance(amt, bool) or not isinstance(amt, (int, float)) or not 1000 <= amt <= 10_000_000:
            return jsonify({"error": "Enter an amount from ₹1,000 to ₹1,00,00,000"}), 400
        PAPER.add_money(float(amt), f"dashboard {now_ist():%Y-%m-%d %H:%M:%S}")
        tg_setting("dashboard", f"💰 <b>₹{amt:,.0f} added to the paper account</b> from the dashboard. Trades are kept.")
        return jsonify({"capital": PAPER.capital})

    @app.route("/api/paper/auto", methods=["POST"])
    def paper_auto_api():
        if not ok():
            return jsonify({"error": "login"}), 401
        body = button_body()
        if not body or not isinstance(body.get("on"), bool):
            return jsonify({"error": "bad request"}), 400
        set_paper_auto(body["on"], "dashboard")
        return jsonify({"auto": paper_auto()})

    def nse_open():
        n = now_ist()
        return n.weekday() < 5 and dt.time(9, 15) <= n.time() < dt.time(15, 30)

    @app.route("/api/paper/stocks")
    def paper_stocks():
        if not ok():
            return jsonify({"error": "login"}), 401
        if not PAPER:
            return send({"on": False})
        return send(dict(PAPER.stock_view(lambda s: stock_scan.live_price(s + ".NS")), on=True, market=nse_open(),
                         cost_pct=CFG["PAPER_STOCK_COST_PCT"]))

    @app.route("/api/paper/stock/buy", methods=["POST"])
    def paper_stock_buy():
        if not ok():
            return jsonify({"error": "login"}), 401
        body = button_body()
        sym, qty = str((body or {}).get("sym", "")).upper(), (body or {}).get("qty")
        if not body or not PAPER or not isinstance(qty, int) or isinstance(qty, bool) or not 1 <= qty <= 1_000_000:
            return jsonify({"error": "Enter a whole number of shares."}), 400
        names = STOCKS.all_names() if STOCKS else company_names()
        if not re.fullmatch(r"[A-Z0-9&-]{1,20}", sym) or sym not in names:
            return jsonify({"error": "No NSE share found."}), 400
        if not nse_open():
            return jsonify({"error": "NSE is closed. Paper stock trades work 09:15-15:30, Monday to Friday."}), 409
        try:
            px = stock_scan.live_price(sym + ".NS")
        except Exception as e:  # noqa
            log.warning("buy %s: %s", sym, e)
            return jsonify({"error": "Couldn't get the price. Try again in a minute."}), 502
        msg, err = PAPER.buy_stock(sym, names.get(sym, sym), qty, px)
        if err:
            return jsonify({"error": err}), 409
        tg_text(msg)
        return jsonify({"ok": True, "msg": re.sub("<[^>]+>", "", html.unescape(msg))})

    @app.route("/api/paper/stock/sell", methods=["POST"])
    def paper_stock_sell():
        if not ok():
            return jsonify({"error": "login"}), 401
        body = button_body()
        sid = (body or {}).get("id")
        if not body or not PAPER or not isinstance(sid, str):
            return jsonify({"error": "bad request"}), 400
        x = next((y for y in PAPER.stocks if y["id"] == sid and y["open"]), None)
        if not x:
            return jsonify({"error": "Already sold."}), 409
        if not nse_open():
            return jsonify({"error": "NSE is closed. Paper stock trades work 09:15-15:30, Monday to Friday."}), 409
        try:
            px = stock_scan.live_price(x["sym"] + ".NS")
        except Exception as e:  # noqa
            log.warning("sell %s: %s", x["sym"], e)
            return jsonify({"error": "Couldn't get the price. Try again in a minute."}), 502
        msg = PAPER.sell_stock(sid, px)
        if not msg:
            return jsonify({"error": "Already sold."}), 409
        tg_text(msg)
        return jsonify({"ok": True, "msg": re.sub("<[^>]+>", "", html.unescape(msg))})

    @app.route("/api/paper/sell", methods=["POST"])
    def paper_sell():
        if not ok():
            return jsonify({"error": "login"}), 401
        body = button_body()
        b = bot_by_pkey(str((body or {}).get("sym", "")))
        if not body or not b:
            return jsonify({"error": "bad request"}), 400
        tr = b.trade
        if not tr:
            return jsonify({"error": "This trade is already closed."}), 409
        b.sell_req = tr["t"]
        return jsonify({"ok": True, "msg": f"{b.name}: selling at the next price."})

    @app.route("/api/paper/option", methods=["POST"])
    def paper_option():
        """Buy CE / PE (paper) from the chart."""
        if not ok():
            return jsonify({"error": "login"}), 401
        body = button_body()
        b = BOTS.get(str((body or {}).get("sym", "")))
        side = (body or {}).get("side")
        if not body or not b or side not in ("CE", "PE"):
            return jsonify({"error": "bad request"}), 400
        attach_s2(b)
        msg, err = b.man.buy(side)
        if err:
            return jsonify({"error": err}), 409
        return jsonify({"ok": True, "msg": html.unescape(re.sub(r"<[^>]+>", "", msg))})

    @app.route("/api/options/close", methods=["POST"])
    def options_close():
        if not ok():
            return jsonify({"error": "login"}), 401
        body = button_body()
        if not body or not OPTIONS or not isinstance(body.get("id"), str):
            return jsonify({"error": "bad request"}), 400
        try:
            msg = OPTIONS.manual(body["id"], lambda sym: stock_scan.live_price(sym + ".NS"))
        except Exception as e:  # noqa
            log.warning("option close: %s", e)
            return jsonify({"error": "Couldn't get the stock price. Try again in a minute."}), 502
        if not msg:
            return jsonify({"error": "This idea is already closed."}), 409
        tg_text(msg)
        return jsonify({"ok": True, "msg": re.sub("<[^>]+>", "", msg)})

    @app.route("/api/options")
    def options_api():
        if not ok():
            return jsonify({"error": "login"}), 401
        return send(OPTIONS.view() if OPTIONS else {"on": False})

    @app.route("/api/stocks")
    def stocks_api():
        if not ok():
            return jsonify({"error": "login"}), 401
        return send(dict(STOCKS.table(), on=True) if STOCKS else {"on": False})

    @app.route("/api/stocks/search")
    def stocks_search():
        if not ok():
            return jsonify({"error": "login"}), 401
        found = STOCKS.search(request.args.get("q", "")) if STOCKS else []
        return send({"found": [{"sym": s, "name": n} for s, n in found]})

    @app.route("/api/stock")
    def stock_api():
        if not ok():
            return jsonify({"error": "login"}), 401
        sym = request.args.get("sym", "").upper()
        try:
            r = STOCKS.info(sym) if STOCKS else None
        except Exception as e:  # noqa
            log.warning("stock %s: %s", sym, e)
            return jsonify({"error": "Couldn't load prices. Try again in a few minutes."}), 502
        return send(STOCKS.public(sym, r)) if r else (jsonify({"error": "No NSE share found."}), 404)

    def lt_held():
        if not PAPER:
            return {}
        with PAPER.lock:
            return {x["sym"]: x for x in PAPER.stocks if x["open"]}

    @app.route("/api/longterm")
    def longterm_api():
        """Long term menu: every scanned stock with results + EMAs, best first, and the paper holdings."""
        if not ok():
            return jsonify({"error": "login"}), 401
        if not (STOCKS and FUND):
            return send({"on": False})
        rows = STOCKS.state["rows"]
        out = [fundamentals.view(s, r["name"], r, FUND.get(s, fetch_now=False)) for s, r in rows.items()]
        out = [dict(v, fund=None, q=(v["fund"] or {}).get("quarters", [])[-5:], roe=(v["fund"] or {}).get("roe"),
                    q_yoy=(v["fund"] or {}).get("q_yoy"), q_basis=(v["fund"] or {}).get("q_basis"), defence=rows[v["sym"]]["defence"]) for v in out]
        out.sort(key=lambda v: -v["rank"])
        held = []
        for s, x in lt_held().items():
            r = rows.get(s)
            if r is None:
                try:
                    r = STOCKS.info(s)
                except Exception:  # noqa
                    r = None
            v = fundamentals.view(s, (r or {}).get("name", s), r or {}, FUND.get(s, fetch_now=False))
            held.append({"sym": s, "qty": x["qty"], "px_in": x["px_in"], "verdict": v["verdict"], "cls": v["cls"],
                         "zone": v["zone"], "fscore": v["fscore"], "fmax": v["fmax"], "price": v["price"]})
        return send({"on": True, "date": STOCKS.state["date"], "rows": out, "held": held, "note": fundamentals.NOTE,
                     **FUND.status(list(rows))})

    @app.route("/api/longterm/stock")
    def longterm_stock():
        """One stock: results (fetched now if missing), EMAs, 52-week range, checks and verdict."""
        if not ok():
            return jsonify({"error": "login"}), 401
        sym = request.args.get("sym", "").upper()
        if not (STOCKS and FUND):
            return jsonify({"error": "The stock scanner is off (STOCK_SCAN=0)."}), 404
        try:
            r = STOCKS.info(sym)
        except Exception as e:  # noqa
            log.warning("stock %s: %s", sym, e)
            return jsonify({"error": "Couldn't load prices. Try again in a few minutes."}), 502
        if not r:
            return jsonify({"error": "No NSE share found."}), 404
        if r.get("e50") is None and r.get("e200") is None:        # saved by an older scan: check it now for the EMAs
            try:
                r = STOCKS.cached(("info", sym), lambda: STOCKS.check_now(sym))
            except Exception:  # noqa
                pass
        return send(dict(fundamentals.view(sym, r["name"], r, FUND.get(sym)), held=sym in lt_held(), note=fundamentals.NOTE))

    @app.route("/api/ipo")
    def ipo_api():
        if not ok():
            return jsonify({"error": "login"}), 401
        return send(dict(IPOS.view(now_ist()), on=True) if IPOS else {"on": False})

    @app.route("/stock.png")
    def stock_png():
        if not ok():
            return redirect("/login")
        try:
            data = STOCKS.chart(request.args.get("sym", "").upper()) if STOCKS else None
        except Exception as e:  # noqa
            log.warning("stock chart: %s", e)
            return Response(status=502)
        return Response(data, mimetype="image/png") if data else Response(status=404)

    @app.route("/chart.png")
    def png():
        if not ok():
            return redirect("/login")
        b = pick()
        with b.lock:
            data = b.png
        return Response(data or b"", mimetype="image/png")

    app.permanent_session_lifetime = dt.timedelta(days=30)
    threading.Thread(target=lambda: app.run(host="0.0.0.0", port=CFG["WEB_PORT"], threaded=True,
                                            use_reloader=False), daemon=True).start()
    log.info("Dashboard on http://0.0.0.0:%d", CFG["WEB_PORT"])
    files = CFG["HTTPS_PORT"] and https_files()
    if files:
        threading.Thread(target=lambda: app.run(host="0.0.0.0", port=CFG["HTTPS_PORT"], threaded=True, use_reloader=False,
                                                ssl_context=files), daemon=True).start()
        log.info("Desktop app port: https://0.0.0.0:%d  certificate fingerprint %s", CFG["HTTPS_PORT"], https_fingerprint(files[0]))
    return app


# ============================================================ main
if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    load_limits()                                    # day limits saved from the dashboard
    load_sl_lock()
    if "--fingerprint" in sys.argv:                  # for the desktop app's first connection
        print("Desktop app certificate fingerprint (SHA-256):\n" + https_fingerprint((https_files() or [None])[0]))
        sys.exit(0)
    if "--test" in sys.argv:
        CFG["SYMBOLS"] = ["NIFTY"]
        run_demo_all(candles=300, notify_last=0)
        b = BOTS["NIFTY"]
        tg_photo(b.png, "✅ <b>Test from NIFTY bot</b> (fake data)\n" + b.status_msg())
    elif "--demo" in sys.argv:
        if CFG["OPT_SCAN"]:
            OPTIONS = make_options()
        if CFG["STOCK_SCAN"]:                        # last saved scan and live search, no new scan
            STOCKS = stock_scan.StockScanner(CFG["DATA_DIR"], CFG["DEFENCE_EXTRA"])
            FUND = fundamentals.FundStore(CFG["DATA_DIR"])
        if CFG["IPO"]:                               # last saved IPO data, no fetching
            IPOS = ipo.IPOStore(CFG["DATA_DIR"], None)
        run_demo_all()
        with open(os.path.join(CFG["DATA_DIR"], "chart.png"), "wb") as f:
            f.write(BOTS["NIFTY"].png)
        for nm, b in BOTS.items():
            print(nm, "trades:", [(t["side"], t["why"], round(t.get("pts") or 0, 1)) for t in b.trades][-4:])
        if CFG["DASH_PASS"]:
            start_web()
            print(f"Dashboard: http://localhost:{CFG['WEB_PORT']}  (Ctrl+C to stop)")
            while True:
                time.sleep(60)
    else:
        if CFG["PAPER"]:
            PAPER = Paper(os.path.join(CFG["DATA_DIR"], "paper.json"))
        if CFG["STOCK_SCAN"]:
            STOCKS = stock_scan.StockScanner(CFG["DATA_DIR"], CFG["DEFENCE_EXTRA"])
            FUND = fundamentals.FundStore(CFG["DATA_DIR"])
            threading.Thread(target=FUND.loop, args=(lambda: sorted(STOCKS.state["rows"]), now_ist), daemon=True).start()
        if CFG["IPO"]:
            IPOS = ipo.IPOStore(CFG["DATA_DIR"], NSE())
            threading.Thread(target=IPOS.loop, args=(now_ist, tg_text), daemon=True).start()
        if CFG["LIVE_BROKER"]:
            LIVE = broker.LiveDesk(CFG, CFG["DATA_DIR"], tg_text)
            if LIVE.state["on"]:
                tg_text(f"🔴 Bot started with LIVE TRADING ON ({'auto' if LIVE.state['auto'] else 'manual'}) via {LIVE.broker.name}. "
                        f"Real money strategies: {', '.join(f'S{n}' for n in LIVE.strats()) or 'none'}")
        if CFG["OPT_SCAN"]:
            OPTIONS = make_options()
            OPTIONS.nse = NSE()
            OPTIONS.news = lambda sym, name: stock_news(OPTIONS.nse, sym, name)
        for nm in CFG["SYMBOLS"]:
            if nm in INSTRUMENTS:
                BOTS[nm] = Bot(nm)
                BOTS[nm].paper = PAPER
                attach_s2(BOTS[nm])
        start_web()
        try:
            Feed(BOTS).run()
        except KeyboardInterrupt:
            print("Stopped.")
