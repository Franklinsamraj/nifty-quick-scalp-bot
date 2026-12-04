# Reliability release — 11 November 2026

Deployed after market close. Production service start: 18:28:55 IST.

## Changes

- Funds reservations reconcile on every completed account snapshot, including
  while a position is held. Previously this happened only during entry sizing.
- A settled purchase releases its reservation only from a newer matching broker
  position snapshot: increased net quantity or cumulative buy quantity. Cumulative
  purchases also cover a completed entry/exit between snapshots. Removed the
  temporary 60-second release and unrelated balance-drop heuristic. Unknown buys
  remain reserved. Instrument identity includes exchange and product.
- Multi-contract history backfill retains the morning name-collision fix, now
  covered by regression tests for both cached and direct history paths.
- Backfill exceptions retain the entry block and retry at five-second intervals
  without terminating the service. Recovery state/error is exposed in status.
- Successful controls persist selected live/paper modes across restarts. Open
  live position recovery still overrides that selection where required.
- Unexpected restarts still require explicit entry resumption. The dashboard now
  identifies this pause. This release does not introduce automatic live resumption.
- Expired credentials block new entries explicitly. Dashboard notices identify
  upcoming expiry, recovery failures, and funds waiting for broker reconciliation.
- Added capture/restore/verify and independent broker preflight scripts for
  after-hours deployments. Restoration verifies mode-specific settings before
  enabling a strategy and compares all captured settings afterward.

## Validation

- 260 focused Python tests passed in a new production-based isolated checkout.
- Full suite: 889 passed; one construction test failed because config.yaml was
  omitted from the isolated checkout. After adding the fixture, that test passed.
  Total: 890 passing tests across those runs.
- Python compilation, dashboard JavaScript syntax, existing control/render tests,
  and targeted readiness-notice tests passed for both HTML copies.
- Full Playwright browser/layout check was unavailable because the local
  Playwright module is not installed. No full-session soak has been performed
  on this release; after-hours checks cannot establish next-session feed quality.

## Verified production state

- All seven captured strategy configurations matched after restoration.
- N2: live, unpaused. Other six strategies, including Nifty Quick Scalp: paper,
  paused. These are the user's preserved selections, not recommended allocations.
- Broker: zero open positions, zero active orders. Budget: zero reservations.
- Four historical GLOBAL PUT audit records retain UNKNOWN status but record
  explicit HTTP 400 "Nothing To Modify" rejections from October. They were not
  changed or cleared. No unresolved entry submissions were found by preflight.
- No automatic service restarts after deployment at the verification check.
- Token expiry at verification: 12 November 2026, 09:15 IST. Renewal is required
  before the next trading session. The release does not renew broker credentials.

## Deployment artifacts on AWS

- Code backup: /tmp/nqs-before-reliability-20261111.tar.gz
- Captured selections: /tmp/nqs-reliability-state-20261111.json
- Isolated validation checkout: /tmp/nqs-reliability-20261111.D4jkzC

For rollback, first inspect broker positions and active orders. Restore only the
five source files from the backup during a flat maintenance window, restart,
then restore and verify the captured selections. Never infer that an active
systemd process means strategies are enabled or credentials cover the session.
