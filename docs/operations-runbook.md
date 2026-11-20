# Operations runbook

Run every command below from the project root:

```powershell
cd "C:\Users\frank\OneDrive\Documents\Trading\Algo\Nifty Quick Scalp bot"
```

## Run locally

### First-time setup or broken virtual environment

```powershell
.\scripts\ensure-venv.ps1 -InstallDependencies
```

If `.env` does not exist yet, create it once and add the current Dhan client ID
and access token:

```powershell
Copy-Item .env.example .env
```

Keep `TRADING_MODE=paper`. Leave `LIVE_TRADING_CONFIRM` empty unless live order
placement is deliberately required.

### Start the bot in paper mode

```powershell
.\.venv\Scripts\Activate.ps1
python -m quick_scalp_live preflight
python -m quick_scalp_live run --mode paper
```

Open <http://127.0.0.1:8700/>. Stop the local process with `Ctrl+C`.

If PowerShell prevents virtual-environment activation, run the interpreter
directly:

```powershell
.\.venv\Scripts\python.exe -m quick_scalp_live run --mode paper
```

## Test locally

```powershell
.\.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider
node deployment\check_dashboard_syntax.cjs
node deployment\check_dashboard_views.cjs
```

## Deploy and restart AWS

The current Lightsail static IP is `13.127.32.7`. The deployment script's
default SSH key is:

```text
C:\Users\frank\Downloads\keys\LightsailDefaultKey-ap-south-1.pem
```

Deploy the current source and restart the service:

```powershell
.\deployment\deploy_to_lightsail.ps1 -LightsailIP 13.127.32.7
```

The script excludes `.env`, `.venv`, runtime state, and logs from replacement.
It packages the source, uploads it, validates it, synchronizes it to
`/opt/nifty-quick-scalp`, installs the package, restarts the service, and prints
the final systemd status.

If the SSH key moves:

```powershell
.\deployment\deploy_to_lightsail.ps1 `
  -LightsailIP 13.127.32.7 `
  -KeyPath "C:\path\to\LightsailDefaultKey-ap-south-1.pem"
```

## Check AWS status and logs

```powershell
ssh -i "C:\Users\frank\Downloads\keys\LightsailDefaultKey-ap-south-1.pem" ubuntu@13.127.32.7 "sudo systemctl status nifty-quick-scalp --no-pager"
```

```powershell
ssh -i "C:\Users\frank\Downloads\keys\LightsailDefaultKey-ap-south-1.pem" ubuntu@13.127.32.7 "sudo journalctl -u nifty-quick-scalp -n 100 --no-pager"
```

Restart without deploying code:

```powershell
ssh -i "C:\Users\frank\Downloads\keys\LightsailDefaultKey-ap-south-1.pem" ubuntu@13.127.32.7 "sudo systemctl restart nifty-quick-scalp && sudo systemctl status nifty-quick-scalp --no-pager"
```

## Emergency live-market recovery

Use **Emergency Halt** when repeated execution/reconciliation failures occur. It pauses all strategies, blocks entries, stops market and order WebSocket processing, discards queued Telegram notifications and mutes further automatic alerts. The dashboard stays available. It does not submit, cancel or modify a Dhan order and does not close a broker position.

Telegram live alerts with the same title are also limited to one every five minutes, so a recurring failure cannot flood the chat before Emergency Halt is applied.

After halting:

1. In Dhan, manually resolve every open position and active/pending order.
2. Confirm Dhan is completely flat.
3. Select **Clear bot state** and type `CLEAR BOT STATE` exactly.
4. The bot rechecks Dhan. If any quantity or active order remains, clearing is refused.
5. On success, SQLite is backed up and transient positions, pending executions, locks and signal state are cleared. Trade history, realized P/L, trade counts and strategy settings remain.
6. Select **Resume monitoring**. Feeds and Telegram restart, but every strategy remains paused. Review each card and explicitly select its mode before resuming entries.

Do not use Clear bot state as an exit mechanism. An unattributed manual exit cannot provide a reliable fill price automatically; preserve the broker contract note/order ID for later trade-history reconciliation.

## Open the AWS dashboard securely

Do not expose dashboard port 8700 publicly. Create an SSH tunnel:

