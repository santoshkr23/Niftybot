# Niftybot — option buying bot for NIFTY, BANKNIFTY, FINNIFTY, SENSEX, MCX crude oil and MCX gold

Server version of the "CE/PE Option Buying Helper v14" TradingView indicator. It reads live prices
(NSE every second; SENSEX from Yahoo every 2 s, `SENSEX_SECONDS`; option chains, futures VWAP and SENSEX run on
their own threads, so a slow NSE or Yahoo reply never delays the price loop; crude oil = WTI × USD/INR from Yahoo every 5 s,
in MCX hours 09:00–23:30/23:55), builds 5-minute candles, sends Telegram alerts with
a chart picture and shows a TradingView-style web dashboard.

## Pre-market report (09:00), ITM strikes, day limits on the dashboard

- **09:00 report** (`PREMARKET=1`, `PREMARKET_TIME`, `PREMARKET_SYMBOLS`; `/premarket` any time): for each index a daily
  chart picture (last 30 days, EMA 20/50, RSI 14, pivot R2/R1/Pivot/S1/S2 with arrows), the outlook (daily trend + RSI +
  news mood + overnight global cues: S&P / Nasdaq futures, Nikkei, Hang Seng) and "if it crosses" levels: above R1 next
  R2 / 20-day high, below S1 next S2 / 20-day low. Then the global prices and the headlines. A rough read, not a forecast.
- **ITM strikes**: options are bought `ITM_STEPS` strikes in the money (1 = one strike: CE below spot, PE above), also for
  live orders. Paper estimates use `ITM_DELTA`. Option selling (Strategy 8) stays ATM.
- **Lots**: `LOTS=3` and `LOTS_BY` 3 for every symbol (paper and alerts). Live orders use the **Lots per index** box on the Live page (0 = no real money on that index; fewer lots if the account is short), or `LIVE_LOTS_NIFTY=2`-style lines / `LIVE_LOTS` until it is set there.
- **Paused symbols**: `PAUSE_SYMBOLS=FINNIFTY:2026-12-17,SENSEX:2026-12-17` = no new trades on them until that date.
- **Day limits**: Rs 10,000 loss or Rs 10,000 profit (all symbols together, MCX included) = no new trades that day.
  Change them in the dashboard (Intraday tab, *Day limits*); saved in `limits.json`, which wins over `nifty-bot.env`.
- **Strategy 9: scalping (paper only)** on 1-minute candles built from live prices (NIFTY, BANKNIFTY). Entry when all
  agree on a finished 1-min candle: EMA 9 crossed EMA 21 in the last 3 candles, MACD histogram on the same side, RSI 14
  in 50-75 (PE 25-50), the line through the last 15 closes sloping the same way, a green close above the previous high
  (PE: red below the low), and the 5-min bias not against it. Stop = that signal candle's low (PE: high) and it never
  moves. No fixed target: once a candle's low is at least 0.03% above the entry (`S9_BOOK_MIN_PCT`, about 8 NIFTY points,
  so the option profit covers costs), a break of the previous candle's low books the profit (PE: the high). No scalps in a
  choppy market: 5-min ADX below 18 (`S9_MIN_ADX`) or a MACD histogram under 0.002% of price (`S9_MIN_HIST_PCT`). Up to 8 a day,
  3 minutes apart. Not backtested (no free 1-minute history): it builds its own paper record. `S9_ALERTS=1` = Telegram.
- **Dashboard**: tabs (Chart, Intraday, Long term, IPO; `#paper` etc. in the address), 1s and 1m candles built from
  live prices, refresh every second, price flashes green / red, pop-ups when a paper trade opens or closes.

## Strategy 1: first break of the day high / day low (`DH_RULE=1`)
- After 10:00, only the **first** candle that goes above the day's high counts. **No entry on that candle** (it can be a fake break).
- On the next candle (`DH_BARS=1`): **BUY CE** when price goes above that breaking candle's high, and only if the
  **15-min MACD is above its signal line** (it has crossed up; `DH_MACD=1`).
- Stop-loss = low of the breaking candle. Skipped if 1 lot would risk more than `DH_MAX_RISK`. One trade only.
- PE is the mirror (first break of the day low, 15-min MACD below its signal). After a winning exit a later new break may
  give a fresh entry. Volume is checked only where the feed has volume (index candles have none).

## Strategy 3: MCX range break (`STRATEGY3=1`, crude and gold, paper only)
- Strategy 1 and 2 don't trade crude or gold (`S1_SKIP`, `S2_SKIP`). Strategy 3 does.
- The **16:00-18:30 range** (before the US session) is marked; Telegram sends it at 18:30 with both trigger prices.
- The **first time price crosses it** between 18:30 and 22:00: BUY CE above the range high (PE below the low), at that
  price, inside the candle. SL = other side of the range, target 1.5 × risk (`S3_RR`), the ₹ steps trail too. One try a day.
- Dashboard: row **S3 MCX range**, and a 📙 Strategy 3 ON/OFF button in the Paper panel. Chart markers say "S3".
- 60-day test: +₹62,973 (crude +₹24,405, gold +₹38,568), 94 trades, 72% won. It can lose on news spikes: on 4 Dec gold
  broke down first at 18:30 and then jumped up at 19:00 (US data), so that day was a loss.

## Strategy 1: box cross (`BOX_RULE=1`)
- When the last 2 hours of 5-min candles (`BOX_BARS=24`, same day) sit in a tight box (no taller than `BOX_MAX` (8) × the
  average candle before it), the bot waits at the box edges: **BUY CE the moment price crosses the box high** (PE: the low),
  during the candle, not after it closes. SL = other side of the box, target `BOX_RR` (2) × risk; the ₹ steps trail too.
