# Live reliability audit — 6 November 2026

Read-only production inspection after the session, approximately 15:34–15:40 IST, plus review of the deployed execution, feed, persistence and dashboard paths. No production settings, files, orders, subscriptions or services were changed during this audit. The operational halt recorded at 15:18:22 was left intact.

## Findings in plain language

There are several different failure modes. The morning missed-entry episode was a processing backlog: fresh packets reached the feed thread but the strategy consumed old queued packets. Some later attempts reached the broker and were rejected for insufficient funds. Another episode involved broker/local position reconciliation. These should not be treated as one recurring stale-feed problem.

We are retaining too much repetitive diagnostic logging and doing unnecessary repeated history work. Raw market ticks are not being stored in a database table. Disk capacity was not exhausted. The main architectural concern is letting history downloads, retries, database operations and dashboard calculations compete with live strategy processing.

The 11:00 deployment materially improved the queue issue, but it is not a complete removal of blocking work from the trading path.

## Measured evidence

| Measurement | Result |
|---|---|
| Production database | 158 MiB reported by `du` |
| Events | 1,437,152 records since 6 September |
| Event table allocation | 147,730,432 bytes, approximately 141 MiB |
| Historical queue-full records | 1,145,082, approximately 79.7% of all events |
| Today's queue-full records | 18,254, between 10:50:48 and 10:59:47 |
| Queue-full records after 11:00 | None through the audit |
| Today's market-feed error/disconnect records | 532 of each; last at 09:16:49 |
| Today's finalized-index refresh failures | 173; last at 09:16:55 |
| N2 trades | 13 closed live trades; 10 entries after 11:00 |
| Confirmed retrace exits after the queue deployment | 11:59:42, 12:34:57 and 14:19:48 |
| Later reconciliation failures | Nine between 12:29:04 and 12:29:19 |
| Failed N2 entry intents | Six today; separate from two failed position-add intents |
| Pending/unknown intents | None with status SUBMITTED, PENDING, UNKNOWN, PARTIAL or PARTIALLY_FILLED today at inspection |
| Disk | 24 GiB available, 38% used |
| RAM | 911 MiB total; approximately 246 MiB available; bot service approximately 483 MiB |
| Swap | Approximately 172 MiB used; this alone does not prove active swapping during a missed entry |
| Service restarts | No automatic systemd restarts for the current process |

Measurements after market close do not establish peak intraday CPU, memory, disk latency or request latency. Those metrics are not recorded sufficiently to reconstruct every missed signal.

## Issues and proposed fixes

### 1. Live event processing can fall behind — critical, partly fixed

**Confirmed:** The queue held up to 20,000 events. Morning worker option quotes were over twelve minutes old while the socket still received fresh packets. Queue-full messages then added thousands of synchronous database writes. The watchdog could report a healthy socket despite a stalled consumer.

**Already deployed:** Ordered batch draining, maintenance at a controlled cadence, fewer redundant N2 flat-entry checks, aggregation reuse, overflow log throttling, backfill required after overflow, and queue-depth reporting. No queue-full events were recorded afterward today.

**Remaining fix:** Keep network retries and history work off the tick consumer. Record event enqueue time, consumer lag, oldest queued event age and high-water marks. Include consumer lag in entry safety. Preserve every required exit tick and all order updates; do not silently coalesce away intraminute highs/lows. Define and test recovery if the consumer falls behind again.

Source: `runner.py::_enqueue`, `_process_market_events`, `_timer`; `marketdata.py::DhanMarketFeed._run`.

### 2. Full history is repeatedly downloaded — high, still present

**Confirmed in code:** Finalized index and option refresh paths request seven days of 1-minute candles. Refresh guards are per worker/pair, typically five seconds, and scheduled evaluations force refreshes again. Several strategies share the same index but do not share a single finalized candle service. This repeats network transfer, object allocation and indicator warmup work.

**Fix:** Backfill once, then incrementally fetch a short overlap to correct recent completed minutes. Share immutable candle histories by instrument/timeframe across strategies. Deduplicate in-flight requests, maintain bounded warmup history, and refresh on candle boundaries. Keep authoritative REST confirmation for entries/exits without downloading the entire warmup repeatedly.

