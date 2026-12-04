# Dhan / Zerodha execution comparison

## Parallel strategy-broker development

The source build now includes an Execution broker selector on every active strategy
card. Dhan is the default. The running AWS strategy service has not been replaced
or restarted for this work; only the standalone comparison/login tools are installed.
The selector and strategy adapter are staged for the next reviewed deployment.

Zerodha strategy execution is labelled "in development" and disabled by default.
The staged implementation is opt-in with `ENABLE_ZERODHA_STRATEGY_EXECUTION=true`
in the service environment. Keep it off during parallel development. Enabling the
adapter for a live trial is a separate rollout after controlled broker testing.

Broker selection is per strategy, persisted independently of Paper/Live mode, and
requires the card to be paused and flat with no unsettled broker intents. Changing
the broker does not resume the strategy. Each live position records its execution
broker, including recovered positions. Old records default to Dhan. Startup refuses
to restore Zerodha routing against Dhan when the Zerodha rollout is disabled.
Zerodha instruments are matched by exchange, index, expiry, strike and option type,
with matching lot/tick sizes. Contract mappings and original correlation IDs are
persisted for restarts. Stops, partial exits and reconciliation use the selected
broker; market orders request Kite's automatic market protection.

Data and execution remain separate choices. The main strategy feed is still Dhan;
the configurable Dhan/Zerodha data source described below applies to the comparison
runner. Account metrics and aggregate premium estimates still describe Dhan. They
must be expanded to broker-specific totals before a mixed-broker production rollout.

This first rollout is an isolated one-lot test runner on AWS. It uses the existing
Dhan data/strategy installation alongside a Kite REST execution adapter. The
strategy bot continues using its configured Dhan execution path. Paired test orders
are started explicitly; they are not copies of every strategy signal.

Each experiment buys one lot on each broker concurrently, holds for five seconds,
then sells the actual filled quantities concurrently. LIMIT IOC orders use the
same price cap and a shared fresh bid/ask snapshot from the selected data provider
(Dhan by default). A partial fill or rejected
order on one broker does not increase the other broker's quantity. The configurable
buffer defaults to one premium point. This tests capped aggressive limit execution;
it does not establish how unrestricted market orders would perform.

## Recovery backups

`backups/workspace-before-dual-broker-*.tar.gz` is the local pre-change archive.
It includes .env, source, settings, runtime and logs, excluding the Python environment.
Treat these archives as secrets. Do not upload them to git or public storage.

For a consistent database copy on AWS, use:

```bash
/opt/nifty-quick-scalp/.venv/bin/python /tmp/quick-scalp-backup-setup.py \
  --root /opt/nifty-quick-scalp --destination /home/ubuntu/quick-scalp-backups
```

The helper verifies every archive member and runs SQLite integrity checks on online
backup copies. It prints the archive SHA256. Back up the systemd unit separately.
For recovery, stop the bot, extract the archive into a new directory, inspect its
config and database, and restore it to /opt/nifty-quick-scalp. Reinstall dependencies
from requirements.txt if needed. Verify broker positions against saved state before
restarting; restoring old state must not replay trades already filled at the broker.

## Setup and use

Use the AWS egress static IP already registered with Dhan and whitelist it in Kite.
Choose the free Personal Kite app: all quotes come from the existing paid Dhan
data subscription, so Kite Connect market data is not required.
To use Zerodha quotes later, subscribe to Kite Connect and pass
`--data-source zerodha`, or set `COMPARISON_DATA_SOURCE=zerodha` in .env.
Use `--data-source dhan` or `COMPARISON_DATA_SOURCE=dhan` for the current setup.
The command-line option overrides .env. This setting controls the comparison
runner's benchmark/limit-price quotes; the main strategy bot still uses Dhan data.
Each quote and experiment records its selected provider. No automatic fallback
occurs if the chosen provider fails or lacks market-data permissions.
Add KITE_API_KEY and KITE_ACCESS_TOKEN to the server's private .env, alongside its
existing Dhan credentials. Generate the Kite access token through the supported
Kite login flow each trading day. Never put API secrets in the contract file.

For automatic callback capture, set the Kite app's Redirect URL to exactly
`http://127.0.0.1:8765/` (HTTP loopback). From PowerShell, start the helper through
an SSH tunnel so the browser on your computer can reach the AWS callback:

```powershell
ssh -t -o ExitOnForwardFailure=yes -L 127.0.0.1:8765:127.0.0.1:8765 -i "C:\Users\frank\Downloads\keys\LightsailDefaultKey-ap-south-1.pem" ubuntu@13.127.32.7 "cd /opt/nifty-quick-scalp && .venv/bin/python -m quick_scalp_live.kite_login --remember-secret"
```

