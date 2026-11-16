# Dashboard UI review — 2 November 2026

The served dashboard (`quick_scalp_live/dashboard.html`) is the source of truth. Its root-level copy (`dashboard_ui.html`) must be identical; the syntax check now detects drift.

Changes:

- Separate account metrics and operational controls; responsive position summaries, strategy cards and wider exit-setting fields.
- Consistent light/dark presentation, visible keyboard focus, named trade filters and clearer full-position Exit buttons.
- Preserve open settings, drafts and focus during ticks. Match forms by action rather than their changing positions in the DOM. Hidden refresh copies cannot steal focus or close visible settings.
- Refresh quotes, lot limits and clean settings while editing; remove rows for closed trades.
- Ignore older status responses that arrive after a newer request. Show failed refreshes clearly.
- Recover from invalid/unavailable browser theme storage and block duplicate form submissions while saving.

Validation uses synthetic positions and mocked requests; no broker orders were sent. Browser checks cover 390, 768, 1024, 1440 and 1900 pixel widths, manual target submission, algo drafts, open settings over 30 ticks, live quote updates, closed trades, changing lot limits, stale responses, duplicate submits and theme switching. Desktop/mobile screenshots are under `review_artifacts/ui-review/`.

Run the Node checks in `deployment/check_dashboard_syntax.cjs`, `check_dashboard_views.cjs`, `check_position_drafts.cjs`, `check_position_refresh.cjs`, `check_manual_trades.cjs`, `check_card_layout.cjs` and `check_nifty_st_ui.cjs`. Browser checks are `check_manual_refresh_browser.cjs` and `check_dashboard_usability.cjs`; they require Playwright and installed Microsoft Edge. Set `PLAYWRIGHT_MODULE` to a module path if Playwright is outside the normal Node resolution path.

This review updates dashboard files and checks only. Trading strategies and broker execution code are unchanged. Live deployment and service restart have not been performed.