Source: `index_consensus_worker.py::_refresh_finalized_index_histories`, `_refresh_finalized_option_histories`, `prepare`, `backfill_indices`.

### 3. Dashboard reads still perform trading-data work — high, still present

**Confirmed in code:** The browser polls every two seconds. Server status calls `_signal()`, which can fetch history and mutate shared candle/indicator caches. Dashboard and trading paths can therefore access the same REST client and mutable worker state concurrently. Data-call pacing uses shared timestamps without a coordinating request scheduler.

**Risk:** UI polling adds work and permits cache/rate-limiter races. A race causing a specific incorrect ST reading has not been demonstrated.

**Fix:** Trading/data workers publish one immutable status snapshot. Dashboard GETs should serialize that snapshot only: no REST calls, indicator recalculation or mutation of trading state. Use one coordinated market-data request scheduler with explicit ownership of caches.

Source: `runner.py::status`; `index_consensus_worker.py::status`, `_signal`; `marketdata.py::DhanRestClient.data_post`; `dashboard.html::refresh`.

### 4. Obsolete subscriptions and candle histories accumulate — high, code-confirmed

**Confirmed in code:** `set_instruments()` adds instruments; dynamic switches append to subscription maps. Replaced strikes are not removed by a reference-counted lifecycle. Worker candle dictionaries also retain histories for replaced contracts.

**Risk:** More irrelevant packets and candle callbacks as the session progresses, plus unnecessary memory. Actual live subscription count and per-instrument packet rates are not currently exposed, so the exact contribution to today's backlog is unmeasured.

**Fix:** Maintain subscriptions as the union of current monitoring contracts, held positions, pending execution/reconciliation contracts, manual positions and required indices. Unsubscribe only when no owner needs a contract. Evict unused histories after a bounded grace period; retain trade/audit records separately.

Source: `marketdata.py::DhanMarketFeed.set_instruments`; `runner.py::_on_new_instruments`; `index_consensus_worker.py::check_dynamic_strike_switch`.

### 5. Reconnect/authentication handling produced repeated failures — high

**Confirmed today:** Invalid/expired credentials, repeated socket disconnects and HTTP 429 responses occurred before 09:17. There were 532 feed-error events and 173 index-history refresh failures. This is distinct from the later queue backlog.

**Fix:** Validate credentials before preparation/reconnection; stop reconnect attempts on an authentication failure until credentials change. Retain an exponential backoff across brief reconnect/disconnect cycles, apply jitter and account-wide connection ownership, and honour rate-limit cooldowns. Report authentication, rate limiting and transport failure separately.

Source: `marketdata.py::DhanMarketFeed._run`, `DhanRestClient.request`; today's `MARKET_FEED_ERROR` and `INDEX_FINAL_CANDLE_REFRESH_FAILED` events.

### 6. Funds sizing/preflight does not guarantee broker acceptance — high

**Confirmed today:** Later orders were submitted but RMS rejected them for insufficient funds. Examples: ₹1,323.41 short at 13:03, ₹1,720.49 short at 14:30:04, and ₹1,317.49 short at 14:30:27. Position adds also failed at 11:43 and 12:28. These are not missing order triggers.

**Code:** Percentage sizing uses a premium estimate with a 1% buffer and ₹50 reserve. Available funds can change before acceptance; other strategies/manual orders can share the account. The records do not establish which factor explains every shortage.

**Fix:** Use fresh broker funds/margin estimates and executable prices; reserve the planned amount across concurrent strategies and pending orders. Recheck once immediately before submission. After confirmed zero-fill rejection, refresh the budget and show the exact shortfall. Never blindly retry an ambiguous or partly filled order.

Source: `nifty_st_worker.py::funds_lots`, `_available_entry_funds`, `configured_target_lots`; `broker.py` funds checks; failed order intents.

### 7. Broker/local position disagreement blocked reconciliation — critical

