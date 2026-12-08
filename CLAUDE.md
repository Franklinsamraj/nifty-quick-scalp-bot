# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A single-process Python service (`quick_scalp_live`) that trades Nifty and Sensex index options through DhanHQ (Zerodha/Kite is an opt-in alternative for execution only). It has a FastAPI dashboard on `127.0.0.1:8700`. In production it runs on AWS Lightsail as the systemd unit `nifty-quick-scalp`, with code in `/opt/nifty-quick-scalp`. The [README](README.md) has the strategy rules. The [operations runbook](docs/operations-runbook.md) has the deploy, token-update and recovery commands.

**This code places real orders.** So does the Zerodha stock executor (`stock_executor.py`, unit `nifty-quick-scalp-stock-executor`), which copies the screener's stocks paper book to Kite; see [docs/stock-executor.md](docs/stock-executor.md). Do not change live order-path behaviour (entry/exit submission, stop orders, position recovery, sizing) without asking first. The strategies actually in use are Quick Scalp (Nifty and Sensex) and the ST-aligned N2 / Sensex ST, all run as runtime "deployments". Since 1 Dec 2026 the built-in `EXISTING`, `SENSEX_EXISTING` and `NIFTY_INDEX_CONSENSUS` workers are **parked templates**: they take no entries and stay off the dashboard (see Deployments below). The VWMA, MA, Supertrend, ST-arm and N4 workers still exist but are unused.

## Commands

The project uses Python 3.12 in `.venv`. Windows is the dev platform; the shell commands below are PowerShell.

```powershell
.\scripts\ensure-venv.ps1 -InstallDependencies     # create/repair .venv and pip install -e ".[dev]"
.\.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider               # full suite (~500 tests)
.\.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider tests/test_exit_ladder.py
.\.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider tests/test_deployments.py -k combined
node deployment\check_dashboard_syntax.cjs   # parses dashboard JS; also enforces dashboard_ui.html == dashboard.html
node deployment\check_dashboard_views.cjs    # renders dashboard.html against a mock DOM
python -m quick_scalp_live preflight         # validate Dhan credentials / static IP (no orders)
python -m quick_scalp_live run --mode paper  # run locally, then open http://127.0.0.1:8700/
python -m quick_scalp_live status            # dump SQLite state as JSON
.\deployment\deploy_to_lightsail.ps1 -LightsailIP <ip>   # package, run pytest on host, rsync, restart
```

There is no linter or formatter configured. The other `deployment/check_*.cjs` scripts are Node-only UI checks for specific pages and follow the same pattern. Most `deployment/inspect_*`, `verify_*`, `repair_*` and `restore_*` scripts are one-off production diagnostics or repairs that run against the live host or its database. Do not run them casually.

Credentials go in `.env` (see `.env.example`); on the server they go in `/etc/nifty-quick-scalp.env`. Live orders also require `LIVE_TRADING_CONFIRM=I_UNDERSTAND_REAL_ORDERS`.

## Architecture

### One trading thread
`TradingBot` in [runner.py](quick_scalp_live/runner.py) owns everything. WebSocket threads (`DhanMarketFeed`, `DhanOrderFeed` in [marketdata.py](quick_scalp_live/marketdata.py)) only enqueue onto `self.events`. Dashboard and Telegram requests go onto `self.control_events` through `bot.control(action, payload)` and wait for the reply. The main loop in `run()` repeats four steps: drain controls (`_handle_control`, a large action dispatcher), process market events (`_dispatch`, then `_handle_tick` and `_on_completed_candle`), run `_timer` every 250 ms, and publish a status snapshot every second. Worker state is changed only on this thread. When you add a dashboard action, add an endpoint in [dashboard.py](quick_scalp_live/dashboard.py) that calls `control(...)`, then add a branch in `_handle_control`. Slow HTTP calls (history, account/funds) run on separate executors or clients so they never block the tick loop.

### Workers = strategies
Each strategy is a worker object with a unique `strategy_id`. Every table, order correlation and UI grouping is keyed by that id. Hierarchy:

- `TradeControls` ([trade_controls.py](quick_scalp_live/trade_controls.py)) is the base class. It holds persisted per-strategy controls and the exit allocation (targets, partial exits, trailing, exit ladder).
  - `ExistingStrategyWorker` ([workers.py](quick_scalp_live/workers.py)) is S1 Quick Scalp. It uses [strategy.py](quick_scalp_live/strategy.py) for the strike / 09:15-high / VWAP logic. Its ids are `EXISTING` and `SENSEX_EXISTING`.
  - `VwmaStrategyWorker` (`*_VWMA`) is S2, which is unused.
  - `MaCrossoverWorker` ([ma_worker.py](quick_scalp_live/ma_worker.py)) is S3. Its subclasses are `SupertrendWorker` and `IndexConsensusWorker` ([index_consensus_worker.py](quick_scalp_live/index_consensus_worker.py)). `IndexConsensusWorker` has subclasses `NiftyStWorker` (N2, [nifty_st_worker.py](quick_scalp_live/nifty_st_worker.py)), `SensexStWorker` and `NiftyStArmWorker`.
