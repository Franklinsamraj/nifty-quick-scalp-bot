"""N2 / Sensex ST: aligned completed index 5m/3m ST(21,1) arm, then option 1m confirmation.

The index comes from settings.index_name (NIFTY for N2, SENSEX for Sensex ST); strikes,
expiry (nearest weekly), lot size and exchange all follow those settings.
"""
from dataclasses import asdict
from datetime import date, datetime, time, timedelta
from types import SimpleNamespace
import math
import time as time_module
from .index_consensus_worker import IndexConsensusWorker
from .broker import round_to_tick
from . import profit_lock, sl_rules
from .indicators import supertrend_series
from .marketdata import aggregate_1m_to_5m
from .models import Instrument
from .trade_controls import flag, integer, positive
from .ma_worker import IST
from . import premium_strikes

# ATM: ATM +/- offset. PREMIUM: strike trading nearest a target premium. DELTA: strike whose
# |delta| is nearest a target (from the option chain's greeks).
STRIKE_MODES = ('ATM', 'PREMIUM', 'DELTA')
PICKED_STRIKE_MODES = ('PREMIUM', 'DELTA')
DEFAULT_TARGET_DELTA = 0.5
PREMIUM_USES = ('TRADE', 'BOTH')
PREMIUM_REFRESH_SECONDS = 60
# Strikes from ATM: +N = N strikes in the money, -N = N out of the money.
MAX_STRIKE_OFFSET = 10
MAX_TREND_ENTRIES = 50
NIFTY_SECURITY_ID = '13'
# Opt-in trailing exit: index 5m ST reversal while the index 15m ST agrees with the
# position, index 3m ST reversal while it does not. Re-chosen at every check.
ADAPTIVE_EXIT_RULE = 'INDEX_ST_ADAPTIVE_15M'
ADAPTIVE_ALIGNED_RULE = 'INDEX_ST_5M'
ADAPTIVE_UNALIGNED_RULE = 'INDEX_ST_3M'
# The default trail for N2 / Sensex ST: index 5m ST while the index 15m ST agrees with
# the position, 3m against it (user choice, 20 Nov 2026).
DEFAULT_EXIT_RULE = ADAPTIVE_EXIT_RULE
ADAPTIVE_MIGRATION_KEY = 'adaptive_exit_default_2026_11_20'


def migrate_to_adaptive_exit(store) -> list[str]:
    """One-time switch of saved N2 / Sensex ST index 3m / 5m exit rules to the adaptive rule.

    Covers every saved *_INDEX_CONSENSUS controls row (live and paper) and the params of
    active deployments. Other rules (held / opposite strike, 1m) are left alone, and so is the
    old Sensex S2 worker (SENSEX_INDEX_CONSENSUS), which has no adaptive rule. Open positions
    keep the rule in their own exit plan. Runs once; later explicit choices are never overridden.
    """
    done = store.load_runtime_settings('system', 'MIGRATIONS') or {}
    if done.get(ADAPTIVE_MIGRATION_KEY):
        return []
    simple = {'INDEX_ST_3M', 'INDEX_ST_5M'}
    changed = []
    for strategy_id, mode in store.runtime_settings_keys():
        if not strategy_id.endswith('_INDEX_CONSENSUS_CONTROLS') or strategy_id.startswith('SENSEX_INDEX_CONSENSUS'):
            continue
        saved = store.load_runtime_settings(mode, strategy_id) or {}
        if saved.get('exit_rule') in simple:
            changed.append(f"{strategy_id[:-len('_CONTROLS')]} {mode} {saved['exit_rule']}")
            saved.update(exit_rule=DEFAULT_EXIT_RULE, exit_rule_version=3)
            store.save_runtime_settings(mode, saved, strategy_id=strategy_id)
    registry = store.load_runtime_settings('system', 'DEPLOYMENTS')
    if registry and isinstance(registry.get('items'), list):
        touched = False
        for spec in registry['items']:
            params = spec.get('params') or {}
            if (spec.get('status') != 'retired' and spec.get('type') in ('N2', 'ST_SENSEX', 'ST3_NIFTY')
                    and params.get('exit_rule') in simple):
                params['exit_rule'], touched = DEFAULT_EXIT_RULE, True
        if touched:
            store.save_runtime_settings('system', registry, strategy_id='DEPLOYMENTS')
    done[ADAPTIVE_MIGRATION_KEY] = {'changed': changed}
    store.save_runtime_settings('system', done, strategy_id='MIGRATIONS')
    store.event('INFO', 'EXIT_RULE_DEFAULT_MIGRATED', rule=DEFAULT_EXIT_RULE, changed=changed)
    return changed
# Sensex ST: a monitored or order strike that has not ticked for this long, while the
# index and another of the worker's option contracts are ticking, is stale. It is
# skipped for the rest of the day and the side moves one strike in the money, again
# and again, until a strike that trades is found (at most this many strikes ITM).
STALE_STRIKE_SECONDS = 60
STALE_STRIKE_MAX_ITM_STEPS = 5
OPTION_FEED_ALIVE_SECONDS = 10


def instrument_to_dict(inst):
    value = asdict(inst)
    value['expiry'] = inst.expiry.isoformat() if inst.expiry else None
    return value


def instrument_from_dict(value):
    payload = dict(value)
    if payload.get('expiry'):
        payload['expiry'] = date.fromisoformat(str(payload['expiry']))
    return Instrument(**payload)


def funds_lots(available, percent, premium, lot_size):
    """Whole lots within the selected budget, reserving fees and price movement."""
    values = (float(available), float(percent), float(premium), float(lot_size))
    available, percent, premium, lot_size = values
    if not all(math.isfinite(value) for value in values) or premium <= 0 or lot_size <= 0:
        raise ValueError('Valid funds, premium and lot size are required')
    budget = max(0, available) * percent / 100
    return max(0, math.floor(max(0, budget - 50) / (premium * lot_size * 1.01)))