**Confirmed today:** Nine errors said the broker quantity was zero while N2 still held a local position, with no confirmed protective exit fill, at 12:29:04–12:29:19. A transient broker snapshot delay, external close or attribution issue needs fill-level reconstruction to distinguish.

**Fix:** Reconcile order updates, attributable order intents, trade-book fills and position snapshots together. Use a short bounded settlement grace period, deduplicate fills and update local quantities/P&L only from confirmed fills. Show an explicit reconciliation blocker. Do not assume that a zero position proves a particular exit price, and do not submit replacement exposure while uncertain.

Source: `broker.py::DhanLiveBroker.reconcile`; `runner.py::_reconcile_positions`.

### 8. Diagnostic logging is unnecessarily large and synchronous — medium/high

**Confirmed:** About 80% of historical audit events are queue-full messages. Event writes take the store lock and open/commit a SQLite connection. Repeated warnings during overload amplify load. No event-retention/aggregation job was found.

**Already deployed:** Queue-full warning throttling.

**Fix:** Aggregate repeated diagnostics with first/last timestamps and counts. Use a bounded asynchronous diagnostic writer. Preserve durable order intents, fills and position transitions synchronously; do not weaken order-audit durability to speed up ordinary logging. Archive older diagnostics off-session under an explicit retention policy. Keep trade/fill history intact.

Source: `store.py::event`, `_connect`, `save_day`; database event counts.

### 9. Useful database indexes are missing — medium

**Confirmed:** Only primary-key autoindexes exist. Query plans show filtered event scans and a date-filtered trade scan with a temporary sort. An unfiltered latest-events query can still use efficient rowid traversal; not every scan means all 1.4 million rows are read.

**Fix:** Add indexes based on measured production queries: strategy/event timestamp or strategy/event ID, trade date/strategy/entry time, and unresolved intent status/time. Benchmark representative dashboard and reconciliation reads first. Run schema migration and any archive/compaction outside trading hours after backup.

Source: `store.py::status`; production `sqlite_master` and `EXPLAIN QUERY PLAN`.

### 10. Data health measures arrival better than consumption — high, partly fixed

**Confirmed:** The watchdog uses feed-thread arrival timestamps. The original card combined fresh global LTPs with stale strategy state. The earlier duplicate N2 status definition also hid ATM fields.

**Already deployed:** ATM status merge, queue depth, clearer failed/waiting cells, ST values and quote/feed blockers.

**Remaining fix:** Show feed age, consumer age, finalized candle close time, evaluation time and request latency separately. Use a common evaluation snapshot for the four checks, entry eligibility and displayed contract. Display the final blocker, including funds, risk, reconciliation, pause or scheduled retry—not just index alignment.

### 11. Only two scheduled flat-entry attempts per minute — medium, policy limitation

**Confirmed in code:** N2 evaluates at/after +3 and +6 seconds, with two attempts per minute. If authoritative candles/quotes or another safety gate recover later, the strategy may wait until the next minute. This is not proof that every apparent signal was missed.

**Fix:** Keep completed-candle semantics but allow bounded retries when missing prerequisites become ready during that candle. Cache the evaluated candle/signal identity and use an idempotent order-attempt record. Prevent duplicate submissions and do not trade retrospectively from a stale signal.

Source: `index_consensus_worker.py::scheduled_finalized_evaluation`.

### 12. Initial entry and replenishment have different conditions — policy inconsistency to resolve

**Confirmed in code:** Initial N2 entry checks the index pair plus selected-option green and opposite-option red. Its current-alignment replenishment branch checks 5m/3m direction and selected-option green but does not require the opposite-option condition. Its selected candle check also lacks the same tight age bound used for initial option confirmation.

**Fix:** Define whether replenishment must satisfy all four conditions. If so, use one shared entry predicate for initial entries and adds, with consistent candle freshness and contract identity. Report any deliberate difference explicitly on the card.

Source: `nifty_st_worker.py::partial_reentry_uses_current_alignment`; `index_consensus_worker.py::_partial_reentry_conditions`.

### 13. Retrace and late-session policy need explicit display — medium

