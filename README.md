# Niftybot — NIFTY option buying bot (server version)

Server version of the "CE/PE Option Buying Helper v14" TradingView indicator.
It reads NIFTY from NSE every second, builds 5-minute candles and sends Telegram alerts with a chart picture.

**Indicators:** VWAP, EMA 9/21, RSI 14, support/resistance (swing highs and lows of the last 200 candles,
previous-day high/low/close, psychological round numbers every 100, ★ every 500), auto trendlines and PCR.

**Telegram alerts**
- Status every 3 minutes: PCR, trend (trending up, down or sideways), support/resistance, psychological levels
- BUY CE / BUY PE with stop-loss and target
- EXIT (stop-loss, target, 15:15 square-off)
- Trendline broken

**Web dashboard:** `http://YOUR_SERVER_IP:8080`, password-protected, with a live chart.

## Install (Ubuntu VPS, as root)
```bash
cd /root && git clone https://github.com/santoshkr23/Niftybot.git nifty-bot
cd nifty-bot && bash install.sh
nano nifty-bot.env          # Telegram token, chat id, dashboard password
systemctl restart nifty-bot
journalctl -u nifty-bot -f  # live log
```
Test without market data: `venv/bin/python nifty_bot.py --test` sends a test alert using fake data.

## Notes
- NSE often blocks servers outside India. Use an India (Mumbai) server location.
- The dashboard uses plain http. Put it behind https (for example Caddy) if you use a domain.
- These are mechanical signals on the underlying index. They are not financial advice. Paper-trade first.
