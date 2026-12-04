from datetime import date, datetime, time
import queue
from types import SimpleNamespace
import time as time_module

import pytest

from quick_scalp_live.broker import PaperBroker
from quick_scalp_live.runner import IST, TradingBot
from quick_scalp_live.store import StateStore
from quick_scalp_live.telegram import TelegramBot
from quick_scalp_live.workers import ExistingStrategyWorker, VwmaStrategyWorker


def test_market_event_batch_keeps_every_tick_and_order_in_order(monkeypatch):
    bot = object.__new__(TradingBot)
    bot.events = queue.Queue()
    expected = [('tick', price) for price in (100, 120, 95, 110)] + [('order', 'fill')]
    for item in expected:
        bot.events.put(item)
    observed = []
    bot._dispatch = lambda kind, value: observed.append((kind, value))
    monkeypatch.setattr('quick_scalp_live.runner.time_module.monotonic', lambda: 0)
    assert bot._process_market_events() == len(expected)
    assert observed == expected
    assert bot.events.empty()


def test_subscription_pruning_keeps_premium_order_strikes(monkeypatch):
    """N2 TRADE mode buys the ~Rs200 strike while signalling on ATM/ITM. Pruning used
    to drop that strike 30 s after selection, so its quote went stale forever."""
    from quick_scalp_live.models import Instrument
    def inst(security_id):
        return Instrument(security_id, 'NSE_FNO', 'OPTIDX', 'X' + security_id)
    atm_call, atm_put, prem_call, prem_put, gone = (inst(s) for s in ('1', '2', '3', '4', '5'))
    worker = SimpleNamespace(call=atm_call, put=atm_put, contracts={}, position=None,
                             extra_market_instruments=lambda: [prem_call, prem_put], candles={}, _quotes={})
    replaced, events = [], []
    bot = object.__new__(TradingBot)
    bot.prepared = True
    bot._all_workers = lambda: (worker,)
    bot.manual_positions = None
    bot.live_broker = SimpleNamespace(_order_updates={})
    bot._subscribed_instruments = {i.security_id: i for i in (atm_call, atm_put, prem_call, prem_put, gone)}
    bot._unused_subscriptions = {'5': -100.0}            # unused for well over 30 s
    bot.market_feed = SimpleNamespace(replace_instruments=lambda items: replaced.append(
        sorted(i.security_id for i in items)))
    bot.latest_prices, bot._completed_candle_cache = {}, {}
    bot.rest = SimpleNamespace()
    bot.store = SimpleNamespace(event=lambda *args, **kwargs: events.append(args))
    monkeypatch.setattr('quick_scalp_live.runner.time_module.monotonic', lambda: 1000.0)
    bot._prune_subscriptions()
    assert replaced == [['1', '2', '3', '4']]             # only the stale extra was dropped
    assert set(bot._subscribed_instruments) == {'1', '2', '3', '4'}


def test_option_deltas_come_from_the_chain_for_subscribed_contracts(monkeypatch):
    from datetime import date as day
    from quick_scalp_live.models import Instrument
    expiry = day(2026, 11, 17)
    ce = Instrument('45396', 'NSE_FNO', 'OPTIDX', 'CE', 25250, 'CALL', expiry, 65)
    pe = Instrument('45405', 'NSE_FNO', 'OPTIDX', 'PE', 25400, 'PUT', expiry, 65)
    chains = []

    class Rest:
        def fresh_option_chain(self, exp, index_id, segment):
            chains.append((exp, index_id, segment))
            return {'25250.000000': {'ce': {'security_id': 45396, 'greeks': {'delta': 0.5321}, 'implied_volatility': 11.2}},
                    '25400.000000': {'pe': {'security_id': 45405, 'greeks': {'delta': -0.4012}}},
                    '25500.000000': {'ce': {'security_id': 99999, 'greeks': {'delta': 0.2}}}}

    class Now:                                     # runs the lookup inline
        def submit(self, fn):
            from concurrent.futures import Future
            future = Future(); future.set_result(fn()); return future

    clock = [1000.0]
    monkeypatch.setattr('quick_scalp_live.runner.time_module.monotonic', lambda: clock[0])
    bot = object.__new__(TradingBot)
    bot.credentials_ready, bot.operational_halted, bot.rest = True, False, Rest()
    bot._greeks_executor, bot._option_greeks, bot._greeks_future, bot._greeks_checked = Now(), {}, None, 0.0
    bot._subscribed_instruments = {i.security_id: i for i in (ce, pe)}
    bot.settings = SimpleNamespace(nifty_security_id='13', sensex_security_id='51')
    bot.latest_prices = {'13': 25323.1, '51': 83000.0}
    bot._refresh_option_greeks()           # starts the lookup
    bot._refresh_option_greeks()           # harvests it (and is throttled for 30 s)
    assert chains == [(expiry, '13', 'IDX_I')]
    snapshot = bot._greeks_snapshot()
    assert snapshot['45396']['delta'] == 0.5321 and snapshot['45396']['iv'] == 11.2
    assert snapshot['45405']['delta'] == -0.4012 and '99999' not in snapshot
    assert bot._trade_market_context('NIFTY_N23_INDEX_CONSENSUS', '45396') == {'index_price': 25323.1, 'delta': 0.5321}
    assert bot._trade_market_context('SENSEX_EXISTING', '1')['index_price'] == 83000.0
    clock[0] += 200                           # stale deltas are neither shown nor recorded
    assert bot._greeks_snapshot() == {} and bot._trade_market_context('EXISTING', '45396')['delta'] is None