- Dashboard row **S1 box** shows the box and both trigger prices. Off for crude (`BOX_SKIP=CRUDEOIL`, it lost there).
- 60-day test: Strategy 1 +₹50,944 without it, +₹95,062 with it (box trades +₹70,205 over 466 trades, 56% won).

## Day target and loss stop
- `DAY_TARGET_RS=5000`: once today's closed result across all symbols reaches ₹5,000, no new trades today (keep the profit).
- `MAX_LOSS_RS_DAY=5000`: same after ₹5,000 lost. Open trades keep their SL / target / trail either way, so a day can end
  below -₹5,000 when several symbols are in trades at once (worst day in the 60-day test with these lots: -₹25k).
- After either stop, setups still go to Telegram as **info only** ("NOT taken: ...") - no trade, no paper trade (`STOP_ALERTS=1`).
- **Lots per symbol** (`LOTS_BY`): NIFTY 3; BANKNIFTY, FINNIFTY, SENSEX 1 (more volatile); crude 1; gold 2. Risk limits and the ₹ trail steps stay per 1 lot.
- 60-day test, 1 lot: about ₹3,000 a day on average with both; ~29 of 67 days were losing days.

## Strategy 1 targets = resistance (`S1_EXIT=res`)
- The target is the next **resistance** at least 1 × the risk away: 15-min and 1-hr swing highs, yesterday's high and the
  high of 2 days ago (PE: the supports / lows). The dashboard shows them in **S1 targets above**.
- Price **halts** there (touches it, the candle closes back below): **profit booked**, whole trade.
- Price **breaks** it (closes above): the trade stays open with a **tight stop** (under the last 2 candles) and the next
  level becomes the target. The stop keeps trailing (₹ steps and candle trail) all the way.
- After a booking: **no new trade on that side** until a candle closes above the booked level. Then the next candle may
  re-enter above that candle's high with a **smaller size** (`RE_LOT_PCT=50` % of `LOTS`, at least 1 lot), so the booked
  profit is not given back. `S1_EXIT=off` goes back to the exits below.

## Exits for Strategy 2 and manual trades (`EXIT_MODE=trail`)
- No fixed target: the 1:2 level is shown, but the trade is not closed there. The stop trails by the ₹ steps of `TRAIL_STEPS`.
- Optional candle trail (`TRAIL_START_R=1`, off by default = 99): once the trade has moved 1 × its risk, the stop trails
  under the lowest low of the last 3 candles (CE; over the highest high for PE). Off because it cut winners in the 60-day test.
- Optional stretch lock (`STRETCH_ATR=3`, off by default = 99): when price runs that far past VWAP, the stop locks 90% of the profit.
- **Resistance of the last 2 days** (`BOOK_LEVELS=1`): a CE books 100% at the high of 2 days ago (where the earlier fall
  started) if it is above the entry; when price passes yesterday's high it does not sell, the stop just trails under the last
  2 candles. PE uses the lows. After a winning exit a fresh entry may come again.
- The ₹ steps of `TRAIL_STEPS` still apply; the tightest stop wins. `EXIT_MODE=target` brings back the old exit at 1:2.

## Buy from the chart (paper)
**Buy CE / Buy PE** in the chart header opens a paper trade in the ATM option at the latest price. Stop-loss 1.5 ATR away, then it
trails like the strategies. It is filed as "Manual (chart)", one per symbol at a time; sell it from the Paper panel.

## Strategy 2 (paper only, `STRATEGY2=1`; skips crude by default, `S2_SKIP=CRUDEOIL`)
A second set of rules on the **15-minute chart**, run next to Strategy 1 (the rules below) on the same prices. Its Telegram messages
start with **📗 STRATEGY 2**; Strategy 1's with **📘 STRATEGY 1**. It never places live orders.
- **Pullback trigger (CE):** price above a rising 20 EMA and session VWAP, then a red pullback candle that holds above VWAP. Entry when
  price breaks that candle's high; stop-loss = its low.
- **MACD trigger (CE):** MACD crosses above its signal line, the next candle holds the cross, and entry comes in the candle after that
  when price breaks the holding candle's high; stop-loss = the low of those two candles.