**Confirmed:** Nonzero retrace percentage takes precedence over stored points. It is a percentage of the full option peak premium, not peak profit. The peak now resets at the latest confirmed entry/add/reentry, while a partial exit alone preserves it. Today's three later retrace exits show that path did execute after deployment.

**Additional code finding:** After 15:15, `on_tick()` takes the late-session branch before the normal retrace branch, retaining the hard-stop check and using the configured late-session exit. This is an intentional policy path, but differs from an unrestricted “whichever exit hits first” expectation.

**Fix:** Use an explicit retrace mode (off/points/percentage), show current reference high and exact trigger premium, and decide whether retrace should remain active after 15:15. Avoid silently changing the late-session strategy during a reliability patch.

Source: `index_consensus_worker.py::on_tick`, `modify_retrace_points`; `session_exits.py`.

### 14. Restarts and rejection pauses explain some inactivity — confirmed behaviour

**Confirmed:** Four startup-pause events occurred today. Restarts deliberately pause strategies and start them in paper mode; funds rejection can require explicit resume. A deployment can therefore leave a healthy bot inactive if restoration is not completed.

**Fix:** Persist a pre-deployment operating-state snapshot and use an explicit deployment restoration checklist. Display pause reason and last mode change prominently. Do not automatically resume after a genuine operational halt, uncertain execution or user pause.

Source: `runner.py::_pause_all_after_restart`; today's startup/funds-pause events.

### 15. Instrumented evidence is incomplete — medium/high

**Confirmed:** Order intents and fills exist, but there is no durable, compact record for every entry decision and prerequisite transition. Some low-level broker intents are attributed to GLOBAL or a generic worker while high-level intents identify N2. This makes complete missed-signal reconstruction difficult.

**Fix:** Record one decision on candle change or blocker transition: strategy, contract IDs, candle timestamps, four checks, quote age, feed/consumer health, risk/funds result, attempt ID and broker outcome. Standardize strategy/trade/correlation attribution across layers. Aggregate unchanged blockers rather than logging every tick.

### 16. Capacity margin is limited — supporting risk, not a proven root cause

**Confirmed:** The host has approximately 0.9 GiB RAM; the service used approximately 483 MiB, and swap was in use. Disk had substantial free space. No memory exhaustion or peak intraday resource trace was established in this audit.

**Fix:** Bound subscription/history/cache growth and collect intraday RSS, swap activity, CPU, disk-commit latency and queue lag. Size the host from replay/load-test measurements after eliminating duplicated work. Increasing hardware alone would not correct blocking I/O, reconciliation or sizing defects.

## Recommended implementation order

1. Separate history/REST/diagnostic work from the tick/exit path; add consumer-lag safety and decision tracing.
2. Implement incremental shared histories and subscription ownership/eviction.
3. Correct broker reconciliation and introduce coordinated funds reservations.
4. Make dashboard reads snapshot-only and unify the entry/readiness predicate.
5. Add measured indexes and off-session diagnostic archival.
6. Resolve replenishment, retry-window and late-session/retrace policy differences explicitly.

## Verification required before calling the system reliable

- Replay a high-volume session with all intended strategies, repeated strike changes and dashboard polling. Record oldest-event age and throughput; verify every needed exit tick and order update is processed.
- Inject delayed/failed REST responses and 429/authentication errors. Tick/exit handling must remain responsive while entries correctly pause.
- Test simultaneous entries/adds/manual orders competing for funds, broker rejections, partial fills and uncertain outcomes without duplicate exposure.
- Test delayed broker position snapshots and external exits; reconcile quantities and P&L from confirmed attributable fills.
- Verify initial entry and replenishment use the agreed predicates, and verify restart/pause restoration without overriding user halts.
- Compare displayed ST values with the exact same completed instrument/timeframe candles. A forming live-chart candle can legitimately disagree; that alone is not an indicator-calculation bug.

The audit identifies confirmed failures and code-level risks. It cannot assign a definitive cause to every visually observed missed signal without the decision trace proposed above. No further fixes were applied during this audit.