def test_open_position_exit_edits_are_audited_with_old_and_new_values(tmp_path):
    from quick_scalp_live.models import Position
    store = StateStore(tmp_path / 'state.sqlite3')
    opened = datetime.now(IST).replace(microsecond=0)
    position = Position('T9', 'CALL', '45406', 'CE', 25400, 195, 3, 78.25, 78.25, 0, 0.05, opened,
                        strategy_id='NIFTY_N25_INDEX_CONSENSUS',
                        exit_plan={'exit_rule': 'INDEX_ST_3M', 'target_enabled': False, 'retrace_percent': 20})
    store.record_entry(position, 'live')
    worker = SimpleNamespace(strategy_id='NIFTY_N25_INDEX_CONSENSUS', position=position, mode='live')
    bot = object.__new__(TradingBot)
    bot.store = store
    bot._all_workers = lambda: (worker,)
    bot.control_events = queue.Queue()

    def handle(action, payload):
        if payload.get('command') == 'trail':
            position.exit_plan['exit_rule'] = payload['mode']
        return {'ok': True}
    bot._handle_control = handle

    for payload in ({'command': 'trail', 'id': 'NIFTY_N25_INDEX_CONSENSUS', 'mode': 'HELD_ST_1M'},
                    {'command': 'pause', 'id': 'NIFTY_N25_INDEX_CONSENSUS'}):       # changes nothing
        reply = queue.Queue()
        bot.control_events.put(('deployment_control', payload, reply))
        bot._drain_controls()
        assert reply.get_nowait()['ok']
    edits = store.exit_edits(start_day=opened.date().isoformat())
    assert list(edits) == ['T9'] and len(edits['T9']) == 1
    assert edits['T9'][0]['action'] == 'deployment_control:trail'
    assert edits['T9'][0]['changes'] == {'exit_rule': ['INDEX_ST_3M', 'HELD_ST_1M']}
    assert bot._open_position_edits()['T9'][0]['changes']['exit_rule'][1] == 'HELD_ST_1M'
    restarted = object.__new__(TradingBot)                     # seeded from the event log
    restarted.store, restarted._all_workers = store, (lambda: (worker,))
    assert restarted._open_position_edits()['T9'][0]['action'] == 'deployment_control:trail'
    logged = store.trade_log(start=opened.date().isoformat())[0]
    assert logged['exit_edits'][0]['changes'] == {'exit_rule': ['INDEX_ST_3M', 'HELD_ST_1M']}