Enter the key, secret and client ID once, then open the printed login link in your
browser. After browser login, the helper automatically captures the request token,
exchanges it, verifies the account and saves the access token. With
`--remember-secret`, the secret is saved in the server's private .env after account
verification; later runs reuse the saved credentials. The callback listens only
on loopback, validates a random state and expires after three minutes. Its URLs
are not logged. No public AWS inbound port is needed. Browser login remains
required when renewing the daily session; password and TOTP are not automated.

For the previous manual redirect-paste flow, run from the project directory:

```bash
.venv/bin/python -m quick_scalp_live.kite_login --manual
```

It prompts privately for the API key and secret, asks for the expected account,
prints a browser login link, then accepts the redirect address in a hidden prompt.
It verifies the account before atomically saving the API key and access token to
.env. The API secret is only saved with --remember-secret. Existing Dhan settings are preserved. No service
restart or trading request is involved. Repeat login after the access token expires.

Create a JSON contract file with these fields, using the current broker instrument
masters to verify both identifiers are the exact same expiry, strike and option type:

```json
{
  "dhan_security_id": "REPLACE_FROM_DHAN_MASTER",
  "dhan_exchange": "NSE_FNO",
  "kite_symbol": "REPLACE_FROM_KITE_MASTER",
  "kite_exchange": "NFO",
  "lot_size": 65,
  "tick_size": 0.05
}
```

The lot size above is illustrative: set the actual current contract lot size.
For Sensex use BSE_FNO / BFO. Keep the tested contract exclusive to the experiment:
pause strategies that could trade it and avoid manual orders on that contract.
The runner checks both accounts have no position or pending orders before entry,
and verifies expected positions again before exit.

```bash
cd /opt/nifty-quick-scalp
.venv/bin/python -m quick_scalp_live.execution_compare plan --contract runtime/comparison-contract.json
.venv/bin/python -m quick_scalp_live.execution_compare run --contract runtime/comparison-contract.json --live
.venv/bin/python -m quick_scalp_live.execution_compare report --experiment EXPERIMENT_ID
.venv/bin/python -m quick_scalp_live.execution_compare report --csv > runtime/comparison-results.csv
```

`plan` makes no broker calls. `run --live` places real orders at both brokers and
closes them after the holding period. Keep the process running until it reports
`flat`. A rejected/partial IOC exit can leave a position: use the recovery commands.
There is no resting protective stop in this brief IOC experiment; an interrupted
process requires prompt recovery or an exit through the broker UI. The existing
dashboard emergency-exit button only controls strategy positions, not this runner.

If a timeout, interruption, or incomplete exit occurs:

```bash
.venv/bin/python -m quick_scalp_live.execution_compare recover --experiment EXPERIMENT_ID
.venv/bin/python -m quick_scalp_live.execution_compare close --experiment EXPERIMENT_ID --live
```

Recovery only reads broker orders by the recorded tag and saves the confirmed fill;
it never retries a placement. Close sells only the remaining confirmed quantity.
An unresolved order blocks close and further experiments. Resolve it with the
broker orderbook first. Recovery needs the same trading day's orderbook; do not
leave unresolved experiments overnight. Keep the SQLite journal and its lock file
on one host. A single process lock prevents overlapping runs on that host.

## Interpreting results

The durable SQLite journal contains experiment IDs, intent, UTC send/ack times,
ack latency, broker order IDs, poll observations, filled quantity, weighted average
price, first observed fill and completion latency, broker exchange timestamp, and
rejections. Positive slippage means worse execution: fill minus ask for buys,
bid minus fill for sells. The benchmark is a shared quote captured immediately
before submission, not an independent exchange feed. Poll latency is included in
observed completion; it is not exact exchange latency. Dhan's last-trade time must
be within five seconds, and slow quote responses are rejected. Last-trade time is
not a depth timestamp; depth freshness cannot be independently established from
this REST response. With Zerodha selected, freshness uses its quote timestamp.
Quote requests are spaced at least 1.05 seconds apart within
the runner; Dhan's rate limit also applies to other consumers on the account.
This initial version does
not measure exact per-trade first-fill timestamps or reconcile contract-note fees.

Compare equal-quantity completed pairs separately from partial fills/rejections.
Group by contract, spread, time of day and order side. Include brokerage and taxes
from the broker contract notes when assessing net savings. Keep the Dhan data
subscription and use free Kite Personal during this month's trial.
No credentials, funding or live experiment is created by installing
this module.

API references: https://kite.trade/docs/connect/v3/orders/ and
https://dhanhq.co/docs/v2/orders/.
