# Admin & Governance

Open **Admin & Governance** from the trading dashboard, or use `/admin` on the
same authenticated dashboard address. The page uses the existing dashboard
credentials. It does not create a separate public administration service.

## Performance boundaries

- Page reads serialize an already-published snapshot. They do not call the
  broker, download candles, calculate indicators or alter trading state.
- Operational jobs have a single background worker, reject overlap and have a
  five-second action cooldown.
- Database backup, archive preview and archive application are available only
  after 15:30 IST with operational halt active. Monitoring cannot resume while
  one of these jobs is queued or running.
- Live ticks remain ordered. Consumer lag is measured from enqueue time rather
  than the exchange's last-trade timestamp. Entry checks reject excessive lag.
- Network failures still cause entries to wait. This is intentional; a healthy
  page or four green conditions do not override execution safety.

## Approved defaults

| Setting | Default |
|---|---|
| Routine diagnostic retention | 2 days |
| Maximum consumer lag for entries | 10 seconds |
| Incremental candle correction overlap | 2 minutes |
| N2 flat-entry retry spacing | 3 seconds |
| N2 attempts per completed minute | 10 |
| N2 replenishment | Aligned index 3m and fresh selected-option 1m green |
| N2 retrace after 15:15 | Active alongside late-session exits |

Initial entries retain the four-condition gate. The replenishment policy is the
separate two-condition policy explicitly selected by the operator. Existing
percentage sizing and whole-lot limits remain. N2 / Sensex ST and Quick Scalp
size and check entries from premium against balance only; other strategies'
broker margin estimates can reduce affordable size or defer an order.

## Buttons

- **Validate credentials:** read-only validation; does not resume or reconnect.
- **Check broker positions:** compares broker quantities with tracked algo and
  manual quantities. Shows differences without selling or clearing anything.
- **Refresh candles:** requests background refreshes for current subscriptions.
- **Reconnect feed:** validates credentials and starts feed recovery. It does
  not change card mode or resume individually paused strategies. Requires that
  operational monitoring is already running.
- **Create database backup:** full SQLite backup after the maintenance checks.
- **Preview archive:** shows eligible routine diagnostic rows without deletion.
- **Archive old diagnostics:** full backup, gzip export, re-read verification,
  SHA-256 manifest, then transactional deletion of the exported eligible rows.

Trade history, order intents, fills and non-diagnostic audit events remain in
the live database. Backups and archives live under `runtime/archives`; completed
jobs provide authenticated download links. Archival makes database pages
reusable; it does not run VACUUM or promise that the physical database file
shrinks immediately.

The page does not offer blind order retries, forced position reconciliation,
trade deletion or a bypass for operational halt. A broker/local mismatch with
no attributable fill remains blocked for review.

## Release validation

Regression coverage includes asynchronous histories and margin checks,
reservation retention across stale account requests, authenticated admin
routes, verified archival, protection against monitoring during maintenance,
tick ordering, confirmed-fill reconciliation, approved N2 reentry/retrace
behaviour and desktop/mobile UI checks. Live-market latency still needs to be
observed on the next session; off-hours tests cannot guarantee broker response
times or exchange connectivity.