- Sensex workers are the same classes built with `sensex_settings`: `index_name="SENSEX"`, security id 51, `BSE_FNO`, strike step 100 and 20-point targets.

`TradingBot._all_workers()` is the list the bot iterates for ticks, candles, status and restart handling. A new worker must be registered there.

### Strategy id rules are load-bearing
Code branches on the format of `strategy_id`: S1 detection (`is_s1`), exchange selection and stop anchoring. Quick Scalp ids must end with `_EXISTING`, Sensex ids must start with `SENSEX_`, and N2 ids must end with `_INDEX_CONSENSUS` without the `SENSEX_` prefix. See the comments on `TYPES` and `ID_PATTERN` in [deployments.py](quick_scalp_live/deployments.py).

### Deployments (variations)
[deployments.py](quick_scalp_live/deployments.py) `DeploymentManager` builds extra workers at runtime, for example `NIFTY_QS3_EXISTING` or `NIFTY_N21_INDEX_CONSENSUS`. Their specs are saved under `runtime_settings` key `DEPLOYMENTS`. Rules:

- Paper deployments get no live broker.
- Live ones need `confirm: "LIVE"` and are capped at 5 live (10 active in all), 10 lots each, and 30 lots per combined order.
- Names are generated, never typed: [deployment_names.py](quick_scalp_live/deployment_names.py) `auto_name()` builds them from the worker's effective `trade_controls()` on create, clone and every settings update (for example `Nifty ST 0DTE · 3L · ITM3 · T +10 all · trail 5m · no SL`). The days to expiry are refreshed each trading day (`_refresh_day`), without an entry in `previous_names`; show names, not ids, to the user. The old name goes to the spec's `previous_names`, and each settings change logs a `DEPLOYMENT_UPDATED` event with before/after values.
- Each trade stores the settings it was opened with (`trades.entry_config_json`: name, type, mode, controls, exit plan, `dte`) and, at exit, its lowest premium since entry (`trades.lowest_price`, from the runner's `_extremes`). Reviews should read these rather than a deployment's name.
- The built-ins are parked through `PARKED_BUILTINS` (`runtime_settings` key, `system` mode). `check_can_enter` refuses a parked id with `BUILTIN_PARKED`. A parked built-in that holds a position keeps managing it and stays listed until flat. Parked built-ins still run their 09:16 prepare, because other steps (the index spot subscription, backfill, `expiry`) read the built-in Quick Scalp worker. Unpark from the Strategies page (`/api/builtins/{id}/unpark`); it comes back paused.
- The Strategies page shows a move reference (`/api/move-reference`, `StateStore.move_reference`): the best move after entry by days to expiry, with the hit rate of the typed target.
- Live N2 deployments with the same entry signature share one entry order (`CombinedEntryBroker`). The fill is split into one position per deployment, and each keeps its own exits.
- Deployments skip the cross-strategy direction policy.
- The form schema comes from `param_specs()`. The workers' own `update_trade_controls()` validators remain the real gate.

### Paper vs live, and restart safety
- Every worker holds both `paper_broker` and `live_broker`. Its `mode` decides which one is used.
- Every strategy starts in paper mode. Live is an explicit per-card dashboard action, and the selected modes are persisted (`SELECTED_STRATEGY_MODES`).
- After any restart, all workers start **paused** (`_pause_all_after_restart`).
- Open live positions are recovered under their originating worker before `ManualPositions` scans the broker.
- LIVE and PAPER P/L, daily-loss gates and cross-strategy checks are kept separate by mode.
- `check_can_enter` is the shared cross-strategy entry gate.

### Brokers and orders
[broker.py](quick_scalp_live/broker.py) contains:

- `PaperBroker`.
- `DhanLiveBroker`: guarded position lifecycle, protective `STOP_LOSS` orders, and serialized execution.
- the `ExecutionBroker` protocol.

Live REST order calls go through `AuditedOrderClient` ([order_audit.py](quick_scalp_live/order_audit.py)), which records every request, including uncertain network outcomes. [zerodha_broker.py](quick_scalp_live/zerodha_broker.py) and [broker_selection.py](quick_scalp_live/broker_selection.py) add per-card Kite execution, while market data stays on Dhan. [execution_budget.py](quick_scalp_live/execution_budget.py) estimates margin before entry. [manual_positions.py](quick_scalp_live/manual_positions.py) manages exits only for positions opened outside the bot; it never opens positions and keeps its records out of the algo P/L tables.

### Persistence
[store.py](quick_scalp_live/store.py) `StateStore` is SQLite in WAL mode with `synchronous=FULL`. Keep `synchronous=FULL`; it is there deliberately for durable order intents. Main tables: `trades`, `order_intents`, append-only `events`, `runtime_settings`, `strategy_runtime_settings` and `strategy_default_settings`. Settings are stored per strategy id and per mode. Saved dashboard values override `config.yaml` on later starts.

### Market data and candles
`DhanRestClient` handles REST, instrument CSV and history. `CandleHistoryService` ([history_service.py](quick_scalp_live/history_service.py)) gives non-blocking incremental history. `MinuteCandleBuilder` builds 1m candles from ticks, `ThreeMinuteCandleAggregator` and `aggregate_1m_to_{3m,5m}` build higher timeframes, and [indicators.py](quick_scalp_live/indicators.py) computes the indicators. On reconnect, entries are blocked until the backfill barrier completes (`feed_safe`, `needs_backfill`, `entry_resume_at`). Times are IST (`Asia/Kolkata`) throughout.

### Dashboard / UI
[dashboard.py](quick_scalp_live/dashboard.py) serves several self-contained HTML pages from the package. They share a left nav ([static/nav.js](quick_scalp_live/static/nav.js)):

| Path | File | Notes |
|---|---|---|
| `/updated` | `updated_dashboard.html` | Main dashboard, Live/Paper views |
| `/strategy` | `strategy.html` | |
| `/simulation` | `simulation.html` | Uses [simulation.py](quick_scalp_live/simulation.py), an isolated replay with no broker or live store |
| `/trades` | `trades.html` | |
| `/admin` | `admin.html` | Uses [governance.py](quick_scalp_live/governance.py) |
| `/` | `dashboard.html` | "Classic controls" |
| `/screener`, `/stock-options`, `/equity` | `screener.html` | One page, three views: both books; the options book; the equity book with the Zerodha executor panel. The page reads its path. |

The read-only analytics pages (`/overview`, `/record`, `/funnel`, `/clock`, `/rulebook`, `/setups`) compute from the store on the web thread. `/screener` reads `runtime/screener.sqlite3`, which is written by a separate service (`python -m quick_scalp_live screener`, unit `nifty-quick-scalp-screener`, [screener.py](quick_scalp_live/screener.py)). That service never places orders and runs outside the trading process on purpose, so it can't add GIL or pacing contention.

**The screener and the Zerodha stock executor are off in production since 1 Dec 2026.** They are stopped and disabled, their database is deleted, their pages are out of the nav, and the dashboard no longer polls `/api/stock-books`. The host is kept for the live Nifty / Sensex QS and ST strategies, because the two services wrote ~98% of the disk traffic on the small host. `deploy_to_lightsail.ps1` leaves them off unless given `-WithScreener`. Don't turn them back on unless the user asks. See the runbook's screener section.

`dashboard.html` is read once at import time, so the service must be restarted after a change. `dashboard_ui.html` at the repo root must be kept byte-identical to `quick_scalp_live/dashboard.html`, and the syntax check fails if they differ. A new HTML or static file must also be added to `package-data` in [pyproject.toml](pyproject.toml).

### Global risk controls (runner)
- P/L floor locks (`_enforce_pnl_locks`): per position and a fixed daily floor set by hand.
- A trailing profit floor on live algo P&L (`_enforce_trailing_profit_floor`): arms at Rs 20,000 by default, keeps 60% of the day's peak, then closes and pauses the live strategies.
- An alternating-loss pause: after CALL→PUT→CALL losses or the reverse, that strategy pauses.
- Manual no-trade zones per index (`no_trade_zones`, Global controls): no entry or re-entry of that index's strategies while its price is inside a zone. Checked in `check_can_enter`.
- An after-charges profit halt (`_enforce_closed_profit_halt`, over Rs 20,000) that triggers Emergency Halt. Emergency Halt (`operational_halted`) stops feeds and alerts and does not liquidate positions.

All of these persist across restarts. The rules are described in [docs/operations-runbook.md](docs/operations-runbook.md).

## Docs
Per-strategy entry and exit specs are in `docs/` (S1: `strategy-1-0915-quick-scalp-entry-exit.md`; N2: `n2-nifty-st.md`; and others). When you change a strategy rule, update the matching doc and the README summary.