- PE is the mirror. Target = 2 × the risk, then the trailing stop-loss. A trigger counts only during the next 15-minute candle.
- Skipped when the stop is under 0.5 ATR(15m), the target over 3 ATR, the ATM option's IV above `S2_MAX_IV` or its bid-ask spread
  above `S2_MAX_SPREAD_PCT`% (IV and spread only where NSE's option chain gives them), outside entry hours, while paused, after the
  daily stop or after 2 losing Strategy 2 trades on that symbol.
- The Paper panel and `/paper` show results **by strategy**.

## Signals
BUY CE / BUY PE on 5-min candle close, 10:00–15:00 only, when:
- **BIAS +5 or more out of 6 for CE, -5 or less for PE** (`BIAS_THR`): previous close, VWAP, EMA 9/21, opening range,
  RSI 14 (above 50 / below 45) and 15-minute trend
- Shown on the dashboard only, never used for BUY or EXIT: PCR, MACD histogram cross, +DI/-DI and Bollinger Bands
  (20, 2). Supertrend isn't a check
  (it's still an optional chart layer, off by default)
- **4-check ≥ +3/4** (trendline, VWAP, EMA 9/21, prev close)
- market not choppy or sideways, not against a clear trend, ADX ≥ 18, EMA 21 sloping the right way
- a trigger fires (breakout-retest, VWAP bounce, support bounce, trendline bounce or break-retest)
- the candle closes beyond the previous candle's high (for CE) or low (for PE)
- there is room to the next level, and the estimated risk is ≤ `MAX_RISK`

**Trendline breakout** (`TL_BREAK_ENTRY=1`): BUY on the candle that breaks the trendline, or up to 2 candles later if price
dips back and closes beyond the line again. It still needs the bias, 4-check, candle confirmation, EMA slope and risk limit,
and is skipped in a choppy market. ADX and the sideways filter are slow to react to a new breakout, so it skips them.
For room to target it checks only the previous-day high/low and major psychological levels. It won't enter more than
1.5 ATR from the line. The 2-losses-a-day limit still applies.

**Strategy 1 = first break only (`S1_FIRST_ONLY=1`, default):** S1 trades only the first break of the day high (CE) /
day low (PE) after 10:00, with the fake-break check: the breaking candle is never bought; the next candle must go past its
high (PE: low), and the 15-min MACD / EMA 9-21 filters still apply. **Box breaks (`S1_BOX=1`)** work the same way:
the 5-min candle that goes past the box is the signal candle and is never bought; the next candle buys when price goes
above its high (PE: below its low). No retest, trendline or re-entry trades.
At most 2 entries a day (`S1_MAX_DAY`), and none after an S1 stop-loss that day. Once in, the trade has no target, no
trailing stop, no profit booking and no bias-flip exit: only the stop-loss or the square-off at the end of the day
closes it. `S1_FIRST_ONLY=0` = the old S1 (all setups, trailing). Note: the first-break rule lost about Rs 78k in the
bot's 100-day backtest (with the old exits), so watch its paper results before any live use.

**Strategy 1 stop-loss (`S1_SL_TF=15`, `S1_SL_AT=mid`, default):** every S1 setup puts the stop halfway up the 15-minute
candle the breakout happens in, as far as it has formed (from its first 5-min candle up to the breakout candle):
(its high + its low) / 2. `S1_SL_AT=low` = at its low (PE: its high) instead. `S1_SL_PTS` adds points past it (default 0).
**Stop steps at Fibonacci pivots (`S1_FIB_STEPS=1`):** from yesterday's high, low and close: P = (H + L + C) / 3,
R1 = P + 0.382 x (H - L), R2 = P + 0.618 x, R3 = P + 1.0 x, then 1.382 / 1.618 / 2.0 (PE: S1, S2 ... below P).
When price reaches R1 the stop moves to the entry; at R2 to R1; at R3 to R2, and so on. Only levels past the entry count (if the entry is already above R1, the first level above it acts as R1).
The stop never moves back. If no level is left above the entry, the stop stays put. `S1_BREAKEVEN_R` (default 0) can
also move the stop to the entry at a multiple of the risk. `S1_SL_PTS=-1` = the old stops (box = the other side of the box, retest = 1 ATR
or more).

**Wait for a pause (`S1_PAUSE=1`, default):** a Strategy 1 signal is not bought at once. The bot waits up to 3 candles (15 min)
for a small-body candle (doji, body at most 30% of its range) that holds the move, then buys when a later candle closes above
that candle's high (CE; below its low for PE) within 2 candles (10 min). Stop-loss just past the pause candle (at least 0.3 ATR),
target 2R. A close back past the signal candle = fake breakout, no trade; no pause, or no move after it = no trade.
**Off by default since 8 Dec 2026** (they lost in the 100-day replay, Jul-Dec): the day-high / booked-level rule
(`DH_RULE=0`), the Retest trigger (`S1_RETEST=0`) and Strategy 1 on FINNIFTY (`S1_SKIP=CRUDEOIL,GOLD,FINNIFTY`).
Strategy 1 replay, 4 indices, 3 lots: old rules −₹3.03 lakh; pause rule −₹1.33 lakh; pause + these off −₹49.9k (FINNIFTY alone −₹43k).
Box breaks wait the same way (a close back inside the box = fake). `S1_PAUSE=0` buys on the signal candle as before.

**News decides the side (`S1_NEWS=1`, default, from 9 Dec 2026):** every 10 minutes the bot reads the market headlines
(the same feed and keywords as `/news`) and scores the mood.
- News bullish (mood +2 or more): every CE trigger is allowed, no PE.
- News bearish (mood −2 or less): every PE trigger is allowed, no CE.
- No clear news: only trendline triggers (bounce, break-retest, breakout), the Fibonacci pullback and box breaks.
  Support bounce, Resistance rejection and VWAP bounce are skipped (they lost −₹42k in the replay).
- Box breaks are skipped when the news is against them. A news feed that can't be read counts as "no clear news".

**Fibonacci (`S1_FIB=1`):** after today's swing (at least `FIB_MIN_ATR`=3 ATR) price pulls back into the 50-61.8% zone and
a candle closes back past 50% in the trend's colour. Stop goes past 61.8%. It still needs the other checks, so it is rare.

100-day replay (NIFTY, BANKNIFTY, SENSEX, 3 lots), "no clear news" rules on every day (old headlines can't be replayed):
+₹34,540, 99 trades, 54% wins (NIFTY +4.8k, BANKNIFTY +15.6k, SENSEX +14.1k), against −₹6,607 with every trigger.

Exits: stop-loss, target (2R), bias flip, 15:15 square-off. Max 2 losing trades a day per symbol; no same-side trade for
10 candles after a loss.

**Daily stop (all symbols together):** no new trade for the rest of the day after 10 losing trades or ₹15,000 lost
(`MAX_LOSSES_ALL`, `MAX_LOSS_RS_DAY`; paper results when paper trading is on). Telegram says so once. Open trades still exit normally.

**Trailing stop-loss** (`TRAIL=1`): when a trade's best profit reaches ₹2,000 the stop-loss moves to lock ₹500, ₹2,500 locks ₹750,
₹3,000 locks ₹1,200 and ₹4,000 locks ₹3,000. Above that, every extra ₹500 of profit locks ₹500 more (₹5,000 locks ₹4,000).
It never moves back. Profit is estimated as spot points × 0.5 delta × lot size, so the real option result can differ. The 2R target
still applies. Change the steps with `TRAIL_STEPS` and `TRAIL_ROUND`.

**Support/resistance:** swing highs and lows of the last 200 candles, previous-day high/low/close (PDH/PDL/PDC),
psychological round numbers (Psy, ★ = major) and the opening range.

## Pause / Start
**⏸ Pause calls** on the dashboard (or `/pause` in the owner's private chat with the bot) stops **new BUY calls**: index and
crude entries, paper trades, expiry alerts, stock setups and option ideas. Open trades still get their SL, target and exit alerts,
and status and news updates continue. **▶ Start calls** (or `/resume`) starts them again. Telegram tells everyone either way.
It stays paused after a restart. Only the first ID in `TELEGRAM_CHAT_ID` can use `/pause` and `/resume`.

## Telegram
- **Quiet mode (`TG_QUIET=1`, default):** Telegram gets only buy calls, exits (SL / target / close), trendline breaks,
  the expiry-day momentum alert and the good-IPO alert. No status updates, no news summary, no "stop moved" or "wait" messages
  (the stop still moves; the dashboard shows it). `TG_QUIET=0` brings the old updates back (then `STATUS_MODE` and `NEWS_MINUTES` apply).
- BUY CE / BUY PE / EXIT / WAIT (before 10 AM) / trendline broken — each with a chart picture
- **Only new messages:** the exact same message is never sent twice within `TG_REPEAT_MINUTES` (120). The status goes out
  only when the state is new: each state at most once a day (`STATUS_MODE=change`, at most every 15 min, never when closed);
  trendline alerts only for a new line; "don't enter before 10:00" once a day; trendline breaks at most every 30 min; news only with new headlines; the
  evening option message only when there's an idea; the paper summary once a day. BUY / EXIT / SL / target alerts are never held back.
- **Status update** (`STATUS_SYMBOLS`): ENTER / DON'T ENTER + reason, market type, bias, PCR, support/resistance, psychological levels
- **Expiry-day momentum alert** (after 12:30 on the index's expiry day): breaks the day's high or low with trend,
  and suggests the next out-of-the-money strike with its premium and the call/put OI walls.
  High risk: these options often expire worthless.

- **News & trend every 30 min** (`NEWS_MINUTES`): latest market and crude headlines (Google News, Economic Times,
  Moneycontrol) with a rough news mood from headline keywords. For each symbol it shows which side fits (BUY CE / BUY PE / wait),
  the strike to watch, and whether to enter now.
- **Commands** — type in your bot's chat: `/status`, `/news`, `/nifty`, `/banknifty`, `/finnifty`, `/sensex`, `/crude`,
  `/paper`, `/stocks`, `/defence`, `/stock HAL`,
  `/options`, `/optresults`, `/help`.
  The bot answers only the chat IDs in `TELEGRAM_CHAT_ID`.
- **Share with others:** put several IDs in `TELEGRAM_CHAT_ID`, comma-separated, or add the bot to a Telegram group
  and add the group's ID (type `/id` in the group to see it).

## Live trading with Zerodha or Dhan: REAL MONEY (off by default)
**Read all of this before switching it on. Start with 1 lot. Not advice. You are responsible for every order.**

1. Put `LIVE_BROKER=dhan` (with `DHAN_CLIENT_ID`, `DHAN_ACCESS_TOKEN`) or `LIVE_BROKER=zerodha` (with `KITE_API_KEY`,
   `KITE_API_SECRET`) in `nifty-bot.env` and restart. Zerodha: set the app's redirect URL to `http://YOUR_SERVER:8080/kite/callback`
   and press **Log in to Zerodha** in the dashboard every morning (the login ends at about 06:00).
2. Many brokers now only accept API orders from a **registered static IP**: register your VPS's IP with the broker.
   Dhan also needs the **Data APIs** subscription (the bot reads the option price before each order). Its token lasts 24 hours: the bot
   renews it by itself while it runs (kept in `dhan_token.json`), takes no new live trade with a token that ends before 15:30, and tells
   you on Telegram when you must create a new one.
3. Open the dashboard's **🔴 Live** page. **Which strategies use real money:** S2 and S6 at first; switch each one ON or OFF there (you type `LIVE`).
   Each strategy also has ON / OFF for each index, for real orders only. The top row is the whole index (0 lots = off).
   S3 (crude, gold) and S8 (sells options) are always paper only. One live position per index at a time: if S2 holds NIFTY, an S6 NIFTY signal
   is skipped. A strategy switched off on the Intraday page gives no signals, so it doesn't trade live either.
   **Turn LIVE on** (you type `LIVE`). Each BUY call then shows **Place LIVE order** for
   `LIVE_CONFIRM_SECONDS`. **Auto live on** (you type `AUTO`) places every BUY call by itself.
4. Orders: index options only (NIFTY, BANKNIFTY, FINNIFTY, SENSEX), nearest expiry (the next one after 13:00 on expiry day),
   strike nearest the price, `LIVE_LOTS` lots, intraday product, LIMIT price `LIVE_SLIP_PCT`% past the latest price. Not filled
   in `LIVE_FILL_SECONDS` = cancelled. MCX crude stays paper-only until `LIVE_MCX=1` (check its lot rules with your broker first).
5. Exits: whenever the bot exits (SL, target, trailing stop, bias flip, square-off, **Sell now**), it sells the live position too,
   with up to `LIVE_EXIT_TRIES` tries, then again every few seconds until it is sold or the market closes (also after a restart). Telegram
   says **LIVE EXIT NOT FILLED** meanwhile: check your broker app. If a reply from the broker gets lost, the bot looks the order up and
   checks what you really hold, so it never sells twice.
   **Backup stop-loss** (`LIVE_BACKUP_SL=1`): after each buy a stop-loss order waits at the broker, further away than the bot's own stop, in case
   the bot or the server goes down. The bot cancels it before it sells. It is a limit order: in a very fast fall it may not fill.
   Once the bot's stop has moved to the entry or past it (trailing, SL lock, breakeven), the backup stop follows it up, at most once a minute.
   Best sell from the dashboard. If you sell in the broker app, the bot notices, cancels the backup stop and takes the real sell price
   from the broker's trade book of that day, so the profit or loss shows and counts for the day limits.
6. Limits: `LIVE_MAX_TRADES_DAY`, `LIVE_MAX_LOSS_DAY`, `LIVE_MAX_ORDER_RS`, one position per index, nothing while calls are paused.
   Expiry-day alerts and stock option ideas never trade live.
7. Kill switches: **EXIT ALL LIVE** and **Turn LIVE off** in the dashboard, `/exitall` and `/liveoff` in your private Telegram chat.
8. P&L shown is before brokerage and taxes. Open real trades show their running profit. Closed one in the broker app and it still
   shows? Press **Closed in app**: the bot stops tracking it and looks up the sell price.

## Desktop app (Windows / Mac): `Niftybot-desktop`
A separate, private app with its own screens (Live, Paper, Broker keys, Settings). It uses this bot's API over an encrypted port:
- `HTTPS_PORT=8443` (default; `0` = off). The bot makes its own certificate (`https_cert.pem`) on first start and logs its
  fingerprint: `journalctl -u nifty-bot | grep -i fingerprint | tail -1`. Open the port: `ufw allow 8443/tcp` (and in your VPS
  company's firewall panel if it has one).
- Log in with `DASH_USER` / `DASH_PASS`. Each app login gets its own token (30 days, only its hash is kept in `app_tokens.json`).
- **Broker keys** screen: your Dhan client ID and access token are sent over the encrypted link, saved on the server in
  `dhan_keys.json` and used at once (no restart). Keys saved from the app win over `DHAN_CLIENT_ID` / `DHAN_ACCESS_TOKEN` in
  nifty-bot.env. Keys are never accepted on the plain http port.

## Paper trading (`PAPER=1`)
Every BUY signal automatically becomes a simulated trade. **The bot has no broker connection and never places real orders.**
- One open trade per symbol, with the same stop-loss, target and exits as the alerts. Skipped if there isn't enough cash.
- **LTP** results use real option premiums (NIFTY, BANKNIFTY, FINNIFTY). **EST** results are spot points × 0.5 delta, without time
  decay or IV changes. Crude oil and SENSEX are always EST, so real results can be worse.
- Includes **Zerodha's option charges** on every trade (`PAPER_CHARGES=zerodha`, rates from zerodha.com/charges, Dec 2026: ₹20 an order, STT 0.15% of the sell premium, exchange 0.03553% NSE / 0.0325% BSE / 0.0418% MCX, SEBI, stamp 0.003% of the buy, 18% GST). EST trades guess the premium at `PAPER_EST_PREM_PCT` (0.6%) of spot for the charges. Earlier trades saved with the old flat cost are re-charged once. `PAPER_CHARGES=flat` = the old `PAPER_COST` a trade. Slippage: `PAPER_SLIP`. If price jumps past the stop, the worse price is used.
- **Auto paper trading** (Paper panel): **Stop auto paper trades** keeps the BUY / EXIT alerts but opens no paper trade;
  **Start auto paper trades** turns it back on. The Paper panel also has the **Pause calls / Start calls** button.
- **Stocks by hand:** open any NSE share in the Stocks tab, enter a quantity and press **Paper buy**. It fills at the latest Yahoo
  price (can be a few minutes late), only 09:15-15:30 Mon-Fri, with `PAPER_STOCK_COST_PCT` charges on buy and sell (default 0.12%).
  Holdings, open and sold P&L show in the Paper panel with a **Sell** button. It uses the same paper cash.
- **Sell now** on an open trade in the dashboard's Paper panel sells it at the next live price (it frees the bot for new calls).
- See results with `/paper`, in the dashboard's Paper panel (by setup and by symbol, with CSV download), and in a summary after each close.
  **Trade history** at the top of the page opens on today: result, best and worst trade, running profit line, and every trade in plain words (tap one for why it was bought and closed). Filter by won / lost / index / strategy, step through days with the arrows, or pick dates.
- Saved in `paper.json`. After a restart, open trades continue and missed candles are checked.
  Each open trade is saved with its own exit rules (S1 stop-only with its Fibonacci steps, Groww close-only stop, S9 booking
  level ...), and the daily entry limits still count trades made before the restart. Live positions keep them too.
  To add money and keep the trades: `PAPER_TOPUP=100000 2026-12-11` (amount, then any label) and restart; it is added once. A new label adds again.
  To start again: change `PAPER_RESET` to any new label and restart. The old file is kept as `paper.json.old-LABEL` and the account starts with `PAPER_CAPITAL`. The account was reset on 5 Dec 2026 for the new strategy.

## Dashboard menus: Intraday and Long term
- **Intraday** (indices and MCX options): chart, Strategy 1, 2 and 3, paper option trades. Every trade closes the same day. The strategies never trade stocks.
- **Long term** (stocks): suggested long-term stocks, your paper stock portfolio with a verdict for each holding, and search for any NSE share.
  - Prices and EMAs update every trading day after 16:15 (the stock scan). Company results are fetched again every day after 17:00
    (about 3 minutes, in the background, saved in `fundamentals.json`). Every NIFTY 200 + defence stock gets:
    quarterly sales and profit, latest quarter vs the same quarter last year, return on equity, debt / equity, 3-year profit and sales growth, P/E.
  - Plus the chart: 50, 100 and 200-day EMA, 52-week high and low.
  - Verdict: **Good long-term candidate** (at least 70% of the results checks pass and price is above the 200-day EMA),
    **Good company, weak chart: wait**, or **Weak results**. The buy zone says whether price is near the 50 / 100-day EMA or stretched.
  - Pass marks are at the top of `fundamentals.py`. Yahoo's results can be late or missing (shown as "results data old"). Ideas to research, not advice.

## IPO panel (`IPO=1`)
- Open IPOs from NSE with live subscription per category (QIB, NII, retail), price band, lot, size, fresh issue or offer for sale, RHP link. Updated every 15 minutes in market hours.
- History: every mainboard IPO listed since 2019 (NSE issue price and final subscription, Yahoo prices): listing-day gain, return after 1 year, return till now. Saved in `ipo.json`; the first build takes about 45 minutes in the background, then only new listings are added (once a day after 17:30).
- Verdict, worked out with fixed rules (no AI): before the last day it says "wait" (institutions bid on the last day); after that it compares the IPO with past IPOs in the same QIB band.
  From 2019-2026: QIB over 75x listed up 96% of the time (median +35%); QIB 1-5x listed up only 40% (median -3%).
- Flags: SME IPO, offer for sale only, very large issue. Ideas to research, not advice.
- **GMP** (grey market premium, unofficial) from ipowatch.in, checked every 15 minutes (07:00-23:00). Shown on each open IPO with
  the listing estimate (upper price + GMP). Not part of the verdict; a warning shows when GMP and QIB demand disagree.
- **Telegram alert:** one message per IPO, only when it is good on both counts: verdict "Apply" after 3:30 PM on the last day and
  GMP at least `IPO_ALERT_GMP_PCT` (15%) of the price. SME IPOs are skipped unless `IPO_ALERT_SME=1`. Nothing else about IPOs is sent.

## Long-term stock screener (`STOCK_SCAN=1`)
Checks finished **daily** candles for every NIFTY 200 stock, the NIFTY India Defence index and `DEFENCE_EXTRA`. The two index lists
come from NSE and update on their own. Extra stocks can be added, but no list is guaranteed to cover every defence company.
- **Patterns:** 52-week high, flat base, cup, double bottom, ascending triangle and falling trendline breakouts, at most
  5 sessions old and at most 8% above the breakout level.
- **Trend score (needs 4/6):** above the 200-day average, 50-day above 200-day, 200-day rising, within 25% of the 52-week high,
  stronger than NIFTY over 6 months, high volume.
- **Telegram:** new setups after 16:15 on trading days (🛡 = defence). Commands: `/stocks`, `/defence`, `/stock HAL` (with chart).
- **Search any NSE share** (about 2,600) by symbol or company name: in the dashboard's Stocks panel, or in Telegram with
  `/stock HAL` or `/stock tata motors`. Shares outside the scan are checked when you open them, and aren't included in alerts.
- **Dashboard filters** for the scanned stocks: group (NIFTY 200 / defence), pattern, trend score, fresh breakouts only, and sorting.
- Stocks with less than about 1 year of price history can't be scored. `/defence` lists the defence stocks it couldn't scan.
- It only reads charts. It doesn't check results, debt, valuation or news, and it isn't investment advice.

## Stock option ideas: paper test (`OPT_SCAN=1`)
**These rules lost money in the backtest. Use them for paper testing only. They are not investment advice.** No orders are placed.

Each evening the bot checks every NSE F&O stock, using finished daily candles and NSE's end-of-day F&O file. All of these must agree:
- **50-day average:** price above it and the average rising (CE), or below and falling (PE)
- **Daily MACD (12/26/9):** a fresh cross in the last 3 sessions, still getting stronger
- **Volume:** at least 1.5 × the 20-day average, on a green candle (CE) or red candle (PE)

An idea is skipped if results are due within 16 days (from NSE's calendar, which only has dates already announced), if recent
headlines clearly point the other way (a rough keyword check), if the option isn't traded enough (100 contracts traded and
100 lots of open interest), or if the estimated loss on 1 lot at the stop-loss is above `OPT_MAX_RISK`.

- **Option:** nearest liquid strike, in the first monthly expiry at least 20 days away
- **Entry (next trading day only):** the stock trades past the signal candle's high (CE) or low (PE). Skip it if the stock opens more than 0.5 ATR past that price.
- **Exit:** stop-loss 1.5 ATR, target 3 ATR (2R), both on the **stock price**, or after 10 sessions. Option prices at those levels are
  estimates (Black-Scholes with the closing IV, about 3 days after entry). A gap can lose more than shown, up to the full premium.
- **Telegram:** evening alert after 19:30, `/options` and `/optresults`. Every alerted idea is followed as 1 lot (dashboard: **Sell now** /
  **Cancel**). Results are updated
  daily and estimated with time decay, spread and charges, but with unchanged IV. They are separate from `/paper`.

**Backtest:** 223 of today's Nifty 200 and defence stocks (not exactly the F&O list), about 5 years to 30 Nov 2026. It used modelled option
prices (20-day volatility × 1.15), because past premiums weren't used. News, results dates, liquidity and `OPT_MAX_RISK` weren't included.

| | Trades | Won | Average option result |
|---|---|---|---|
| Random entries | 4,856 | 31% | -6.7% |
| These rules, CE | 1,470 | 34% | -1.3% |
| These rules, PE (off by default, `OPT_PE=1` to turn on) | 509 | 26% | -16.4% |

Stock options that expire in the money are settled in shares, which can need a lot of money. Exit well before expiry.

## Dashboard — `http://YOUR_SERVER_IP:8080`
- NIFTY / BANKNIFTY / FINNIFTY / SENSEX / CRUDEOIL switch and 5m / 15m / 1H switch (1H = about 6 months of history)
- Banner: ENTER / DON'T ENTER with the reason, market type and 4-check
- Table: every indicator, stop-loss, target, risk in ₹, support/resistance, psychology, expiry
- Chart: VWAP, EMA 9/21, Bollinger Bands, PDC/PDH/PDL, trendlines, S/R and BUY zones, BUY/EXIT labels, entry/SL/target lines, RSI
- Scanner: the other indices plus stocks
- Paper trading results
- Stock option ideas (paper test) with their results
- Stocks: search any NSE share, filter the scanned stocks, tap one for its chart
- **Phone:** works upright or sideways, with Chart / Details / Scanner / Stocks / Paper tabs at the bottom
- Each piece of information appears in one place only

## Install (Ubuntu VPS, as root)
```bash
cd /root && git clone https://github.com/santoshkr23/Niftybot.git nifty-bot
cd nifty-bot && bash install.sh
nano nifty-bot.env          # Telegram token, chat id, dashboard password
systemctl restart nifty-bot
journalctl -u nifty-bot -f  # live log
```
Update later: `cd /root/nifty-bot && git pull && systemctl restart nifty-bot`

Test with fake data: `venv/bin/python nifty_bot.py --test` (Telegram) or `DASH_PASS=x venv/bin/python nifty_bot.py --demo`.

## Notes
- NSE often blocks servers outside India. Use an India (Mumbai) server location.
- 5m and 15m history starts at about 60 days (Yahoo's limit) and grows as the bot saves candles.
- **Crude oil and gold:** by default price = WTI crude / COMEX gold (Yahoo, about 10 minutes late) × USD/INR, an estimate, so
  their signals come late and follow the US market. Gold uses the same broker feed as crude below (MCX GOLDM futures).
- **Crude oil:** by default price = WTI crude (NYMEX) × USD/INR, an estimate. MCX's own website blocks programs, so there's no free
  direct MCX feed. With `MCX_FROM_BROKER=1` and `LIVE_BROKER` set (live trading can stay off), the chart uses the **real MCX crude futures** price from
  your broker (front month; Dhan needs its Data API, Zerodha needs today's login). Older candles are scaled to the MCX level, so
  the chart doesn't jump. The table's **Price source** row says which is used. Without a broker, price = WTI crude (NYMEX) × USD/INR. It tracks MCX
  closely, but not to the rupee. No option premiums or PCR for crude. Check the real price in your broker app before trading.
- **MCX hours:** crude and gold take new trades only from 16:00 (`MCX_ENTRY_FROM`), until 23:00.
- **Gold:** price = COMEX gold (GC=F) × USD/INR ÷ 31.1035 × 10 × 1.06 (import duty), per 10 g: an estimate, a few % off MCX.
  Paper only (no live orders). Lot 10 = GOLDM 100 g (`GOLD_LOT`). In the 60-day test gold lost on the day-high rule and on
  Strategy 2, so both are off for gold by default (`DH_SKIP=GOLD`, `S2_SKIP=CRUDEOIL,GOLD`); Strategy 1's main signals run.
  Crude entries: 10:00–23:00, square-off 23:20.
- SENSEX has no PCR and uses TWAP instead of VWAP, because NSE doesn't publish BSE data.
- Lot sizes in `INSTRUMENTS` (NIFTY 65, BANKNIFTY 30, FINNIFTY 60, SENSEX 20) change from time to time. Verify them.
- The dashboard uses plain http. Put it behind https if you use a domain.
- These are mechanical signals on the underlying index. They are not financial advice. Paper-trade first.

## Auto update from GitHub (every 30 min)
`autopull.sh` pulls `main` and restarts the bot only when there is new code. Install once on the VPS:
```
chmod +x /root/nifty-bot/autopull.sh
(crontab -l 2>/dev/null; echo "*/30 * * * * /root/nifty-bot/autopull.sh") | crontab -
```
Log: `/root/nifty-bot-autopull.log`.

## Paper-only strategies 5-8 and the profit cap (9 Dec 2026)

None of these ever send a real order. Each has its own row in the Paper panel, so you can compare them.

| # | Rule | 100-day replay (NIFTY, BANKNIFTY, SENSEX, 3 lots) |
|---|---|---|
| 5 | RSI support: 15-min RSI ≤ 35 at support + green candle back above it (mirror for PE). The GOLDM method from your chart | −₹1.08 lakh (gold: −₹43k in 10 weeks) |
| 6 | Opening-range breakout (day-trader-skill repo): first 15 min; 5-min close above the high = CE, below the low = PE; stop at the middle but at most `S6_SL_PCT` (0.2 %) from the entry, 2R (result: older test, middle stop) | −₹2.81 lakh |
| 7 | 20-day level breakout (same repo): 5-min close above the 20-day closing high = CE, below the low = PE; 1.5 ATR stop, 2R | +₹3.9k |
| 8 | Option SELLING: every Strategy 1 trade copied as a sale of the opposite ATM option (BUY CE → SELL PE), same entry and exit | see below |

The repo only buys (long stocks). It has no option-selling rules; CE/PE is our translation.

**Profit cap `TP_RS_LOT=2500`:** every strategy closes a trade once it is up about ₹2,500 a lot (spot points × DELTA × lot).
Strategy 1 replay: +₹34,540 without the cap, +₹30,958 with it. `TP_RS_LOT=0` turns it off.

**Buying vs selling on the same signals** (option prices from Black-Scholes on the spot candles, no IV history, so treat as rough):

| | IV 12-14% (usual for these indices) | IV = what the market really moved (9-11%) |
|---|---|---|
| Strategy 1 | buy +₹25k, **sell +₹82k** | buy +₹47k, **sell +₹60k** |
| 9:20 short straddle, stop +25% | +₹6.2 lakh | −₹2.3 lakh |

Selling Strategy 1's signals beat buying in both cases. The straddle's result depends entirely on the IV assumption, so it
was not added. Selling needs margin: about ₹2 lakh a lot for NIFTY (`SELL_MARGIN_PCT=12`), far more than a buyer's premium,
and a sold option's loss has no cap.

### Strategy 3 (MCX crude and gold): confirmed entry

`S3_CONFIRM=1` (default): after the 16:00-18:30 range, a finished 15-min candle must close above the range high (PE:
below the low), be green (PE: red), with RSI(14) above 50 (PE: below), the MACD above its signal line (PE: below) and
the close above VWAP (PE: below). That candle is the signal: the bot buys when price goes above its high (PE: below its
low). The stop is the signal candle's low (PE: high), plus `S3_SL_PTS` extra points. Up to `S3_MAX_DAY=2` entries a
day; a re-entry after an exit needs a new signal candle. `S3_CONFIRM=0` = the old rule (enter on the cross, stop at the
other side of the range).

### Strategies 10-12: Groww ORB

From the Backtested by Groww video "Opening Range Breakout Strategy Backtested on Nifty" (ORB part 1: 1,668 NIFTY
sessions, Jan 2020 - Sep 2026, spot points before costs). The range is the high / low of the first 5 / 30 / 60 minutes
from 09:15. Signals are 1-minute closes (5-minute closes until live ticks arrive). The stop is the other side of the
range and needs a 1-minute close past it. No target: out at square-off. One trade a day each. Each is the
filtered setup the video picked for its range length:

| | Setup | Filter | Video result |
|---|---|---|---|
| S10 | 60-min breakout: first close past the range | range > 0.5 % of the open, entry before 12:00 | 648 trades, about 7,000 points |
| S11 | 30-min retest: break, close back inside, close past the same side again | range <= 0.5 %, entry within 60 min of the first break | about 6,487 points |
| S12 | 5-min reversal: break, back inside, close past the other side (trade that way) | entry before 12:00 | 599 trades, about 5,424 points |

Settings: `STRATEGY10/11/12`, `GROWW_SYMBOLS` (all four indexes), `GROWW_PCT` (0.5), `GROWW_NOON` (12:00), `GROWW_RETEST_MIN` (60).

**Blocks** (dashboard, Intraday page; saved in `pause.json`, they survive restarts): the **Strategies** list at the top
has an ON/OFF switch for each index under each strategy, for example S2 on NIFTY. The **All strategies** row stops a whole index. Both stop new paper and
real trades; open trades still exit, and trades you buy by hand are not blocked by a strategy block.

**Telegram:** settings changed on the dashboard are not sent to Telegram (`TG_SETTINGS=1` sends them). Live trading ON/OFF, API key
changes and trades are always sent.

**SL lock** (S10 and S11, not from the video; paper and real money): once a trade is up `SL_LOCK_AT` (Rs 2,500) a lot, its
stop moves past the entry to lock `SL_LOCK_KEEP` (Rs 250) a lot, and from then on a touch sells it. The amounts are
estimates (spot points x `DELTA` x lot size). Change them on the Paper or Live page (saved in `sl_lock.json`, which wins
over `nifty-bot.env`); 0 = off. The backup stop at the broker follows it. `SL_LOCK_STRATS=10,11` picks the strategies.

**Profit lock** (S10, S11 and S12, paper and real money): once the whole trade is above `PROFIT_LOCK` (Rs 10,000), its stop locks
that profit and a touch sells it. The lots are those of the real trade if there is one, else the paper lots. Same boxes, 0 = off.

**First stop of S10** (`S10_STOP=far`): the other side of its 60-minute range, as in the video; `mid` = the middle of the range.

