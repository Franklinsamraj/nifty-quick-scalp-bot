# Zerodha stock executor

The executor copies the screener's **stocks paper book** to a Zerodha account as NSE intraday
(MIS) equity orders, long on a CE signal and short on a PE signal. The paper book makes every
decision; the executor only places, watches and closes orders. It runs as its own systemd unit,
`nifty-quick-scalp-stock-executor` (`python -m quick_scalp_live stock-executor`, code in
`quick_scalp_live/stock_executor.py`), and never touches the Dhan trading bot.

## What it does

- **Entries.** A paper entry at most 90 seconds old becomes a marketable LIMIT order, 0.3% past
  the paper price. A part still unfilled after 10 seconds is cancelled. An older paper entry is
  never chased.
- **Protective stop.** Once the entry fills, an SL (stop-limit) order rests on the exchange at the
  paper trade's Supertrend stop, with its limit 0.5% beyond the trigger. If the fill is already
  past the stop, the position is closed at once.
- **Partial exits.** When the paper book books part of a trade, the same share of the live
  shares is closed, and a new stop goes in for the rest.
- **Exits.** The stop is cancelled first, then a LIMIT exit 0.5% past the paper price goes out. It
  is re-priced once after 8 seconds and then sent as MARKET.
- **One exit order at a time.** There is never a resting target order. A position has either its
  stop or one exit order, so two fills can never flip a long into a short.
- **Square-off** at 15:15 (setting), before Zerodha's own 15:20 MIS square-off and its charge.
  No new entries from 15:00 (setting).

## Safety

- **Modes:** `off` does nothing new; `dry_run` runs the whole pipeline against a simulated broker
  that fills at the reference price and sends nothing; `live` sends real orders.
- **Two locks for live:** the dashboard switch needs `LIVE` typed, and the service needs
  `STOCK_LIVE_CONFIRM=I_UNDERSTAND_REAL_ORDERS` in `/etc/nifty-quick-scalp.env`.
- **Paused after every start.** New entries wait for **Resume entries**.
- **Test shares** (default 1): every trade is exactly that many shares. Set 0 to size from risk.
- **Sizing** with test shares 0, equity only (F&O has its own settings), the same three choices
  as the stocks paper book:
  - **Fixed ₹ margin per trade**, e.g. ₹10,000: the position is that margin times the leverage.
  - **% of available capital per trade**, e.g. 25%: that share of the margin still free at entry.
  - **Risk % of capital**: shares = capital × risk % ÷ the distance to the paper stop.

  Every choice is then capped by the maximum position value, the fat-finger cap and the margin
  still free at the chosen leverage. Booked losses shrink the capital; booked profit is not spent.
- **Daily loss limit** on realized plus open P&L: everything is closed and entries stop for the
  day. Resume is refused that day.
- **Reconciliation** every 60 seconds: Zerodha's MIS net quantity in each stock it traded is
  compared with its own. A mismatch pauses entries and shows "needs attention". Clear it after
  checking Kite.
- **Audit.** Every order request is written before and after it is sent, including network
  failures with an unknown outcome. Those orders are looked up by their tag on the next pass, so
  an order is never sent twice.
- **Restarts.** Positions and orders are kept in `runtime/stock_executor.sqlite3`. A restart picks
  them up again; the exchange stop protects a position while the service is down.
- A mode that is switched off still finishes its open positions.

## One-time setup

1. **Kite Connect app** (developers.kite.trade): note the API key and secret. Set the redirect URL
   to `http://127.0.0.1:8765/`. Add the server's static IP. Orders need no Kite market data; prices
   come from Dhan through the screener.
2. **Zerodha account:** NSE equity active, intraday (MIS) allowed, margin funds in it.
3. **First login on the server**, saving the secret:

   ```powershell
   ssh -t -o ExitOnForwardFailure=yes -L 127.0.0.1:8765:127.0.0.1:8765 -i "C:\Users\frank\Downloads\keys\LightsailDefaultKey-ap-south-1.pem" ubuntu@13.127.32.7 "cd /opt/nifty-quick-scalp && .venv/bin/python -m quick_scalp_live.kite_login --remember-secret"
   ```

   Open the printed link, log in to Zerodha, and the token is saved to `/opt/nifty-quick-scalp/.env`.

## Every trading day

Kite tokens expire each morning. Run the same command (without `--remember-secret`) before 09:15.
The executor re-reads the token when the file changes. A failed session shows "Kite login failed"
on the panel and blocks new entries; exits are still attempted.

## Going live

1. Run `dry_run` for a few sessions alongside the paper book. Check the panel's trades against the
   paper trades.
2. Add `STOCK_LIVE_CONFIRM=I_UNDERSTAND_REAL_ORDERS` to `/etc/nifty-quick-scalp.env`, then run
   `sudo systemctl restart nifty-quick-scalp-stock-executor`.
3. Switch the mode to `live` (type LIVE) with **test shares 1**. Resume entries. Check each order,
   stop and exit in Kite.
4. Only then set test shares to 0 and size with a small capital and risk.

## Settings (panel on /screener, Stocks view)

| Setting | Default | Meaning |
|---|---|---|
| Mode | off | off, dry run, live |
| Test shares | 1 | exactly this many shares a trade; 0 sizes from risk |
| Capital | ₹1,00,000 | margin the executor may use |
| Sizing | risk | risk %, fixed ₹ margin per trade, or % of available capital |
| Risk per trade | 0.5% | of capital, lost if the paper stop is hit (risk sizing) |
| Margin per trade | ₹10,000 | fixed sizing; the position is this × leverage |
| % of available capital | 25% | % sizing; of the margin still free at entry |
| Leverage | 4x | for the margin check; Zerodha sets the real one per stock |
| Open at once | 3 | live positions |
| Max position | ₹3,00,000 | stock value per trade |
| Daily loss limit | ₹5,000 | realized plus open |
| No entries from | 15:00 | |
| Square off at | 15:15 | |

## Limits

- Fills differ from paper: the executor acts a second or two after the paper book, and live
  orders pay the spread.
- Partial exits are rounded to whole shares.
- The Dhan bot's risk controls (profit halt, trailing floor, loss gate) do not see this account.
