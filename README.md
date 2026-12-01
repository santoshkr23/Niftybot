# Niftybot — option buying bot for NIFTY, BANKNIFTY, FINNIFTY, SENSEX and MCX crude oil

Server version of the "CE/PE Option Buying Helper v14" TradingView indicator. It reads live prices
(NSE every second; SENSEX from Yahoo every 5 s; crude oil = WTI × USD/INR from Yahoo every 5 s,
in MCX hours 09:00–23:30/23:55), builds 5-minute candles, sends Telegram alerts with
a chart picture and shows a TradingView-style web dashboard.

## Signals (same rules as the Pine script)
BUY CE / BUY PE on 5-min candle close, 10:00–15:00 only, when:
- **BIAS ≥ +6/10** (prev close, VWAP, PCR, EMA 9/21, opening range, Supertrend, RSI, MACD, DMI, 15-min trend)
- **4-check ≥ +3/4** (trendline, VWAP, EMA 9/21, prev close)
- market not choppy or sideways, not against a clear trend, ADX ≥ 18, EMA 21 sloping the right way
- a trigger fires (breakout-retest, VWAP bounce, support bounce, trendline bounce or break-retest)
- the candle closes beyond the previous candle's high (for CE) or low (for PE)
- there is room to the next level, and the estimated risk is ≤ `MAX_RISK`

**Trendline breakout** (`TL_BREAK_ENTRY=1`): BUY on the candle that breaks the trendline, or up to 2 candles later if price
dips back and closes beyond the line again. It still needs the bias, 4-check, candle confirmation, EMA slope and risk limit,
and is skipped in a choppy market. ADX and the sideways filter are slow to react to a new breakout, so it checks +DI/-DI instead.
For room to target it checks only the previous-day high/low and major psychological levels. It won't enter more than
1.5 ATR from the line. The 2-losses-a-day limit still applies.

Exits: stop-loss, target (2R), bias flip, 15:15 square-off. Max 2 losing trades a day; no same-side trade for 10 candles after a loss.

**Support/resistance:** swing highs and lows of the last 200 candles, previous-day high/low/close (PDH/PDL/PDC),
psychological round numbers (Psy, ★ = major) and the opening range.

## Telegram
- BUY CE / BUY PE / EXIT / WAIT (before 10 AM) / trendline broken — each with a chart picture
- **3-minute update** (`STATUS_SYMBOLS`): ENTER / DON'T ENTER + reason, market type, bias, PCR, support/resistance, psychological levels
- **Expiry-day momentum alert** (after 12:30 on the index's expiry day): breaks the day's high or low with trend,
  and suggests the next out-of-the-money strike with its premium and the call/put OI walls.
  High risk: these options often expire worthless.

- **News & trend every 30 min** (`NEWS_MINUTES`): latest market and crude headlines (Google News, Economic Times,
  Moneycontrol) with a rough news mood from headline keywords. For each symbol it shows which side fits (BUY CE / BUY PE / wait),
  the strike to watch, and whether to enter now.
- **Commands** — type in your bot's chat: `/status`, `/news`, `/nifty`, `/banknifty`, `/finnifty`, `/sensex`, `/crude`,
  `/paper`, `/stocks`, `/defence`, `/stock HAL`, `/help`.
  The bot answers only the chat IDs in `TELEGRAM_CHAT_ID`.
- **Share with others:** put several IDs in `TELEGRAM_CHAT_ID`, comma-separated, or add the bot to a Telegram group
  and add the group's ID (type `/id` in the group to see it).

## Paper trading (`PAPER=1`)
Every BUY signal automatically becomes a simulated trade. **The bot has no broker connection and never places real orders.**
- One open trade per symbol, with the same stop-loss, target and exits as the alerts. Skipped if there isn't enough cash.
- **LTP** results use real option premiums (NIFTY, BANKNIFTY, FINNIFTY). **EST** results are spot points × 0.5 delta, without time
  decay or IV changes. Crude oil and SENSEX are always EST, so real results can be worse.
- Includes charges (`PAPER_COST`) and slippage (`PAPER_SLIP`). If price jumps past the stop, the worse price is used.
- See results with `/paper`, in the dashboard's Paper panel (by setup and by symbol, with CSV download), and in a summary after each close.
- Saved in `paper.json`. After a restart, open trades continue and missed candles are checked.
  To start again: stop the bot, rename `paper.json`, start the bot. `PAPER_CAPITAL` only applies to a new account.

## Long-term stock screener (`STOCK_SCAN=1`)
Checks finished **daily** candles for every NIFTY 200 stock, the NIFTY India Defence index and `DEFENCE_EXTRA`. The two index lists
come from NSE and update on their own. Extra stocks can be added, but no list is guaranteed to cover every defence company.
- **Patterns:** 52-week high, flat base, cup, double bottom, ascending triangle and falling trendline breakouts, at most
  5 sessions old and at most 8% above the breakout level.
- **Trend score (needs 4/6):** above the 200-day average, 50-day above 200-day, 200-day rising, within 25% of the 52-week high,
  stronger than NIFTY over 6 months, high volume.
- **Telegram:** new setups after 16:15 on trading days (🛡 = defence). Commands: `/stocks`, `/defence`, `/stock HAL` (with chart).
- Stocks with less than about 1 year of price history can't be scored. `/defence` lists the defence stocks it couldn't scan.
- It only reads charts. It doesn't check results, debt, valuation or news, and it isn't investment advice.

## Dashboard — `http://YOUR_SERVER_IP:8080`
- NIFTY / BANKNIFTY / FINNIFTY / SENSEX / CRUDEOIL switch and 5m / 15m / 1H switch (1H = about 6 months of history)
- Banner: ENTER / DON'T ENTER with the reason, market type and 4-check
- Table: every indicator, stop-loss, target, risk in ₹, support/resistance, psychology, expiry
- Chart: VWAP, EMA 9/21, PDC/PDH/PDL, trendlines, S/R and BUY zones, BUY/EXIT labels, entry/SL/target lines, RSI
- Scanner: the other indices plus stocks
- Paper trading results
- **Phone:** works upright or sideways, with Chart / Details / Scanner / Paper tabs at the bottom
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
- **Crude oil is approximate:** MCX has no free live feed, so price = WTI crude (NYMEX) × USD/INR. It tracks MCX
  closely, but not to the rupee. No option premiums or PCR for crude. Check the real price in your broker app before trading.
  Crude entries: 09:30–23:00, square-off 23:20.
- SENSEX has no PCR and uses TWAP instead of VWAP, because NSE doesn't publish BSE data.
- Lot sizes in `INSTRUMENTS` (NIFTY 65, BANKNIFTY 30, FINNIFTY 60, SENSEX 20) change from time to time. Verify them.
- The dashboard uses plain http. Put it behind https if you use a domain.
- These are mechanical signals on the underlying index. They are not financial advice. Paper-trade first.