```powershell
ssh -i "C:\Users\frank\Downloads\keys\LightsailDefaultKey-ap-south-1.pem" -N -L 8700:127.0.0.1:8700 ubuntu@13.127.32.7
```

Keep that terminal open and browse to <http://127.0.0.1:8700/>. Stop the tunnel
with `Ctrl+C`.

### Mobile access through Tailscale

The dashboard remains bound to `127.0.0.1:8700` on AWS and is not exposed by
the Lightsail public firewall. On the AWS instance, install/connect Tailscale
once and publish the local dashboard only to the tailnet:

```bash
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up
sudo tailscale serve --bg 8700
tailscale serve status
```

Install Tailscale on the phone, sign into the same tailnet, and open the HTTPS
URL shown by `tailscale serve status`. Do not enable Tailscale Funnel and do not
open TCP port 8700 in the Lightsail public firewall.

## Dhan access token

**Automatic renewal.** The service keeps a Dhan Web token alive with Dhan's
`RenewToken` API, which swaps a still-valid token for a new one valid for 24 h
(the old one stops working). It renews once 12 h or less remain, but never
between 09:00 and 15:40 IST, because renewal reconnects both feeds. In practice
that is about twice a day, outside market hours. The new token is saved to
`runtime/dhan_access_token` before it is applied. Each renewal logs
`DHAN_ACCESS_TOKEN_RENEWED` and sends a **"DHAN TOKEN | Dhan token renewed"**
Telegram message with the new validity. A failure logs `DHAN_TOKEN_RENEW_FAILED`
and is retried every 10 min. The failure message goes out on the first failure,
then at most hourly, and on every failure once less than an hour is left. Token
messages are sent even while an Emergency Halt mutes routine alerts. The classic
dashboard shows "auto-renews" or "auto-renew failing" next to the expiry.

**When Dhan rejects the token** (at startup, or after a failed reconnect):
- A "Dhan token rejected at startup" message is sent.
- Every 5 min the service re-checks the saved token file and the current token
  with Dhan. The check runs off the trading thread.
- The first token Dhan accepts is applied, and a "Dhan credentials restored"
  message follows.
- While nothing is accepted, a "Dhan token still rejected" message goes out at
  most hourly.

**From Telegram** (the configured chat only):

| Command | What it does |
|---|---|
| `/token` | Shows whether the token works, its expiry and time left, the last renewal and the last error. |
| `/renewtoken` | Starts a renewal now. Between 09:00 and 15:40 it asks for `/renewtoken confirm`, because a renewal reconnects both feeds and holds new entries until the backfill completes; open positions keep their broker stops. The result arrives as a token message. It refuses when the token has already expired or Dhan rejects it, since those cannot be renewed. |
| `/reloadtoken` | Re-initializes Dhan credentials. If the saved `runtime/dhan_access_token` holds a different token (the update script and renewals write it), that token is checked and applied live. If the current token already works, it reports that and changes nothing; `/reloadtoken force` re-validates it and reconnects both feeds anyway. |

An expired token cannot be renewed. If the service was stopped past the expiry,
or Dhan revoked the token (for example because a new one was generated on Dhan
Web), install a new token by hand.

**Manual update, either way:**

- Dashboard: paste the token under credentials. It is checked with Dhan and
  applied live, with no restart.
- From this PC, after putting it in the local `.env`:

  ```powershell
  .\deployment\update_lightsail_token.ps1 -LightsailIP 13.127.32.7
  ```

  This hands the token to the running service, which applies it live with no
  restart, and also updates `/etc/nifty-quick-scalp.env`. It restarts the
  service only if the service is not running; in that case it first checks the
  token with Dhan and writes both the env file and the runtime token file. The
  runtime file takes priority at startup; before 19 Nov 2026 the script wrote
  only the env file, so a token saved earlier from the dashboard kept winning.

## Stock options screener (Phase 1, display only)

The screener runs as its **own systemd service**, `nifty-quick-scalp-screener`. It never
places, modifies or cancels an order. It is a separate process with low CPU and IO priority
(`Nice=15`, `CPUWeight=10`) and a 450 MB memory cap, so it can't hold up the trading service.
The deploy script installs and restarts it after the bot.