def test_floating_peak_is_kept_per_mode_and_survives_a_restart(tmp_path, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr('quick_scalp_live.runner.time_module.monotonic', lambda: clock[0])
    store = StateStore(tmp_path / 'state.sqlite3')
    day = date(2026, 11, 17)

    def bot():
        b = object.__new__(TradingBot)
        b.store = store
        return b

    def pnl(live_open, live_count, paper_open=0.0, paper_count=0):
        return {'live': {'open_pnl': live_open, 'open_count': live_count},
                'paper': {'open_pnl': paper_open, 'open_count': paper_count}}

    first = bot()
    for value in (1200.0, 3400.0, 2837.0):
        values = pnl(value, 2)
        first._track_floating_peaks(day, values)
    assert values['live']['open_pnl_peak'] == 3400.0 and values['paper']['open_pnl_peak'] is None
    flat = pnl(0.0, 0)
    first._track_floating_peaks(day, flat)
    assert flat['live']['open_pnl_peak'] == 3400.0           # flat moments do not lower or reset it
    clock[0] += 31
    first._track_floating_peaks(day, pnl(3500.0, 1))         # saved (30 s throttle)
    restarted = bot()
    values = pnl(-200.0, 1)
    restarted._track_floating_peaks(day, values)
    assert values['live']['open_pnl_peak'] == 3500.0
    next_day = pnl(150.0, 1)
    restarted._track_floating_peaks(date(2026, 11, 18), next_day)
    assert next_day['live']['open_pnl_peak'] == 150.0


def test_booked_and_after_charges_peaks_are_kept_and_survive_a_restart(tmp_path, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr('quick_scalp_live.runner.time_module.monotonic', lambda: clock[0])
    store = StateStore(tmp_path / 'state.sqlite3')
    day = date(2026, 11, 19)

    def bot():
        b = object.__new__(TradingBot)
        b.store = store
        return b

    first = bot()
    for booked, after in ((-1098.0, 900.0), (2400.0, 2100.0), (293.0, 1398.0)):
        values = {'live': {'realized_pnl': booked, 'open_count': 0}}
        account = {'approx_pnl_after_charges': after, 'error': None}
        first._track_floating_peaks(day, values)
        first._track_after_charges_peak(day, account)
    assert values['live']['realized_pnl_peak'] == 2400.0
    assert account['approx_pnl_after_charges_peak'] == 2100.0
    errored = {'approx_pnl_after_charges': 9999.0, 'error': 'Dhan funds unavailable'}
    first._track_after_charges_peak(day, errored)
    assert errored['approx_pnl_after_charges_peak'] == 2100.0     # a failed snapshot never sets a peak
    pending = {'approx_pnl_after_charges': None, 'error': None}
    first._track_after_charges_peak(day, pending)
    assert pending['approx_pnl_after_charges_peak'] == 2100.0

    clock[0] += 31
    first._track_floating_peaks(day, {'live': {'realized_pnl': 293.0, 'open_count': 0}})   # saved
    restarted = bot()
    values = {'live': {'realized_pnl': 0.0, 'open_count': 0}}
    account = {'approx_pnl_after_charges': 10.0, 'error': None}
    restarted._track_floating_peaks(day, values)
    restarted._track_after_charges_peak(day, account)
    assert values['live']['realized_pnl_peak'] == 2400.0
    assert account['approx_pnl_after_charges_peak'] == 2100.0
    tomorrow = {'live': {'realized_pnl': -50.0, 'open_count': 0}}
    restarted._track_floating_peaks(date(2026, 11, 20), tomorrow)
    assert tomorrow['live']['realized_pnl_peak'] == -50.0


def test_open_position_low_and_high_are_seeded_from_history_and_dropped_when_closed():
    from datetime import timedelta
    from quick_scalp_live.models import Candle, Instrument, Position
    opened = datetime.now(IST).replace(second=20, microsecond=0) - timedelta(minutes=10)
    position = Position('T1', 'CALL', '45396', 'CE', 25250, 65, 1, 120.0, 130.0, 0, 0.05, opened,
                        last_price=121.0, highest_price=126.0)
    minute = opened.replace(second=0)
    bars = [Candle('45396', minute + timedelta(minutes=i), 120, 120 + i, 118 - i / 10, 120, 1) for i in range(1, 6)]
    starts = []

    class Rest:
        _history_service = object()
        def cached_intraday(self, instrument, start, end):
            starts.append(start)
            return [bar for bar in bars if bar.timestamp >= start]

    worker = SimpleNamespace(position=position)
    bot = object.__new__(TradingBot)
    bot._all_workers = lambda: (worker,)
    bot.rest = Rest()
    bot._subscribed_instruments = {'45396': Instrument('45396', 'NSE_FNO', 'OPTIDX', 'CE')}
    bot._track_position_extremes(datetime.now(IST))
    record = bot._extremes['T1']
    assert starts == [minute + timedelta(minutes=1)]          # only bars wholly after the entry
    assert record['low'] == pytest.approx(117.5) and record['high'] == 126.0 and record['seeded']
    assert bot._extreme_by_sec == {'45396': [record]}
    worker.position = None
    bot._track_position_extremes(datetime.now(IST))
    assert bot._extremes == {} and bot._extreme_by_sec == {}


def test_queue_overflow_requires_backfill_and_limits_error_writes(monkeypatch):
    bot = object.__new__(TradingBot)
    bot.events = queue.Queue(maxsize=1)
    bot.events.put(('tick', 1))
    bot.prepared = True
    bot.feed_safe = True
    bot.needs_backfill = False
    events = []
    bot.store = SimpleNamespace(event=lambda *args, **kwargs: events.append(args))
    monkeypatch.setattr('quick_scalp_live.runner.time_module.monotonic', lambda: 1)
    for _ in range(10):
        bot._enqueue('tick', 2)
    assert not bot.feed_safe
    assert bot.needs_backfill
    assert len(events) == 1


def bare_bot(tmp_path):
    bot = object.__new__(TradingBot)
    bot.settings = SimpleNamespace(
        mode="paper", lots=1, max_loss_per_trade=1000.0,
        target_points=10.0, existing_strategy_enabled=True,
        existing_strategy_product_type="INTRADAY",
        vwma_enabled=False, vwma_product_type="MARGIN",
        entry_start=time(9, 17), entry_end=time(15, 14), square_off=time(15, 15),
        vwma_entry_start=time(9, 31), vwma_entry_end=time(14, 59),
        vwma_mandatory_exit_time=time(15, 10),
        vwma_nifty_security_id="13", vwma_nifty_exchange_segment="IDX_I",
        nifty_security_id="13", nifty_exchange_segment="IDX_I", nifty_instrument_type="INDEX",
        vwma_orb_minutes=5, vwma_enable_orb_filter=True, vwma_length=20,
        vwma_enable_fixed_target=True, vwma_entry_lots=2, vwma_partial_exit_lots=1,
        vwma_max_trades_per_day=2, vwma_max_consecutive_losses=2,
        vwma_max_daily_loss_rupees=None,
        live_confirmation="I_UNDERSTAND_REAL_ORDERS",
    )
    bot.store = StateStore(tmp_path / "state.sqlite3")
    bot.paper_broker = PaperBroker()
    bot.live_broker = PaperBroker()
    bot.broker = bot.paper_broker
    bot.telegram = TelegramBot("", "", lambda: {}, lambda a, p: {})
    bot.existing_worker = ExistingStrategyWorker(
        bot.settings, bot.store, bot.broker, bot.telegram,
        live_broker=bot.live_broker, paper_broker=bot.paper_broker
    )
    bot.vwma_worker = VwmaStrategyWorker(
        bot.settings, bot.store, bot.broker, bot.telegram,
        live_broker=bot.live_broker, paper_broker=bot.paper_broker
    )
    bot.strategy = bot.existing_worker.strategy
    bot.risk = bot.existing_worker.risk
    bot.latest_prices = {}
    bot.trading_date = None
    bot.order_feed = None
    bot.market_feed = SimpleNamespace(connected=False)
    bot.feed_safe = False
    bot.needs_backfill = False
    return bot


def test_dashboard_settings_update_future_trade_values_and_persist(tmp_path):
    bot = bare_bot(tmp_path)
    result = bot._handle_control("settings", {
        "lots": 2, "target_points": 12.5})
    assert result["ok"]
    assert bot.runtime_lots == 2
    assert bot.risk.max_loss_per_trade == 0
    assert bot.store.load_runtime_settings("paper")["target_points"] == 12.5


def test_zerodha_rollout_preflight_keeps_dhan_for_market_data_only():
    bot = object.__new__(TradingBot)
    bot.rest = SimpleNamespace(profile=lambda: {
        "dhanClientId": "CLIENT", "tokenValidity": "valid",
        "dataPlan": "active", "activeSegment": "D"})
    bot.settings = SimpleNamespace(
        client_id="CLIENT", mode="live", existing_strategy_product_type="INTRADAY",
        vwma_enabled=True, vwma_product_type="MARGIN")
    bot.existing_worker = SimpleNamespace(mode="live", execution_broker="dhan")
    bot.broker_selection = SimpleNamespace(enabled=True)
    assert bot.preflight()["client_id"] == "CLIENT"


def test_restart_restores_live_mode_for_worker_that_owns_saved_open_position():
    bot = object.__new__(TradingBot)
    worker = SimpleNamespace(
        strategy_id="NIFTY_INDEX_CONSENSUS", mode="paper", selected=[])
    worker.set_mode = lambda mode: (
        worker.selected.append(mode), setattr(worker, "mode", mode))[-1]
    bot._all_workers = lambda: (worker,)
    bot.store = SimpleNamespace(load_day=lambda trading_date, mode, strategy_id: {
        "position": object() if (trading_date, mode, strategy_id) == (
            date(2026, 10, 29), "live", "NIFTY_INDEX_CONSENSUS") else None})

    bot._restore_live_modes_for_open_positions(date(2026, 10, 29))

    assert worker.mode == "live"
    assert worker.selected == ["live"]


def test_account_snapshot_uses_trade_statement_charges_not_utilized_margin(tmp_path):
    bot = object.__new__(TradingBot)
    bot.store = StateStore(tmp_path / "charges.sqlite3")
    bot._account_snapshot_at = 0.0
    bot._account_snapshot = {}
    bot._estimated_charges = None
    bot._charges_trading_date = datetime.now(IST).date().isoformat()
    bot._charges_captured_at = None
    bot._charges_source = "NOT_CHECKED"
    bot._charges_checked_at = 0.0
    bot.rest = SimpleNamespace(
        fund_limits=lambda: {"availableBalance": 50000, "utilizedAmount": 867},
        positions=lambda: [{"netQty": 0, "realizedProfit": 417.75}],
        trade_history=lambda start, end, page: ([{
            "brokerageCharges": 20, "stt": 12, "serviceTax": 3.6,
            "exchangeTransactionCharges": 4, "sebiTax": .1, "stampDuty": 2.8,
        }] if page == 0 else []))

    flat = bot._dhan_account_snapshot()
    assert flat["estimated_charges"] == pytest.approx(42.5)
    assert flat["approx_pnl_after_charges"] == pytest.approx(375.25)
    assert not flat["has_open_positions"]

    bot._account_snapshot_at = time_module.monotonic() - 11
    bot._charges_checked_at = time_module.monotonic() - 301
    bot.rest = SimpleNamespace(
        fund_limits=lambda: {"availableBalance": 45000, "utilizedAmount": 5000},
        positions=lambda: [{"netQty": 65, "realizedProfit": 417.75,
                            "unrealizedProfit": 100}],
        trade_history=lambda start, end, page: ([{
            "brokerageCharges": 40, "stt": 15, "serviceTax": 7.2,
            "exchangeTransactionCharges": 5, "sebiTax": .2, "stampDuty": 4,
        }] if page == 0 else []))
    opened = bot._dhan_account_snapshot()
    assert opened["estimated_charges"] == pytest.approx(71.4)
    assert opened["approx_pnl_after_charges"] == pytest.approx(446.35)
    assert opened["has_open_positions"]
    assert bot.store.load_runtime_settings(
        "global", strategy_id="GLOBAL_CHARGES")["estimated_charges"] == pytest.approx(71.4)


def test_account_snapshot_estimates_option_charges_while_statement_lags(tmp_path):
    bot = object.__new__(TradingBot)
    bot.store = StateStore(tmp_path / "estimated-charges.sqlite3")
    bot._account_snapshot_at = bot._charges_checked_at = 0.0
    bot._account_snapshot = {}
    bot._estimated_charges = None
    bot._charges_trading_date = datetime.now(IST).date().isoformat()
    bot._charges_captured_at = None
    bot._charges_source = "NOT_CHECKED"
    today = datetime.now(IST).date().isoformat()
    trades = [
        dict(orderId='B1', drvOptionType='NA', exchangeSegment='NSE_FNO',
             tradingSymbol='NIFTY-Nov2026-22800-CE',
             transactionType='BUY', tradedQuantity=65, tradedPrice=100),
        dict(orderId='S1', drvOptionType='NA', exchangeSegment='NSE_FNO',
             tradingSymbol='NIFTY-Nov2026-22800-CE',
             transactionType='SELL', tradedQuantity=65, tradedPrice=110),
    ]
    bot.rest = SimpleNamespace(
        fund_limits=lambda: {"availableBalance": 50000, "utilizedAmount": 0},
        positions=lambda: [{"netQty": 0, "realizedProfit": 650}],
        trade_history=lambda *args: [],
        orders=lambda: [{"orderStatus": "TRADED", "exchangeTime": today + " 10:00:00"}],
        trade_book=lambda: trades)

    snapshot = bot._dhan_account_snapshot()

    assert snapshot['estimated_charges'] == TradingBot._estimate_intraday_option_charges(trades)
    assert snapshot['estimated_charges'] > 0
    assert snapshot['approx_pnl_after_charges'] == pytest.approx(
        650 - snapshot['estimated_charges'])
    assert snapshot['charges_source'] == 'ESTIMATED_DHAN_TRADE_BOOK'


def test_dashboard_dhan_pnl_is_manual_plus_live_algo():
    account = TradingBot._dashboard_dhan_account(
        {"overall_pnl": 17174.50, "estimated_charges": 2348.00},
        algo_pnl=6943.25, manual_pnl=5008.50)
    assert account["broker_reported_pnl"] == 17174.50
    assert account["overall_pnl"] == 11951.75
    assert account["approx_pnl_after_charges"] == 9603.75


def test_status_uses_dhan_pnl_to_reconcile_manual_residual(tmp_path):
    bot = bare_bot(tmp_path)
    bot.credentials_ready = False
    bot._account_snapshot = {
        "overall_pnl": -30587.25, "estimated_charges": 8217,
        "available": 30881.28, "error": None,
    }
    bot.manual_positions = SimpleNamespace(status=lambda: {"total_pnl": -90000})
    bot.store.pnl_by_mode = lambda day: {
        "live": {"realized_pnl": -12000, "open_pnl": 0, "trade_count": 1, "open_count": 0},
        "paper": {"realized_pnl": 0, "open_pnl": 0, "trade_count": 0, "open_count": 0},
    }
    result = bot.status()
    assert result["manual_positions"]["order_book_total_pnl"] == -90000
    assert result["manual_positions"]["total_pnl"] == -18587.25
    assert result["manual_positions"]["pnl_source"] == "DHAN_ACCOUNT_RESIDUAL"
    assert result["dhan_account"]["overall_pnl"] == -30587.25
    assert result["dhan_account"]["approx_pnl_after_charges"] == -38804.25


def reset_bot(tmp_path):
    bot = bare_bot(tmp_path)
    bot.sensex_existing_worker = bot.sensex_vwma_worker = None
    bot._all_workers = lambda: (bot.existing_worker, bot.vwma_worker)
    return bot


def test_strategy_reset_preserves_counts_and_does_not_pause_other_strategy(tmp_path):
    bot = reset_bot(tmp_path)
    worker = bot.existing_worker
    worker.strategy.legs["CALL"] = SimpleNamespace(trade_count=2, pending=True, used=True)
    result = bot._handle_control("exit_and_reset", {"strategy_id": worker.strategy_id})
    assert result["ok"]
    assert worker.manual_paused
    assert not bot.vwma_worker.manual_paused
    assert worker.strategy.legs["CALL"].trade_count == 2
    assert not worker.strategy.legs["CALL"].pending
    assert not worker.strategy.legs["CALL"].used


def test_all_strategy_reset_pauses_all_and_reports_unknown_strategy(tmp_path):
    bot = reset_bot(tmp_path)
    assert bot._handle_control("exit_and_reset", {"strategy_id": "ALL"})["ok"]
    assert all(w.manual_paused for w in bot._all_workers())
    assert bot._handle_control("exit_and_reset", {"strategy_id": "TYPO"})["status_code"] == 404


def test_emergency_halt_stops_inputs_mutes_alerts_and_resume_keeps_pause(tmp_path):
    bot = bare_bot(tmp_path)
    bot.sensex_existing_worker = bot.sensex_vwma_worker = None
    bot.settings.allow_parallel_strategy_positions = True
    bot.settings.allow_opposite_strategy_positions = False
    bot.settings.global_max_daily_loss_rupees = None
    bot.global_pnl_lock = None
    bot.global_pnl_lock_triggered = False
    bot.operational_halted = False
    bot._restart_paused_strategy_ids = set()
    calls = []
    bot.market_feed = SimpleNamespace(
        stop=lambda: calls.append('market_stop'),
        start=lambda: calls.append('market_start'))
    bot.order_feed = SimpleNamespace(
        stop=lambda: calls.append('order_stop'),
        start=lambda: calls.append('order_start'))
    bot.rest = SimpleNamespace(profile=lambda: {'dhanClientId': 'ok'})
    result = bot._emergency_halt()
    assert result['ok'] and bot.operational_halted and bot.telegram.muted
    assert calls == ['order_stop', 'market_stop']
    assert all(worker.manual_paused for worker in bot._all_workers())
    assert bot.check_can_enter('EXISTING', 'CALL') == (False, 'OPERATIONAL_HALT_ACTIVE')
    result = bot._resume_monitoring()
    assert result['ok'] and not bot.operational_halted and not bot.telegram.muted
    assert calls[-2:] == ['market_start', 'order_start']
    assert all(worker.manual_paused for worker in bot._all_workers())


def test_clear_state_requires_halt_confirmation_and_flat_broker(tmp_path):
    bot = bare_bot(tmp_path)
    bot.operational_halted = False
    assert bot._clear_bot_state('CLEAR BOT STATE')['status_code'] == 409
    bot.operational_halted = True
    assert bot._clear_bot_state('wrong')['status_code'] == 422
    bot.rest = SimpleNamespace(
        positions=lambda: [{'netQty': 65}], orders=lambda: [])
    result = bot._clear_bot_state('CLEAR BOT STATE')
    assert result['status_code'] == 409 and '1 open position' in result['error']
    bot.rest = SimpleNamespace(
        positions=lambda: [], orders=lambda: [{'orderStatus': 'PENDING'}])
    result = bot._clear_bot_state('CLEAR BOT STATE')
    assert result['status_code'] == 409 and '1 active order' in result['error']


def test_reset_does_not_clear_hidden_persisted_position(tmp_path):
    from datetime import datetime
    from quick_scalp_live.models import Position
    bot = reset_bot(tmp_path)
    pos = Position("HIDDEN", "CALL", "123", "NIFTY CALL", 25000,
                   65, 1, 100, 110, 90, .05, datetime.now())
    bot.store.record_entry(pos, "live")
    result = bot._handle_control("exit_and_reset", {"strategy_id": "EXISTING"})
    assert not result["ok"]
    assert "HIDDEN" in result["error"]
    assert bot.store.open_trade_ids("EXISTING") == ["HIDDEN"]
    assert bot.existing_worker.manual_paused


def test_pause_persists_and_stale_day_lock_does_not_block_resume(tmp_path):
    bot = bare_bot(tmp_path)
    assert bot._handle_control("pause", {})["ok"]
    assert bot.manual_paused
    assert bot.store.load_runtime_settings("paper")["manual_paused"] is True

    bot.strategy.day_locked = True
    result = bot._handle_control("resume", {})
    assert result["ok"]
    assert not bot.manual_paused


def test_cross_strategy_settings_apply_and_persist(tmp_path):
    bot = bare_bot(tmp_path)
    bot.settings.allow_parallel_strategy_positions = True
    bot.settings.allow_opposite_strategy_positions = False

    result = bot._handle_control("cross_strategy_settings", {
        "allow_parallel_strategy_positions": False,
        "allow_opposite_strategy_positions": True,
    })

    assert result["ok"] is True
    assert bot.settings.allow_parallel_strategy_positions is False
    assert bot.settings.allow_opposite_strategy_positions is True
    assert bot.store.load_runtime_settings(
        "global", strategy_id="GLOBAL") == {
            "allow_parallel_strategy_positions": False,
            "allow_opposite_strategy_positions": True,
            "global_max_daily_loss_rupees": None,
        }


def test_runner_mode_controls(tmp_path):
    bot = bare_bot(tmp_path)
    res1 = bot._handle_control("existing_set_mode", {"mode": "live"})
    assert res1["ok"] is True
    assert bot.existing_worker.mode == "live"

    res2 = bot._handle_control("vwma_set_mode", {"mode": "live"})
    assert res2["ok"] is False
    assert res2["status_code"] == 410
    assert bot.vwma_worker.mode == "paper"

    status = bot.status()
    assert status["existing_mode"] == "live"
    assert "vwma_mode" not in status


def test_paper_exit_can_target_one_strategy_without_touching_live_positions():
    class Worker:
        def __init__(self, strategy_id, mode):
            self.strategy_id = strategy_id
            self.mode = mode
            self.position = SimpleNamespace(last_price=105.0, entry_price=100.0)
            self.close_calls = []

        def close(self, *args):
            self.close_calls.append(args)
            self.position = None

    selected = Worker("NIFTY_VWMA", "paper")
    other_paper = Worker("NIFTY_MA_CROSSOVER", "paper")
    live = Worker("SENSEX_VWMA", "live")
    bot = object.__new__(TradingBot)
    bot.existing_worker = Worker("EXISTING", "paper")
    bot.sensex_existing_worker = Worker("SENSEX_EXISTING", "paper")
    bot._all_workers = lambda: (
        bot.existing_worker, selected, other_paper,
        bot.sensex_existing_worker, live)
    events = []
    bot.store = SimpleNamespace(event=lambda *args, **kwargs: events.append((args, kwargs)))

    result = bot._handle_control(
        "exit_paper_positions", {"strategy_id": "NIFTY_VWMA"})

    assert result["ok"] is True
    assert result["exited"] == ["NIFTY_VWMA"]
    assert selected.position is None
    assert other_paper.position is not None
    assert live.position is not None
    assert len(selected.close_calls) == 1


def test_exit_all_positions_preserves_strategy_pause_state():
    class Worker:
        def __init__(self, strategy_id, paused):
            self.strategy_id = strategy_id
            self.manual_paused = paused
            self.position = SimpleNamespace(last_price=105.0, entry_price=100.0)

        def close(self, *args):
            self.position = None

    existing = Worker("EXISTING", True)
    vwma = Worker("NIFTY_VWMA", False)
    bot = object.__new__(TradingBot)
    bot.existing_worker = existing
    bot.vwma_worker = vwma
    bot.sensex_existing_worker = None
    bot._all_workers = lambda: (existing, vwma)
    bot.store = SimpleNamespace(event=lambda *args, **kwargs: None)

    result = bot._handle_control("emergency_exit_all", {})

    assert result["ok"]
    assert result["exited"] == ["EXISTING", "NIFTY_VWMA"]
    assert existing.manual_paused is True
    assert vwma.manual_paused is False


def test_trade_specific_live_exit_rejects_stale_click_and_confirms_close():
    class Worker:
        def __init__(self):
            self.strategy_id = "NIFTY_VWMA"
            self.mode = "live"
            self.position = SimpleNamespace(
                trade_id="current-trade", last_price=105.0, entry_price=100.0)
            self.close_calls = []

        def close(self, *args):
            self.close_calls.append(args)
            self.position = None

    worker = Worker()
    bot = object.__new__(TradingBot)
    bot.existing_worker = bot.sensex_existing_worker = None
    bot._all_workers = lambda: (worker,)
    events = []
    bot.store = SimpleNamespace(
        event=lambda *args, **kwargs: events.append((args, kwargs)))

    stale = bot._handle_control("exit_live_position", {
        "strategy_id": worker.strategy_id, "trade_id": "old-trade"})
    assert stale["status_code"] == 409
    assert worker.position is not None

    result = bot._handle_control("exit_live_position", {
        "strategy_id": worker.strategy_id, "trade_id": "current-trade"})
    assert result["ok"] is True
    assert worker.position is None
    assert worker.close_calls == [("Dashboard Manual Exit", 105.0)]
    assert events[-1][0][1] == "DASHBOARD_MANUAL_EXIT_CONFIRMED"


def test_clear_stale_position_requires_broker_flat_and_no_active_order(tmp_path):
    from datetime import datetime
    from threading import RLock
    from quick_scalp_live.models import Position
    from quick_scalp_live.store import StateStore

    position = Position('stale-trade', 'CALL', '123', 'OPTION', 25000, 65, 1,
                        100, 110, 90, .05, datetime.now(IST),
                        strategy_id='NIFTY_INDEX_CONSENSUS')
    class Worker:
        strategy_id = 'NIFTY_INDEX_CONSENSUS'
        mode = 'live'
        manual_paused = False
        closing = True
        _target_reentry = True
        lock = RLock()
        strategy = None
        def __init__(self): self.position = position
        def set_phase(self, phase, message=''): self.phase, self.message = phase, message
    class Rest:
        position_qty = 65
        active = False
        def positions(self):
            return [dict(securityId='123', productType='INTRADAY', netQty=self.position_qty)]
        def orders(self):
            return ([dict(securityId='123', productType='INTRADAY', orderStatus='PENDING',
                          orderId='ACTIVE')] if self.active else [])
    worker, rest = Worker(), Rest()
    store = StateStore(tmp_path/'stale.sqlite3')
    store.record_entry(position, 'live')
    store.save_day(position.opened_at.date(), 'live', strategy_id=worker.strategy_id,
                   used_sides=set(), realized_pnl=0, day_locked=False,
                   position=position)
    bot = object.__new__(TradingBot)
    bot._all_workers = lambda: (worker,)
    bot.rest, bot.store = rest, store
    bot._save_worker_state = lambda item: None
    payload = dict(strategy_id=worker.strategy_id, trade_id=position.trade_id,
                   confirmation='CLEAR STALE ORDER')
    assert bot._handle_control('clear_stale_position', payload)['status_code'] == 409
    rest.position_qty, rest.active = 0, True
    assert bot._handle_control('clear_stale_position', payload)['status_code'] == 409
    rest.active = False
    result = bot._handle_control('clear_stale_position', payload)
    assert result['ok']
    assert worker.position is None and worker.manual_paused and not worker.closing
    with store._connect() as db:
        trade = dict(db.execute('SELECT * FROM trades WHERE trade_id=?',
                                (position.trade_id,)).fetchone())
    assert trade['status'] == 'CLOSED'
    assert trade['exit_price'] is None
    assert 'broker-flat' in trade['exit_reason']


def test_position_profit_target_is_trade_specific_and_triggers_at_threshold():
    position = SimpleNamespace(trade_id="profit-trade", exit_plan={},
                               unrealized_pnl=1500.0)
    worker = SimpleNamespace(strategy_id="PROFIT_STRATEGY", position=position)
    bot = object.__new__(TradingBot)
    bot._all_workers = lambda: (worker,)
    bot._save_worker_state = lambda item: None
    events = []
    bot.store = SimpleNamespace(
        event=lambda *args, **kwargs: events.append((args, kwargs)))
    closes = []
    def close(item, reason):
        closes.append((item.strategy_id, reason))
        item.position = None
        return True
    bot._close_worker = close
    bot.global_pnl_lock = None

    result = bot._handle_control("position_pnl_target", {
        "strategy_id": worker.strategy_id, "threshold": 2000})
    assert result["ok"] and not closes
    assert position.exit_plan["pnl_target_rupees"] == 2000

    position.unrealized_pnl = 2000
    bot._enforce_pnl_locks()
    assert closes == [(worker.strategy_id, "Position Profit P/L Target")]
    assert events[-1][0][1] == "POSITION_PNL_TARGET_TRIGGERED"


def test_position_profit_target_validation_and_disable():
    position = SimpleNamespace(trade_id="profit-trade", exit_plan={},
                               unrealized_pnl=100.0)
    worker = SimpleNamespace(strategy_id="PROFIT_STRATEGY", position=position)
    bot = object.__new__(TradingBot)
    bot._all_workers = lambda: (worker,)
    bot._save_worker_state = lambda item: None
    bot._enforce_pnl_locks = lambda: None
    for value in (-1, float("nan"), float("inf"), "bad"):
        result = bot._handle_control("position_pnl_target", {
            "strategy_id": worker.strategy_id, "threshold": value})
        assert result["status_code"] == 422
    position.exit_plan["pnl_target_rupees"] = 2000
    assert bot._handle_control("position_pnl_target", {
        "strategy_id": worker.strategy_id, "threshold": 0})["ok"]
    assert "pnl_target_rupees" not in position.exit_plan


@pytest.mark.parametrize('net,open_position,error,expected', [
    (20000, False, None, False), (20000.01, False, None, True),
    (25000, True, None, False), (-25000, False, None, False),
    (25000, False, 'Broker unavailable', False),
    (None, False, None, False), (float('nan'), False, None, False),
    (float('inf'), False, None, False), (25000, None, None, False),
])
def test_closed_profit_halt_requires_flat_valid_net_profit(tmp_path, net, open_position, error, expected):
    bot = reset_bot(tmp_path)
    bot._account_snapshot_at = 0
    bot.operational_halted = False
    calls = []
    bot._dhan_account_snapshot = lambda **kwargs: dict(
        approx_pnl_after_charges=net, has_open_positions=open_position,
        error=error, estimated_charges=500)
    def halt(reason='Emergency Halt pressed'):
        calls.append('halt')
        assert 'Profit halt' in reason and '20,000' in reason
        bot.operational_halted = True
    bot._emergency_halt = halt
    assert bot._enforce_closed_profit_halt() is expected
    assert calls == (['halt'] if expected else [])
    if expected:
        assert bot._enforce_closed_profit_halt()
        assert calls == ['halt']


def policy_bot(tmp_path):
    bot = reset_bot(tmp_path)
    for name, value in (("allow_parallel_strategy_positions", True), ("allow_opposite_strategy_positions", False),
                        ("global_max_daily_loss_rupees", None)):
        setattr(bot.settings, name, value)
    bot.global_pnl_lock, bot.global_pnl_lock_triggered = None, False
    return bot


@pytest.mark.parametrize('threshold,net,expected', [(30000, 25000, False), (30000, 30000.5, True), (None, 99999, False)])
def test_profit_halt_threshold_is_configurable_and_can_be_disabled(tmp_path, threshold, net, expected):
    bot = policy_bot(tmp_path)
    bot._account_snapshot_at = 0
    bot.operational_halted = False
    result = bot._handle_control('cross_strategy_settings', {'closed_profit_halt_rupees': threshold})
    assert result['ok'] and bot.closed_profit_halt_rupees == threshold
    bot._dhan_account_snapshot = lambda **kwargs: dict(
        approx_pnl_after_charges=net, has_open_positions=False, error=None, estimated_charges=500)
    halted = []
    bot._emergency_halt = lambda reason='': halted.append(reason)
    bot._enforce_closed_profit_halt()
    assert bool(halted) is expected
    saved = bot.store.load_runtime_settings('global', strategy_id='GLOBAL')
    assert saved['closed_profit_halt_rupees'] == threshold                 # kept across restarts


@pytest.mark.parametrize('bad', [-5, 'abc', float('nan')])
def test_profit_halt_threshold_rejects_bad_values(tmp_path, bad):
    bot = policy_bot(tmp_path)
    before = getattr(bot, 'closed_profit_halt_rupees', 20000.0)
    result = bot._handle_control('cross_strategy_settings', {'closed_profit_halt_rupees': bad})
    assert result['ok'] is False and result['status_code'] == 422
    assert getattr(bot, 'closed_profit_halt_rupees', 20000.0) == before


def test_closed_profit_halt_waits_for_tracked_live_position(tmp_path):
    bot = reset_bot(tmp_path)
    bot._account_snapshot_at = 0
    bot.existing_worker.mode = 'live'
    bot.existing_worker.strategy.position = SimpleNamespace(trade_id='OPEN')
    bot._dhan_account_snapshot = lambda **kwargs: pytest.fail('Must wait for confirmed close')
    assert not bot._enforce_closed_profit_halt()


def test_closed_profit_halt_refreshes_account_before_entry(tmp_path):
    bot = reset_bot(tmp_path)
    bot._account_snapshot_at = 0
    calls = []
    def snapshot(**kwargs):
        calls.append(kwargs)
        return dict(approx_pnl_after_charges=100, has_open_positions=False, error=None)
    bot._dhan_account_snapshot = snapshot
    assert not bot._enforce_closed_profit_halt(before_entry=True)
    assert calls == [dict(force_refresh=True)]


def test_market_data_watchdog_grace_and_strategy_scoped_block(monkeypatch):
    bot = object.__new__(TradingBot)
    index = SimpleNamespace(security_id='13', symbol='NIFTY', instrument_type='INDEX')
    call = SimpleNamespace(security_id='101', symbol='NIFTY CALL', instrument_type='OPTIDX')
    n2 = SimpleNamespace(strategy_id='NIFTY_INDEX_CONSENSUS', position=None,
                         mode='live', manual_paused=False, spot=index,
                         contracts={}, call=call, put=None)
    unrelated = SimpleNamespace(strategy_id='SENSEX_INDEX_CONSENSUS', position=None,
                                mode='live', manual_paused=False,
                                spot=SimpleNamespace(security_id='51', symbol='SENSEX',
                                                     instrument_type='INDEX'),
                                contracts={}, call=None, put=None)
    bot._all_workers = lambda: (n2, unrelated)
    bot.market_feed = SimpleNamespace(
        last_tick_at={}, last_tick_timestamp={},
        resubscribe=lambda instruments: True, force_reconnect=lambda: None)
    bot.store = SimpleNamespace(event=lambda *args, **kwargs: None)
    bot._last_data_health_check = 0
    bot._data_health_started_at = 90
    bot._last_instrument_resubscribe = {}
    bot._data_health_counters = dict(
        stale_incidents=0, resubscriptions=0, reconnects=0, recoveries=0)
    bot.data_degraded = False
    bot.last_stale_reconnect = 100

    monkeypatch.setattr('quick_scalp_live.runner.time_module.monotonic', lambda: 100)
    bot._market_data_watchdog(datetime.now(IST))
    assert bot._data_health['state'] == 'HEALTHY'
    assert {item['state'] for item in bot._data_health['instruments'].values()} == {'WAITING'}

    # After the startup grace, only strategies that depend on a missing feed
    # are blocked. An unrelated strategy can continue when its own feed recovers.
    bot.market_feed.last_tick_at['51'] = 120
    monkeypatch.setattr('quick_scalp_live.runner.time_module.monotonic', lambda: 121)
    bot._market_data_watchdog(datetime.now(IST))
    assert bot._data_health['state'] == 'DEGRADED'
    assert bot._strategy_data_degraded('NIFTY_INDEX_CONSENSUS')
    assert not bot._strategy_data_degraded('SENSEX_INDEX_CONSENSUS')


def test_unused_supertrend_workers_can_be_disabled_but_open_positions_stay_managed():
    bot = object.__new__(TradingBot)
    bot.settings = SimpleNamespace()  # flags absent -> every strategy stays enabled
    bot.nifty_st_arm_worker = SimpleNamespace(position=None)
    bot.sensex_index_consensus_worker = SimpleNamespace(position=None)
    assert bot._st_arm_active and bot._sensex_st_active

    bot.settings = SimpleNamespace(nifty_st_arm_enabled=False, sensex_st_enabled=False)
    assert not bot._st_arm_active and not bot._sensex_st_active

    # A restored live position must never be orphaned by the opt-out flag.
    bot.nifty_st_arm_worker.position = object()
    bot.sensex_index_consensus_worker.position = object()
    assert bot._st_arm_active and bot._sensex_st_active


def test_day_high_and_low_of_total_pnl_are_tracked_with_times(tmp_path, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr('quick_scalp_live.runner.time_module.monotonic', lambda: clock[0])
    store = StateStore(tmp_path / 'state.sqlite3')
    bot = object.__new__(TradingBot)
    bot.store = store
    day = date(2026, 11, 19)
    for total in (0.0, 1500.0, -400.0, 900.0):
        values = {'live': {'realized_pnl': 0.0, 'open_count': 1, 'open_pnl': total, 'total_pnl': total}}
        bot._track_floating_peaks(day, values)
    live = values['live']
    assert (live['total_pnl_high'], live['total_pnl_low']) == (1500.0, -400.0)
    assert live['total_pnl_high_at'] and live['total_pnl_low_at']
    clock[0] += 31
    bot._track_floating_peaks(day, values)                    # saved
    again = object.__new__(TradingBot)
    again.store = store
    values = {'live': {'realized_pnl': 0.0, 'open_count': 0, 'total_pnl': 100.0}}
    again._track_floating_peaks(day, values)
    assert (values['live']['total_pnl_high'], values['live']['total_pnl_low']) == (1500.0, -400.0)


def test_previous_session_pnl_is_not_today_before_the_first_fill(tmp_path, monkeypatch):
    # 20 Nov: before the first fill Dhan still listed 19 Nov's closed positions
    # (+9,085.75), which became the day's after-charges peak and the halt's input.
    clock = [1000.0]
    monkeypatch.setattr('quick_scalp_live.runner.time_module.monotonic', lambda: clock[0])
    bot = object.__new__(TradingBot)
    bot.store = StateStore(tmp_path / "stale.sqlite3")
    bot._account_snapshot_at = 0.0
    bot._account_snapshot = {}
    bot._estimated_charges = None
    bot._charges_trading_date = datetime.now(IST).date().isoformat()
    bot._charges_captured_at = None
    bot._charges_source = "NOT_CHECKED"
    bot._charges_checked_at = 0.0
    today = datetime.now(IST).date().isoformat()
    orders = []
    bot.rest = SimpleNamespace(
        fund_limits=lambda: {"availableBalance": 50000, "utilizedAmount": 0},
        positions=lambda: [{"netQty": 0, "realizedProfit": 9085.75}],
        trade_history=lambda *args: [],
        orders=lambda: list(orders),
        trade_book=lambda: [])
    before = bot._dhan_account_snapshot()
    assert before["overall_pnl"] == 0.0 and before["approx_pnl_after_charges"] == 0.0
    # the first fill of the day: Dhan's own figure is used from then on
    orders.append({"orderStatus": "TRADED", "exchangeTime": today + " 09:16:47"})
    clock[0] += 16
    after = bot._dhan_account_snapshot(force_refresh=True)
    assert after["overall_pnl"] == pytest.approx(9085.75)
    # an unreadable order book keeps Dhan's figure, as before
    fresh = object.__new__(TradingBot)
    fresh.__dict__.update({k: v for k, v in bot.__dict__.items() if not k.startswith('_traded_today')})
    fresh._account_snapshot_at = 0.0
    fresh.rest = SimpleNamespace(**{**bot.rest.__dict__, 'orders': lambda: (_ for _ in ()).throw(RuntimeError('down'))})
    assert fresh._dhan_account_snapshot(force_refresh=True)["overall_pnl"] == pytest.approx(9085.75)


def test_stale_saved_after_charges_peak_is_reseeded_from_the_day_high(tmp_path, monkeypatch):
    store = StateStore(tmp_path / 'peaks.sqlite3')
    day = date(2026, 11, 20)
    store.save_runtime_settings('global', {
        'day': day.isoformat(), 'peaks': {'live': 5806.5}, 'booked': {'live': 1483.25},
        'total': {'live': {'high': 3749.5, 'high_at': '2026-11-20T10:01:14+05:30', 'low': -4483.5, 'low_at': None}},
        'after_charges': 9085.75}, strategy_id='GLOBAL_FLOATING_PEAK')
    bot = object.__new__(TradingBot)
    bot.store = store
    account = {'approx_pnl_after_charges': -1935.0, 'estimated_charges': 521.23, 'error': None}
    bot._track_after_charges_peak(day, account)
    assert account['approx_pnl_after_charges_peak'] == pytest.approx(3749.5 - 521.23)
    values = {'live': {'realized_pnl': -1136.0, 'open_count': 1, 'open_pnl': -296.0, 'total_pnl': -1432.0}}
    bot._track_floating_peaks(day, values)
    assert values['live']['open_pnl_peak'] == 5806.5 and values['live']['realized_pnl_peak'] == 1483.25


def test_after_charges_peak_ignores_the_previous_session_before_the_open(tmp_path):
    # 1 Dec 2026: the service ran overnight and a 01:38 snapshot still carried 30 Nov's
    # ~Rs20,229 after charges, which became 1 Dec's header peak.
    store = StateStore(tmp_path / 'peaks.sqlite3')
    day = date(2026, 12, 1)
    bot = object.__new__(TradingBot)
    bot.store = store
    overnight = {'approx_pnl_after_charges': 20228.75, 'estimated_charges': 640.0, 'error': None}
    bot._track_after_charges_peak(day, overnight, now=datetime(2026, 12, 1, 1, 38, tzinfo=IST))
    assert overnight['approx_pnl_after_charges_peak'] is None
    morning = {'approx_pnl_after_charges': -28.83, 'estimated_charges': 28.83, 'error': None}
    bot._track_after_charges_peak(day, morning, now=datetime(2026, 12, 1, 9, 20, tzinfo=IST))
    assert morning['approx_pnl_after_charges_peak'] == -28.83


def test_a_peak_saved_before_the_pre_open_fix_is_dropped(tmp_path):
    store = StateStore(tmp_path / 'peaks.sqlite3')
    day = date(2026, 12, 1)
    store.save_runtime_settings('global', {
        'day': day.isoformat(), 'peaks': {}, 'booked': {'live': 0.0},
        'total': {'live': {'high': 0.0, 'high_at': None, 'low': 0.0, 'low_at': None}},
        'after_charges': 20228.75, 'after_charges_v': 2}, strategy_id='GLOBAL_FLOATING_PEAK')
    bot = object.__new__(TradingBot)
    bot.store = store
    account = {'approx_pnl_after_charges': -28.83, 'estimated_charges': 28.83, 'error': None}
    bot._track_after_charges_peak(day, account, now=datetime(2026, 12, 1, 9, 30, tzinfo=IST))
    assert account['approx_pnl_after_charges_peak'] == -28.83     # 0 live high less charges
