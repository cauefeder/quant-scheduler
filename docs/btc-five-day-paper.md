# BTC five-day paper signal

The signal checks completed BTCUSDT USD-M perpetual daily candles. A long candidate requires EMA16 above EMA64, a close above the prior 20 closes, and 20-day volatility at or below the 75th percentile of the preceding 252 volatility observations. Signals use the public Binance market data API.

Run the daily observation at five minutes past midnight UTC. The 30-minute entry window starts at the daily boundary. An entry uses the first fresh ask collected during that window and the time exit uses the first fresh bid on or after the fifth following UTC session. The journal retains the actual quote timestamp. After a position exits, a new episode requires an observed reset while flat. A skipped or late entry is recorded without backfilling a fill.

The 1.5× figure is initial notional per dollar in a separate paper sleeve. The exit calculation compares the same observed quotes at 1× and 1.5× with a 30-bps-per-side fee scenario. It debits the public settled funding for the exact holding interval when complete and labels incomplete funding explicitly. All actions and outputs are research only.

## Run and test

```powershell
python -B -m unittest discover -s tests -p test_btc_five_day_paper.py
python -B scripts/btc_five_day_telegram.py --journal path/to/paper.sqlite3
python -B scripts/btc_five_day_telegram.py --journal path/to/paper.sqlite3 --env-file path/to/.env --send
```

The second command previews the report. The send command needs the configured Telegram bot token and numeric chat ID in the environment or the supplied local dotenv file. Store the journal and credentials outside the repository.

Each UTC decision has a unique SQLite row. The bot claims it before making the Telegram request and records the positive message ID after Telegram acknowledges it. A timeout or interrupted delivery leaves the claim pending for review, which prevents duplicate alerts. Use the scheduler of your choice to invoke the send command with the same journal each day.