class NiftyStWorker(IndexConsensusWorker):
    scheduled_entry_only = True
    retrace_after_1515 = True
    lock_strikes_while_armed = False
    entry_timeframe_minutes = 5
    # Own-index ST(21,1) timeframes that must all agree before the option 1m pair is
    # checked. N2 / Sensex ST: 5m direction + 3m arm. NiftySt3mWorker drops the 5m.
    index_entry_timeframes = (5, 3)
    entry_window_start = time(9, 15)
    entry_window_end = time(15, 0)
    partial_reentry_minimum_points = 0
    partial_reentry_uses_current_alignment = True
    partial_reentry_timeframes = (3,)
    # Re-enter the exact confirmed partial-exit quantity.  Funds sizing applies
    # to a new position, not to restoration of a partial lot after its fresh
    # entry conditions pass.
    reentry_reconciles_configured_lots = False
    EXIT_RULES = set(IndexConsensusWorker.SIMPLE_ST_EXIT_RULES) | {ADAPTIVE_EXIT_RULE}
    LEGACY_RULES = {'NIFTY_TWO_OF_THREE_1M', 'PRIMARY_INDEX_3M', 'PRIMARY_INDEX_5M',
                    'HELD_OPTION', 'TWO_INDICES', 'ANY_INDEX'}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.index_key = str(getattr(self.settings, 'index_name', 'NIFTY')).upper()
        self.strategy_name = 'Sensex ST' if self.index_key == 'SENSEX' else 'Nifty ST'
        # Keep the existing strategy ID so settings, trades and risk state persist.
        self.indices = {self.index_key: self.nifty}
        # Sensex ST also needs Nifty 50 3m on the entry side (not 5m); exits
        # stay on the Sensex index alone.
        self.confirm_index_names = ('NIFTY',) if self.index_key == 'SENSEX' else ()
        for name in self.confirm_index_names:
            self.indices[name] = Instrument(NIFTY_SECURITY_ID, 'IDX_I', 'INDEX', 'NIFTY')
        self._premium_picks = {}
        self._premium_future = None
        self._premium_key = None
        self._premium_checked = 0.0
        self._premium_error = None
        self._trade_contracts = {}
        self.stale_strike_itm_fallback = self.index_key == 'SENSEX'
        self._reset_stale_strikes()

    def trade_controls(self):
        controls = super().trade_controls()
        saved = self.store.load_runtime_settings(self.mode, self.strategy_id + '_CONTROLS') or {}
        rule = saved.get('exit_rule', DEFAULT_EXIT_RULE)
        controls['exit_rule'] = rule if rule in self.EXIT_RULES else DEFAULT_EXIT_RULE
        controls['funds_percent'] = int(saved.get('funds_percent', 0))
        legacy_offset = int(saved.get('strike_offset', 0))
        controls['call_strike_offset'] = int(saved.get('call_strike_offset', legacy_offset))
        controls['put_strike_offset'] = int(saved.get('put_strike_offset', legacy_offset))
        mode = str(saved.get('strike_mode', 'ATM')).upper()
        controls['strike_mode'] = mode if mode in STRIKE_MODES else 'ATM'
        controls['target_premium'] = float(saved.get('target_premium', 200) or 200)
        controls['target_delta'] = float(saved.get('target_delta', DEFAULT_TARGET_DELTA) or DEFAULT_TARGET_DELTA)
        use = str(saved.get('premium_use', 'TRADE')).upper()
        controls['premium_use'] = use if use in PREMIUM_USES else 'TRADE'
        controls['option_3m_selected'] = bool(saved.get('option_3m_selected', False))
        controls['option_3m_opposite'] = bool(saved.get('option_3m_opposite', False))
        controls['runner'] = bool(saved.get('runner', False))
        controls['profit_lock_after'] = float(saved.get('profit_lock_after', 0) or 0)
        controls['profit_lock_points'] = float(saved.get('profit_lock_points', profit_lock.DEFAULT_LOCK))
        controls['sl_rule'] = str(saved.get('sl_rule') or 'POINTS')
        controls['sl_multiple'] = float(saved.get('sl_multiple') or sl_rules.DEFAULT_MULTIPLE)
        controls['max_trend_entries'] = int(saved.get('max_trend_entries') or 0)
        # Read by the entry gates (_option_3m_required).
        self._option_3m = (controls['option_3m_selected'], controls['option_3m_opposite'])
        return controls

    @staticmethod
    def _check_runner(values, previous):
        """Runner (deployment checkbox, off by default): n-1 lots book at the final target
        points and one lot rides to the exit rule. It replaces the other profit bookings."""
        value = lambda key: values.get(key, previous.get(key))
        lots = integer(value('entry_lots') or 0, 'Entry lots')
        funds = integer(value('funds_percent') or 0, 'Funds percent')
        if not funds and lots < 2:
            raise ValueError('Runner needs at least 2 lots (n-1 book at the target, 1 runs)')
        if not float(value('target_points') or 0) > 0:
            raise ValueError('Runner needs the target points: n-1 lots book there')
        if float(value('target_percent') or 0) > 0:
            raise ValueError('Runner uses target points, not target %')
        if int(value('partial_exit_lots') or 0) or value('exit_ladder'):
            raise ValueError('Runner replaces the partial exit and the ladder; clear them first')

    def start_exit_plan(self, pos):
        self._start_exit_plan(pos)
        controls = pos.exit_plan
        if not controls.get('runner'):
            return
        points = float(controls.get('target_points') or 0)
        if pos.lots >= 2 and points > 0:
            # n-1 lots at entry + T, the last lot rides to the exit rule (no final target).
            # Re-entered lots aim for their own fill + T (_complete_pending_partial_reentry).
            pos.exit_plan.update(
                partial_exit_lots=pos.lots - 1, partial_target_points=points,
                partial_exit_price=round_to_tick(pos.entry_price + points, pos.tick_size, 'up'),
                partial_exit_rule='OFF', target_enabled=False)
        else:
            # One lot (funds sizing): nothing to split, so it takes the plain target.
            pos.exit_plan['runner'] = False

    def _premium_mode(self, controls=None):
        """None, 'TRADE' (ATM/offset signal, picked-strike order) or 'BOTH' for PREMIUM/DELTA."""
        controls = controls or self.trade_controls()
        return controls['premium_use'] if controls['strike_mode'] in PICKED_STRIKE_MODES else None

    def update_trade_controls(self, values):
        previous = self.trade_controls()
        percent = integer(values.get('funds_percent', previous['funds_percent']),
                          'Funds percent (0 for fixed lots, 1–100 for funds sizing)', 0, 100)
        call_offset = integer(values.get('call_strike_offset', previous['call_strike_offset']),
                              'CE strike offset', -MAX_STRIKE_OFFSET, MAX_STRIKE_OFFSET)
        put_offset = integer(values.get('put_strike_offset', previous['put_strike_offset']),
                             'PE strike offset', -MAX_STRIKE_OFFSET, MAX_STRIKE_OFFSET)
        strike_mode = str(values.get('strike_mode', previous['strike_mode'])).upper()
        if strike_mode not in STRIKE_MODES:
            raise ValueError('Strike selection must be ATM, PREMIUM or DELTA')
        target_premium = positive(values.get('target_premium', previous['target_premium']),
                                  'Target premium')
        if not 5 <= target_premium <= 5000:
            raise ValueError('Target premium must be between 5 and 5000 rupees')
        try:
            target_delta = float(values.get('target_delta', previous['target_delta']))
        except (TypeError, ValueError):
            raise ValueError('Target delta must be a number between 0.05 and 0.95')
        if not 0.05 <= target_delta <= 0.95:
            raise ValueError('Target delta must be between 0.05 and 0.95')
        option_3m_selected = flag(values.get('option_3m_selected', previous['option_3m_selected']),
                                  'Armed strike 3m ST green')
        option_3m_opposite = flag(values.get('option_3m_opposite', previous['option_3m_opposite']),
                                  'Opposite strike 3m ST red')
        runner = flag(values.get('runner', previous['runner']), 'Runner')
        lock_after, lock_points = profit_lock.validated(
            values.get('profit_lock_after', previous['profit_lock_after']),
            values.get('profit_lock_points', previous['profit_lock_points']),
            values.get('target_points', previous['target_points']))
        if runner:
            self._check_runner(values, previous)
        max_trend_entries = integer(values.get('max_trend_entries', previous['max_trend_entries']),
                                    'Max entries per 5m trend (0 = no limit)', 0, MAX_TREND_ENTRIES)
        sl_rule, sl_multiple = sl_rules.validated(values.get('sl_rule', previous['sl_rule']),
                                                  values.get('sl_multiple', previous['sl_multiple']))
        if sl_rule != 'POINTS':
            values = {**values, 'sl_points': self._sl_from_rule(sl_rule, sl_multiple, values, previous)}
        premium_use = str(values.get('premium_use', previous['premium_use'])).upper()
        if premium_use not in PREMIUM_USES:
            raise ValueError('Picked strike use must be TRADE or BOTH')
        if strike_mode in PICKED_STRIKE_MODES and premium_use == 'TRADE':
            rules = (str(values.get('exit_rule', previous['exit_rule'])).upper(),
                     str(values.get('partial_exit_rule', previous['partial_exit_rule'])).upper())
            if any(rule.startswith(('HELD_', 'OPPOSITE_')) for rule in rules):
                raise ValueError(f'With the picked strike used only for the order, exits must follow '
                                 f'the {self.index_key.title()} index Supertrend (INDEX_ST_*), not held/opposite option rules')
        premium_changed = (strike_mode, target_premium, target_delta, premium_use) != (
            previous['strike_mode'], previous['target_premium'], previous['target_delta'], previous['premium_use'])
        offset_changed = (call_offset != previous['call_strike_offset'] or
                          put_offset != previous['put_strike_offset'] or premium_changed)
        self._updating_sizing = percent != previous['funds_percent'] or offset_changed
        try:
            result = super().update_trade_controls(values)
        finally:
            self._updating_sizing = False
        key = self.strategy_id + '_CONTROLS'
        saved = self.store.load_runtime_settings(self.mode, key) or {}
        saved['nifty_st_exit_default_version'] = 2
        saved.pop('strike_offset', None)
        saved.update(funds_percent=percent, call_strike_offset=call_offset,
                     put_strike_offset=put_offset, strike_mode=strike_mode,
                     target_premium=target_premium, target_delta=round(target_delta, 3), premium_use=premium_use,
                     option_3m_selected=option_3m_selected, option_3m_opposite=option_3m_opposite,
                     runner=runner, profit_lock_after=lock_after, profit_lock_points=lock_points,
                     sl_rule=sl_rule, sl_multiple=sl_multiple, max_trend_entries=max_trend_entries)
        if premium_changed:
            self._premium_picks, self._trade_contracts = {}, {}
            self._premium_checked, self._premium_future = 0.0, None
        self.store.save_runtime_settings(self.mode, saved, key)
        self.load_trade_controls()
        # Re-evaluate the selected offsets on the next flat refresh.
        if offset_changed and self.position is None:
            self._force_strike_refresh = True
            if self._rest is not None:
                try:
                    self.check_dynamic_strike_switch(
                        None, datetime.now(IST), self._rest, self.subscribe)
                except Exception as exc:
                    result['message'] = 'Offsets saved; monitored strikes waiting for data: ' + str(exc)
        elif offset_changed:
            self._force_strike_refresh = True
        result['settings'] = self.trade_controls()
        result.setdefault('message', 'Saved')
        if offset_changed and self._force_strike_refresh:
            result['message'] = ('Offsets saved; monitored strikes update when flat'
                                 if self.position else
                                 'Offsets saved; waiting for fresh index data to update monitored strikes')
        elif offset_changed:
            result['message'] = 'Offsets saved; monitored CE and PE updated from current ATM'
        return result

    update_runtime_settings = update_trade_controls

    def reset_day(self, trading_date):
        super().reset_day(trading_date)
        self._entry_times = None
        self._reset_stale_strikes()

    # ------------------------------------------------- stop-loss from a rule
    def current_dte(self):
        """Days to expiry of the contracts traded today, or None before they are known."""
        expiry = self.expiry or getattr(self, 'expiry_provider', lambda: None)()
        day = self.trading_date or datetime.now(IST).date()
        return (expiry - day).days if expiry is not None and expiry >= day else None

    def _sl_from_rule(self, rule, multiple, values, previous):
        number = lambda key: float(values.get(key, previous[key]) or 0)
        median = None
        if rule == 'MEDIAN_MOVE':
            median = sl_rules.median_best_move(self.store, self.index_key, self.current_dte(),
                                               self.trading_date)
        return sl_rules.points(rule, multiple, typed=number('sl_points'), median=median,
                               target_points=number('target_points'),
                               target_percent=number('target_percent'))

    def refresh_sl_from_data(self):
        """Recompute a MEDIAN_MOVE stop for today's days to expiry; used for the next entry.

        The last stop stays when there is no longer enough data: it never turns into "no SL"."""
        controls = self.trade_controls()
        if controls['sl_rule'] != 'MEDIAN_MOVE':
            return False
        old = controls['sl_points']
        try:
            self.update_trade_controls({})
        except ValueError as exc:
            self.store.event('WARNING', 'SL_FROM_DATA_KEPT', strategy_id=self.strategy_id,
                             sl_points=old, error=str(exc))
            return False
        new = self.trade_controls()['sl_points']
        if new != old:
            self.store.event('INFO', 'SL_FROM_DATA_UPDATED', strategy_id=self.strategy_id,
                             old=old, new=new, dte=self.current_dte())
        return new != old

    # ------------------------------------------------- entries per 5m trend
    def _index_trend_start(self):
        """(trend, when it started) of the own index's completed 5m ST (21,1), or (None, None).

        The start is the close of the 5m candle that turned the Supertrend."""
        raw = self.candles.get(self.nifty.security_id, [])
        fingerprint = (id(raw), len(raw), id(raw[-1]) if raw else None)
        cached = getattr(self, '_trend_start_cache', None)
        if cached is None or cached[0] != fingerprint:
            bars = aggregate_1m_to_5m(raw)
            trends = [trend for _, trend in supertrend_series(bars, 21, 1.0)]
            found = (None, None)
            if trends and trends[-1] in {'UP', 'DOWN'}:
                first = len(trends) - 1
                while first > 0 and trends[first - 1] == trends[-1]:
                    first -= 1
                found = (trends[-1], bars[first].timestamp + timedelta(minutes=5))
            cached = self._trend_start_cache = (fingerprint, found, raw)
        return cached[1]

    def _trend_grants(self):
        saved = self.store.load_runtime_settings(self.mode, self.strategy_id + '_TREND_GRANTS') or {}
        return [(datetime.fromisoformat(at), int(count)) for at, count in saved.get('grants', [])]

    def trend_entries(self, side=None):
        """Positions opened on ``side`` since the current 5m trend started, and how many are allowed.

        Counted from the trade records, so a restart or a corrected candle cannot lose the count.
        Lots a Runner buys back belong to their position and are not entries."""
        limit = self.trade_controls()['max_trend_entries']
        if not limit:
            return None
        trend, start = self._index_trend_start()
        side = side or {'UP': 'CALL', 'DOWN': 'PUT'}.get(trend)
        if getattr(self, '_entry_times', None) is None:
            day = self.trading_date or datetime.now(IST).date()
            self._entry_times = self.store.entry_times(day, self.strategy_id, self.mode)
        used = sum(1 for opened, at in self._entry_times
                   if opened == side and (start is None or self._ist(at) >= start))
        extra = sum(count for at, count in self._trend_grants() if start is not None and at >= start)
        return dict(limit=limit, extra=extra, allowed=limit + extra, used=used, side=side, trend=trend,
                    since=start.isoformat() if start else None)

    def _trend_limit_block(self, side):
        state = self.trend_entries(side)
        if state is None or state['used'] < state['allowed']:
            return None
        marker = (side, state['since'], state['allowed'])
        if marker != getattr(self, '_trend_limit_logged', None):
            self._trend_limit_logged = marker
            self.store.event('INFO', 'TREND_ENTRY_LIMIT_REACHED', strategy_id=self.strategy_id, **state)
        return f"TREND_LIMIT_{state['used']}_OF_{state['allowed']}_WAITING_FOR_A_NEW_5M_TREND"

    def allow_trend_entries(self, count=1):
        """Allow ``count`` more entries until the next 5m trend starts (dashboard override)."""
        count = integer(count, 'Extra entries', 1, MAX_TREND_ENTRIES)
        with self.lock:
            state = self.trend_entries()
            if state is None:
                raise ValueError('This strategy has no entry limit')
            if state['since'] is None:
                raise ValueError('The 5m trend is not known yet; try again after the next 5m candle')
            now = datetime.now(IST)
            grants = [(at, n) for at, n in self._trend_grants() if at.date() == now.date()] + [(now, count)]
            self.store.save_runtime_settings(
                self.mode, {'grants': [[at.isoformat(), n] for at, n in grants]},
                self.strategy_id + '_TREND_GRANTS')
            state = self.trend_entries()
            self.store.event('INFO', 'TREND_ENTRIES_ALLOWED', strategy_id=self.strategy_id,
                             count=count, **{k: state[k] for k in ('used', 'allowed', 'since')})
            return {'ok': True, 'message': f"{count} more allowed: {state['used']} of {state['allowed']} "
                                           'entries used until the next 5m trend'}

    def _after_entry_fill(self, *args, **kwargs):
        super()._after_entry_fill(*args, **kwargs)
        self._entry_times = None

    # ------------------------------------------------------- stale strikes
    def _reset_stale_strikes(self):
        self._stale_strikes = {'CALL': set(), 'PUT': set()}
        self._option_watch_since = {}

    def _itm_adjusted(self, side, strike, stale=None):
        """``strike`` moved in the money past the strikes marked stale today."""
        if strike is None:
            return None
        stale = (self._stale_strikes if stale is None else stale).get(side) or ()
        move = -self.settings.strike_step if side == 'CALL' else self.settings.strike_step
        for _ in range(STALE_STRIKE_MAX_ITM_STEPS):
            if strike not in stale:
                break
            strike += move
        return strike

    def _check_stale_strikes(self, now):
        """Mark a watched contract stale when it stops ticking; its side moves ITM."""
        if (not self.stale_strike_itm_fallback or now is None or not self.prepared
                or self.position is not None
                or getattr(self, '_strike_refresh_future', None) is not None):
            return
        if not time(9, 16) <= now.time() < time(15, 30):
            return
        index = self._quotes.get(self.nifty.security_id)
        if index is None or not 0 <= (now - index.timestamp).total_seconds() <= OPTION_FEED_ALIVE_SECONDS:
            return            # index feed is not live: no strike can be judged
        watched = [(side, inst, 'monitor') for side, inst in (('CALL', self.call), ('PUT', self.put)) if inst]
        watched += [(side, inst, 'order') for side, inst in self._trade_contracts.items() if inst]
        # A contract's grace period starts when it becomes watched (again).
        self._option_watch_since = since = {
            inst.security_id: self._option_watch_since.get(inst.security_id, now) for _, inst, _ in watched}
        session_open = now.replace(hour=9, minute=15, second=0, microsecond=0)

        def last_tick(inst):
            quote = self._quotes.get(inst.security_id)
            return getattr(quote, 'timestamp', None)

        alive = {inst.security_id for _, inst, _ in watched
                 if last_tick(inst) and 0 <= (now - last_tick(inst)).total_seconds() <= OPTION_FEED_ALIVE_SECONDS}
        for side, inst, use in watched:
            if inst.strike in self._stale_strikes[side] or not alive - {inst.security_id}:
                continue      # already skipped, or the option feed itself is quiet
            seen = max(t for t in (last_tick(inst), since[inst.security_id], session_open) if t)
            if (now - seen).total_seconds() < STALE_STRIKE_SECONDS:
                continue
            self._stale_strikes[side].add(inst.strike)
            tick = last_tick(inst)
            self.store.event('WARNING', 'STALE_STRIKE_MOVED_ITM', strategy_id=self.strategy_id,
                             side=side, use=use, strike=inst.strike, security_id=inst.security_id,
                             symbol=inst.symbol, last_tick=tick.isoformat() if tick else None,
                             next_strike=self._itm_adjusted(side, inst.strike))
            if use == 'monitor':
                self._force_strike_refresh = True
            else:
                self._premium_checked = 0.0          # re-resolve the order contract now

    def _selected_strikes(self, spot):
        call, put = self._base_strikes(spot)
        return self._itm_adjusted('CALL', call), self._itm_adjusted('PUT', put)

    def _base_strikes(self, spot):
        picks = self._premium_picks
        if (self._premium_mode() == 'BOTH' and picks.get('CALL') is not None
                and picks.get('PUT') is not None):
            return picks['CALL'], picks['PUT']
        step = self.settings.strike_step
        atm = math.floor((spot + step / 2) / step) * step
        controls = self.trade_controls()
        return (atm - controls['call_strike_offset'] * step,
                atm + controls['put_strike_offset'] * step)

    # ------------------------------------------------------ premium strikes
    def _extra_tick_ids(self):
        ids = super()._extra_tick_ids()
        ids.update(inst.security_id for inst in self._trade_contracts.values())
        return ids

    def extra_market_instruments(self):
        """Premium order strikes (TRADE mode) must stay subscribed: without this the
        runner's unused-subscription pruning dropped them ~30 s after selection, their
        quotes went stale and every TRADE-mode entry was skipped."""
        return [*super().extra_market_instruments(), *self._trade_contracts.values()]

    def check_dynamic_strike_switch(self, spot, now, rest, add):
        try:
            self._check_stale_strikes(now)
        except Exception as exc:   # the stale check must never break strike selection
            self.store.event('WARNING', 'STALE_STRIKE_CHECK_FAILED',
                             strategy_id=self.strategy_id, error=str(exc))
        try:
            self._premium_maintain(now, rest, add)
        except Exception as exc:   # premium lookup must never break the ATM path
            self._premium_error = str(exc)
        return super().check_dynamic_strike_switch(spot, now, rest, add)

    def _premium_maintain(self, now, rest, add):
        controls = self.trade_controls()
        use = self._premium_mode(controls)
        if use is None or self.position is not None or self.expiry is None or not self.prepared:
            return
        future = self._premium_future
        if future is not None:
            if not future.done():
                return
            self._premium_future = None
            try:
                picks, contracts = future.result()
            except Exception as exc:
                self._premium_error = str(exc)
                self.store.event('WARNING', 'PREMIUM_STRIKE_REFRESH_FAILED',
                                 strategy_id=self.strategy_id, error=str(exc))
                return
            if self._premium_key != self._pick_key(controls, use):
                return     # settings changed while the lookup ran
            self._apply_premium(picks, contracts, use, add)
            return
        mono = time_module.monotonic()
        if self._premium_checked and mono - self._premium_checked < PREMIUM_REFRESH_SECONDS:
            return
        self._premium_checked = mono
        by_delta = controls['strike_mode'] == 'DELTA'
        target = controls['target_delta'] if by_delta else controls['target_premium']
        current = dict(self._premium_picks)
        expiry, nifty = self.expiry, self.nifty
        stale = {side: set(strikes) for side, strikes in self._stale_strikes.items()}

        def lookup():
            chain = rest.fresh_option_chain(expiry, nifty.security_id, nifty.exchange_segment)
            picks = (premium_strikes.pick_pair_by_delta(chain, target, current) if by_delta
                     else premium_strikes.pick_pair(chain, target, current))
            if picks.get('CALL') is None or picks.get('PUT') is None:
                raise ValueError('Option chain has no CE/PE ' + ('deltas' if by_delta else 'priced strikes'))
            contracts = None
            if use == 'TRADE':
                call, put = super(IndexConsensusWorker, self)._contracts(
                    rest, 0, now, (self._itm_adjusted('CALL', picks['CALL'], stale),
                                   self._itm_adjusted('PUT', picks['PUT'], stale)))
                contracts = {'CALL': call, 'PUT': put}
            return picks, contracts

        self._premium_key = self._pick_key(controls, use)
        executor = getattr(self, 'history_executor', None)
        if executor is not None:
            self._premium_future = executor.submit(lookup)
            return
        picks, contracts = lookup()
        self._apply_premium(picks, contracts, use, add)

    @staticmethod
    def _pick_key(controls, use):
        by_delta = controls['strike_mode'] == 'DELTA'
        return (controls['strike_mode'], controls['target_delta'] if by_delta else controls['target_premium'], use)

    def _apply_premium(self, picks, contracts, use, add):
        self._premium_error = None
        self._premium_picks = dict(picks)
        if use == 'TRADE' and contracts:
            if {k: v.security_id for k, v in contracts.items()} != {
                    k: v.security_id for k, v in self._trade_contracts.items()}:
                self._trade_contracts = dict(contracts)
                add(list(contracts.values()))
        elif use == 'BOTH' and self.call and self.put and (
                self.call.strike, self.put.strike) != (self._itm_adjusted('CALL', picks['CALL']),
                                                       self._itm_adjusted('PUT', picks['PUT'])):
            self._force_strike_refresh = True

    def enter(self, side, now, reference_price=None):
        use = self._premium_mode()
        if use is None:
            return super().enter(side, now, reference_price)
        picks = self._premium_picks
        if use == 'BOTH':
            held = self.call if side == 'CALL' else self.put
            if (held is None or picks.get(side) is None
                    or held.strike != self._itm_adjusted(side, picks[side])):
                self.entry_gate_reason = 'PREMIUM_STRIKE_NOT_READY'
                self.set_phase('ENTRY_BLOCKED', 'Waiting for the premium strike to be monitored')
                return
            return super().enter(side, now, reference_price)
        trade = self._trade_contracts.get(side)
        quote = self._quotes.get(trade.security_id) if trade else None
        if quote is None or not -5 <= (now - quote.timestamp).total_seconds() <= 10:
            self.entry_gate_reason = 'PREMIUM_STRIKE_QUOTE_STALE'
            self.set_phase('ENTRY_BLOCKED', 'Premium strike has no fresh quote; entry skipped')
            self.store.event('WARNING', 'PREMIUM_STRIKE_ENTRY_SKIPPED', strategy_id=self.strategy_id,
                             side=side, security_id=getattr(trade, 'security_id', None))
            return
        attr = 'call' if side == 'CALL' else 'put'
        signal_inst = getattr(self, attr)
        setattr(self, attr, trade)       # enter() orders self.call / self.put
        try:
            super().enter(side, now, quote.price)
        finally:
            setattr(self, attr, signal_inst)
        p = self.position
        if p is not None and p.security_id == trade.security_id:
            p.exit_plan['trade_instrument'] = instrument_to_dict(trade)
            p.exit_plan['signal_strike'] = getattr(signal_inst, 'strike', None)
            self.save_day()

    def adopt_combined_entry(self, side, now, pos, signal):
        super().adopt_combined_entry(side, now, pos, signal)
        monitored = self.call if side == 'CALL' else self.put
        trade = self._trade_contracts.get(side)
        p = self.position
        if (p is not None and trade is not None and monitored is not None
                and p.security_id == trade.security_id != monitored.security_id):
            p.exit_plan['trade_instrument'] = instrument_to_dict(trade)
            p.exit_plan['signal_strike'] = monitored.strike
            self.save_day()

    def entry_signature(self):
        """Deployments with equal signatures take identical entries (same signal,
        same strikes), so their entry orders may be combined."""
        c = self.trade_controls()
        return (type(self).__name__, self.index_key, self.mode, self.product_type, c['strike_mode'],
                c['call_strike_offset'], c['put_strike_offset'],
                c['target_premium'] if c['strike_mode'] == 'PREMIUM' else
                c['target_delta'] if c['strike_mode'] == 'DELTA' else None,
                c['premium_use'] if c['strike_mode'] in PICKED_STRIKE_MODES else None,
                c['option_3m_selected'], c['option_3m_opposite'])

    def would_enter_now(self, side, now):
        """Side-effect-free copy of this worker's entry gate for ``side``.

        Used before combining this worker into a peer's entry order: it must
        only join an entry it would have taken itself at this moment.
        """
        if not self.prepared or self.position is not None or self.manual_paused:
            return False
        if getattr(self, '_strike_refresh_future', None) is not None:
            return False
        if not self._entry_time_allowed(now) or self._signal(now).entry_side != side:
            return False
        selected = self.call if side == 'CALL' else self.put
        opposite = self.put if side == 'CALL' else self.call
        if selected is None or opposite is None:
            return False
        if (self._option_entry_trend(selected.security_id) != 'UP'
                or self._option_entry_trend(opposite.security_id) != 'DOWN'):
            return False
        if any(self._option_3m_required()) and self._option_3m_block(selected, opposite, now):
            return False
        if self._trend_limit_block(side):
            return False
        armed = getattr(self, '_target_reentry', False)
        in_target_window = armed is True or (bool(armed) and self._ist(now) < armed)
        if (not in_target_window and self.last_exit_at
                and now.replace(second=0, microsecond=0)
                <= self.last_exit_at.replace(second=0, microsecond=0)):
            return False
        return True

    def order_instrument(self, side):
        """The contract an entry on ``side`` would buy right now."""
        if self._premium_mode() == 'TRADE':
            return self._trade_contracts.get(side)
        return self.call if side == 'CALL' else self.put

    def prepare(self, now, rest, started_at):
        instruments = super().prepare(now, rest, started_at)
        p = self.position
        saved = p.exit_plan.get('trade_instrument') if p else None
        if saved:
            # Restart with a premium-strike position: keep receiving its ticks.
            trade = instrument_from_dict(saved)
            self._trade_contracts = {**self._trade_contracts, p.side: trade}
            instruments = list(instruments) + [trade]
        return instruments

    def cycle_allows_entry(self, side, valid=True):
        # N2 may start a new position whenever its full entry gate is valid.
        # Keep cycle bookkeeping, but do not require a signal break/restoration.
        super().cycle_allows_entry(side, valid)
        return bool(side and valid)

    def _available_entry_funds(self):
        provider = getattr(self, 'funds_provider', None)
        if self.mode != 'live' and provider is not None:
            try:
                return float(provider())
            except Exception as exc:
                raise ValueError('Fresh execution-broker funds are unavailable') from exc
        try:
            broker = self.broker
            if getattr(broker, 'execution_budget', None) is not None:
                return broker.available_entry_funds()
            if getattr(broker, '_entry_snapshot_thread', None) is not None:
                funds = broker.entry_snapshot()['funds']
            else:
                rest = getattr(broker, 'rest', None) or self._rest
                funds = rest.fund_limits()
            available = float(funds.get('availabelBalance', funds.get('availableBalance')))
            if not math.isfinite(available) or available < 0:
                raise ValueError('Invalid available balance')
            return available
        except Exception as exc:
            raise ValueError('Fresh execution-broker funds are unavailable') from exc

    def entry_lots_for_order(self, side, price):
        percent = self.trade_controls()['funds_percent']
        if not percent:
            return super().entry_lots_for_order(side, price)
        # Balance and premium only (1% + Rs 50 buffer in funds_lots); N2 does not
        # consult the broker margin calculator (see broker.skips_margin_calculator).
        instrument = self.call if side == 'CALL' else self.put
        return funds_lots(self._available_entry_funds(), percent, price, instrument.lot_size)

    def _start_exit_plan(self, pos):
        super().start_exit_plan(pos)
        if self.trade_controls()['funds_percent']:
            pos.exit_plan['funds_initial_lots'] = pos.lots
            pos.exit_plan['partial_exit_lots'] = min(
                int(pos.exit_plan.get('partial_exit_lots') or 0), max(0, pos.lots-1))

    def _reconcile_configured_entry_lots(self, now):
        if getattr(self, '_updating_sizing', False):
            return 'Sizing saved; waiting for next completed entry confirmation'
        return super()._reconcile_configured_entry_lots(now)

    def _migrate_pending_configured_reentry(self, now):
        """Preserve an in-flight partial re-entry created by the old sizing rule."""
        position = self.position
        if not position:
            return
        plan = position.exit_plan
        state = plan.get('configured_size_reentry') or {}
        missing = int(state.get('missing_lots') or 0)
        if (not plan.get('partial_done') or missing <= 0
                or plan.get('pending_partial_reentry') or plan.get('partial_reentry')):
            return
        points = float(plan.get('partial_target_points') or max(
            0, float(plan.get('partial_exit_price') or 0) - position.entry_price))
        plan['pending_partial_reentry'] = {
            'quantity': missing * self._lot_size(position),
            'captured_points': points,
            'after_bar': None,
            'last_checked_bar': None,
            'requested_at': now.isoformat(),
            'cycle_lots': int(plan.get('partial_exit_lots') or missing),
            'cycle_points': points,
        }
        plan.pop('configured_size_reentry', None)
        self.save_day()

    def on_completed_candle(self, candle, now, can_enter):
        self._migrate_pending_configured_reentry(now)
        return super().on_completed_candle(candle, now, can_enter)

    def configured_target_lots(self, position, now):
        percent = self.trade_controls()['funds_percent']
        if not percent:
            return super().configured_target_lots(position, now)
        held = int(position.remaining_quantity or 0) // self._lot_size(position)
        initial = int(position.exit_plan.get('funds_initial_lots',
                      position.exit_plan.get('entry_lots', held)))
        missing = max(0, initial-held)
        if not missing:
            return held
        quote = self._quotes.get(position.security_id)
        if quote is None or not 0 <= (now-quote.timestamp).total_seconds() <= 10:
            raise ValueError('Wait for a fresh held-option quote')
        affordable = funds_lots(self._available_entry_funds(), percent, quote.price,
                               self._lot_size(position))
        return held + min(missing, affordable)

    def _signal(self, now=None, *, include_running=False, timeframe_minutes=None):
        if timeframe_minutes is not None:
            return super()._signal(now, include_running=include_running,
                                   timeframe_minutes=timeframe_minutes)
        key = self.index_key
        # (index, minutes) gates that must all agree: own index 5m + 3m (3m only on
        # NiftySt3mWorker), plus the 3m of each confirm index (Nifty 50 for Sensex ST).
        own = tuple(self.index_entry_timeframes)
        required = [(key, minutes) for minutes in own] + [(name, 3) for name in self.confirm_index_names]
        timeframes = sorted({minutes for _, minutes in required}, reverse=True)
        readings = {minutes: super(NiftyStWorker, self)._signal(
            now, timeframe_minutes=minutes,
            names=tuple(name for name, m in required if m == minutes)) for minutes in timeframes}
        trends = {(name, minutes): readings[minutes].values.get(name, {}).get('trend')
                  for name, minutes in required}
        valid = all(trend in {'UP', 'DOWN'} for trend in trends.values())
        checks = {side: {f'{name}_{minutes}M': trend == direction
                         for (name, minutes), trend in trends.items()}
                  for side, direction in (('CALL', 'UP'), ('PUT', 'DOWN'))}
        counts = {side: sum(row.values()) for side, row in checks.items()}
        armed = next((side for side, count in counts.items()
                      if valid and count == len(required)), None)
        gates = (f'{key}_' + '_'.join(f'{minutes}M' for minutes in own)
                 + ''.join(f'_{name}_3M' for name in self.confirm_index_names))
        reason = (f'WAITING_FOR_COMPLETED_{gates}' if not valid else
                  'ENTRY_READY' if armed else f'WAITING_FOR_{gates}_ALIGNMENT')
        return SimpleNamespace(valid=valid, entry_side=armed, armed_side=armed,
                               blocking_reason=reason, checks=checks, counts=counts,
                               required_count=len(required), timeframe_minutes=own[0],
                               values={f'{name}_{minutes}M': {**readings[minutes].values[name],
                                       'fresh': readings[minutes].valid, 'timeframe_minutes': minutes}
                                       for name, minutes in required})

    _conditions = _signal

    def _check_signal_exit(self, now):
        if self.position is None:
            return
        rule = self.position.exit_plan.get('exit_rule', 'INDEX_ST_3M')
        if rule in self.LEGACY_RULES:
            rule = 'INDEX_ST_3M'
            self.position.exit_plan['exit_rule'] = rule
            self.save_day()
        if rule == ADAPTIVE_EXIT_RULE:
            rule = self._adaptive_exit_choice(now)
        self._check_simple_st_exit(now, rule)

    def _index_15m_trend(self):
        bar, reading = self._index_st_reading(15)
        trend = getattr(reading, 'trend', None)
        return (trend if trend in {'UP', 'DOWN'} else None), bar, reading

    def _adaptive_exit_choice(self, now):
        """Pick the 5m or 3m index ST exit from the latest completed index 15m ST.

        15m in the position's direction (CALL: green, PUT: red) -> 5m reversal;
        otherwise, including no 15m reading yet, the tighter 3m reversal.
        """
        position = self.position
        trend, bar, _ = self._index_15m_trend()
        wanted = 'UP' if position.side == 'CALL' else 'DOWN'
        chosen = ADAPTIVE_ALIGNED_RULE if trend == wanted else ADAPTIVE_UNALIGNED_RULE
        plan = position.exit_plan
        if plan.get('adaptive_rule') != chosen:
            previous = plan.get('adaptive_rule')
            plan['adaptive_rule'] = chosen
            plan['adaptive_15m_trend'] = trend
            plan['adaptive_switched_at'] = now.isoformat(timespec='seconds')
            self.store.event('INFO', 'ADAPTIVE_EXIT_SWITCHED', strategy_id=self.strategy_id,
                             trade_id=position.trade_id, from_rule=previous, to_rule=chosen,
                             index_15m_trend=trend,
                             index_15m_candle=bar.timestamp.isoformat() if bar else None)
            self.save_day()
        elif plan.get('adaptive_15m_trend') != trend:
            plan['adaptive_15m_trend'] = trend
        return chosen

    def status(self, prices):
        result = super().status(prices)
        quote = self._quotes.get(self.nifty.security_id)
        bars = self.candles.get(self.nifty.security_id, [])
        reference = quote.price if quote else bars[-1].close if bars else None
        step = self.settings.strike_step
        result['atm_strike'] = (math.floor((reference + step / 2) / step) * step
                                if reference is not None else None)
        result['strike_refresh_pending'] = bool(getattr(self, '_force_strike_refresh', False)
                                                 or getattr(self, '_strike_refresh_future', None))
        result['strategy_name'] = self.strategy_name
        result['stale_strikes'] = {side: sorted(strikes) for side, strikes in self._stale_strikes.items()}
        controls = self.trade_controls()
        result['premium_strikes'] = dict(
            mode=self._premium_mode(), picks=dict(self._premium_picks),
            basis=controls['strike_mode'] if controls['strike_mode'] in PICKED_STRIKE_MODES else None,
            target=(controls['target_delta'] if controls['strike_mode'] == 'DELTA'
                    else controls['target_premium']),
            trade_contracts={side: dict(symbol=inst.symbol, strike=inst.strike,
                                        security_id=inst.security_id,
                                        ltp=getattr(self._quotes.get(inst.security_id), 'price', None))
                             for side, inst in self._trade_contracts.items()},
            error=self._premium_error)
        trend, bar, reading = self._index_15m_trend()
        result['index_15m'] = dict(
            index=self.index_key, trend=trend, value=getattr(reading, 'supertrend', None),
            candle_start=bar.timestamp.isoformat() if bar else None,
            candle_close=bar.close if bar else None)
        result['trend_entries'] = self.trend_entries()
        own = list(self.index_entry_timeframes)
        result['index_signals']['index_timeframes_minutes'] = own
        result['index_signals']['entry_timeframe'] = (
            'INDEX_5M_3M_ARM_OPTION_1M_ENTRY' if own == [5, 3] else
            'INDEX_' + '_'.join(f'{m}M' for m in own) + '_ARM_OPTION_1M_ENTRY')
        if result.get('position'):
            plan = result['position']['exit_plan']
            if plan.get('exit_rule') in self.LEGACY_RULES:
                plan['exit_rule'] = 'INDEX_ST_3M'
        return result


class NiftySt3mWorker(NiftyStWorker):
    """Nifty ST 3m (deployment type ST3_NIFTY): N2 without the 5m direction gate.

    Entry needs the completed Nifty 3m ST(21,1) plus the option 1m pair (selected
    option green, opposite red). Exits, strikes, sizing and re-entries are N2's.
    The class name is part of entry_signature(), so it never shares a combined
    entry order with N2.
    """
    index_entry_timeframes = (3,)
    entry_timeframe_minutes = 3

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.strategy_name = 'Nifty ST 3m'