**Daily schedule (IST, Monday to Friday):**
- **08:15 prepare** (early, because the universe is every F&O stock):
  - the NSE F&O instrument list;
  - **every F&O stock** with a quoted future, about 200–215, ranked by OI value and turnover
    (until 20 Nov 2026 it was the 40 most liquid);
  - each stock's option expiry (rolled to the next month within 3 days) and a strike ladder;
  - 20-session volume curves from 15-minute equity candles, fetched only before 09:10 and never during the session;
  - today's corporate events from NSE's event calendar.
- **09:17–15:30 scan:** a minute at second 35, `/marketfeed/quote` in requests of at most
  1,000 instruments, 1.1 s apart. That is about 4,300 instruments in 4–5 requests, on the
  screener's own Dhan session. The bot uses the quote endpoint only for a manual buy's
  fresh bid.
- **Warm-up after the prepare** (paced 1.5 s apart): 1m history for every stock and its
  opening ATM pair, roughly 08:20–08:45.
- **Data kept:** scans 20 days, Supertrend states and simulator bars 10 days. Simulator bars
  are kept only for candidates, stocks reaching a score of ±40 at a scan, which includes the
  picks.

**Where things live:**
- **Data:** `runtime/screener.sqlite3`, read by the dashboard at `/screener` and `/api/screener`.
- **Dhan token:** read from `runtime/dhan_access_token`, so it follows renewals automatically.
- **Manual event skips:** if NSE's calendar is unreachable, or to skip a stock by hand, add lines like
  `TCS Financial Results` to `runtime/screener_events.txt`.

```bash
sudo systemctl status nifty-quick-scalp-screener --no-pager
sudo journalctl -u nifty-quick-scalp-screener --since today --no-pager | tail -50
sudo systemctl stop nifty-quick-scalp-screener      # stop it; the bot is unaffected
sudo systemctl disable --now nifty-quick-scalp-screener   # keep it off across reboots
```

**Supertrend strategy and replay (paper).**
- The screener also runs N2's staged Supertrend entry, as a paper strategy, on each stock it
  has picked that day, in the pick's direction.
- It takes candles from its **own** Dhan WebSocket. This is a second market-data
  connection; Dhan allows five.
- Warm-up history is paced at least 1.5 s apart and, during the session, only at seconds
  10–29 and 40–57.
- Every minute is saved for the page's replay bar.
- To rebuild a past day's Supertrend part from Dhan history (about 5–10 minutes; never
  places orders):

```bash
cd /opt/nifty-quick-scalp && sudo -u ubuntu .venv/bin/python -m quick_scalp_live screener-rebuild --day 2026-11-19
```

Rules and data details are in [screener-st-strategy.md](screener-st-strategy.md).

The next phase (paper-tracking the logged picks) is a separate step and needs the user's go-ahead.

## Safety notes

- Never commit or upload `.env` or the SSH private key.
- Confirm the dashboard shows all strategies flat before a manual restart.
- New deployments preserve `/opt/nifty-quick-scalp/runtime`, logs, `.env`, and
  the protected `/etc/nifty-quick-scalp.env` file.
- All strategies start in paper mode. Switching an individual card to Live
  remains an explicit dashboard action and requires the live confirmation
  phrase on the host.

## Alternating-loss strategy pause

Each strategy pauses new entries after its last three completed trades are losses
in the sequence CALL → PUT → CALL or PUT → CALL → PUT. This is evaluated separately
for each strategy, index, execution mode and trading day. The loss calculation uses
the trade's total booked P/L, including partial exits, before estimated charges.
A profitable or breakeven trade breaks the streak; three same-side losses do not
trigger this rule. The pause is persisted and requires explicit Resume. Resume
acknowledges the triggering sequence; a new qualifying sequence can pause it again.
Manual Dhan trades are excluded. Existing exit protection remains active.

## Automatic after-charges profit halt

When the Dhan account and tracked live strategies are flat, Approx. P/L after
charges strictly above Rs20,000 triggers Emergency Halt. The engine checks
its account snapshot on the timer and refreshes it before allowing a new live
entry. Missing, non-finite or failed account data does not trigger this rule.
The calculation uses the same estimated charges as the dashboard, not final
broker contract-note charges. Emergency Halt pauses all strategies and stops
feeds and alerts; it does not liquidate open positions. Its state persists
across restarts. Resuming while the qualifying profit remains above Rs20,000
will halt again.
