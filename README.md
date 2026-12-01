# Gold Trading Bot (XAU/USD)

Python trading system connected to MetaTrader 5. Current execution is demo-account-only.

## Small-account demo plan

Defaults are for a dedicated USD $50 demo account:
- Stop opening trades for the day after $20 net realised profit from this bot.
- Stop the bot if account equity reaches $20, $30 below the configured $50 starting balance.
- Stop the bot when account balance reaches $300.
- There is no fixed per-trade cash-risk cap. Position size is calculated using the broker's stop-loss P/L estimate and the account's remaining equity buffer above the $20 hard floor; a trade is rejected if its minimum volume would exceed that available buffer.
- One open XAUUSD position at a time, spread filter, one entry per candle, and a mandatory broker-side Stop Loss. Fixed Take Profit is disabled; the bot manages exits by moving the broker-side Stop Loss.

The $20 daily target is not guaranteed. With no fixed per-trade cap, a single trade may use most or all of the remaining equity buffer above the hard floor. This is extremely aggressive. Slippage, gaps, commissions, swaps, execution failures, or broker stop handling can cause actual losses to exceed estimates. The equity floor cannot guarantee a maximum loss during fast markets.

This configuration is for demo testing only and must not be copied to a live account.

## Demo execution safety

Orders are submitted only when both TRADING_MODE=DEMO and ENABLE_DEMO_TRADING=true are set. MT5 demo-account mode is independently verified, and the plan requires USD account currency. Read-only diagnostics: python -m app.main. Demo execution: python -m app.demo_trader.

## Setup

Windows 10/11, MetaTrader 5 desktop demo account, XAUUSD visible in Market Watch. Python 3.12 is a tested package target.

```powershell
py -3.12 -m venv env
.\env\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
Copy-Item .env.example .env
```

Set the exact broker symbol in .env if it has a suffix. To enable demo orders set TRADING_MODE=DEMO, ENABLE_DEMO_TRADING=true, REQUIRE_DEMO_ACCOUNT=true, then run python -m app.demo_trader. The bot evaluates completed candles and does not force entries. Press Ctrl+C to stop.

## Strategy and trade management

Experimental EMA 20/50 trend alignment, RSI 14 momentum, and ATR 14 stop distance; signals use completed candles only. The current entry code places an initial Stop Loss 0.5 ATR from the entry price. It does not place a fixed Take Profit. When floating profit reaches $2, the trailing manager aims to protect floating profit less a $1 giveback, subject to broker stop/freeze-distance rules. If the requested lock is not currently achievable, it uses the closest broker-permitted stop that still protects positive price P/L. All stop changes are checked against the broker's tick size and re-read from MT5 after modification. This is an experimental strategy, not a proven profitable system.

Never commit .env, passwords, or tokens. No live trading mode is implemented.
