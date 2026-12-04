"""Opt-in exit management for externally opened, long Dhan index options.

Discovery never submits an order. Broker quantities are authoritative, and every
sell is checked against the residual quantity after subtracting algo ownership.
Manual records deliberately live outside the algo trades/P&L tables.
"""
from datetime import datetime, timedelta
from threading import RLock
from uuid import uuid4
from zoneinfo import ZoneInfo
import time
import math

from .broker import BrokerError, OPEN_ORDER_STATUSES, round_to_tick
from .indicators import calculate_supertrend
from .marketdata import aggregate_1m_to_3m
from .models import Instrument, Position
from .trade_controls import integer, nonnegative
from .session_exits import late_session, option_pair_exit, LATE_EXIT_RULE

IST = ZoneInfo('Asia/Kolkata')
TRAILING_MODES = {
    LATE_EXIT_RULE: 'After 15:15: held 1m below ST / opposite 1m above ST (21,1)',
    'NIFTY_INDEX_1M': 'Nifty index 1m Supertrend (21,1) reversal',
    'BANK_NIFTY_INDEX_1M': 'Bank Nifty index 1m Supertrend (21,1) reversal',
    'SENSEX_INDEX_1M': 'Sensex index 1m Supertrend (21,1) reversal',
    'OFF': 'Off', 'VWAP_1M': '1m close below VWAP',
    'SUPERTREND_1M': '1m Supertrend (10,1) green to red',
    'SUPERTREND_10_2_1M': '1m Supertrend (10,2)',
    'SUPERTREND_3M': '3m Supertrend (10,2) green to red',
    'MA_CROSSOVER_1M': '1m EMA9 / SMA14 crossover',
    'VWMA_3M': '3m close below VWMA20',
    'SMA14_3M': '3m close below SMA14',
    'HELD_OPTION': 'Held option Supertrend (21,1) green to red',
    'TWO_INDICES': 'Two index Supertrends (21,1) reverse',
    'ANY_INDEX': 'Any index Supertrend (21,1) reverses',
    'NIFTY_INDEX_3M': 'Nifty index 3m Supertrend (21,1) reversal',
    'BANK_NIFTY_INDEX_3M': 'Bank Nifty index 3m Supertrend (21,1) reversal',
    'SENSEX_INDEX_3M': 'Sensex index 3m Supertrend (21,1) reversal',
}

INDEX_3M_MODES = {'NIFTY_INDEX_3M': 0, 'BANK_NIFTY_INDEX_3M': 1,
                  'SENSEX_INDEX_3M': 2}
INDEX_MODES = {**INDEX_3M_MODES, 'NIFTY_INDEX_1M': 0,
               'BANK_NIFTY_INDEX_1M': 1, 'SENSEX_INDEX_1M': 2}
INDEX_NAMES = {0: 'NIFTY', 1: 'BANK NIFTY', 2: 'SENSEX'}
RECOVERY_PENDING = 'Automatic exit candle recovery pending: '


class ExitCancellationPending(ValueError):
    """No dashboard sell was submitted; cancellation can be monitored again."""


def default_manual_trail(segment, lots, symbol=''):
    normalized = str(symbol).upper().replace(' ', '').replace('-', '')
    mode = ('SENSEX_INDEX_3M' if segment == 'BSE_FNO' else
            'BANK_NIFTY_INDEX_3M' if normalized.startswith('BANKNIFTY') else
            'NIFTY_INDEX_3M')
    return dict(trailing_mode=mode,
                trailing_lots=lots, activated_at=datetime.now(IST).isoformat())


class ManualPositions:
    def __init__(self, rest, broker, store, algo_positions, subscribe, indices):
        self.rest, self.broker, self.store = rest, broker, store
        self.algo_positions, self.subscribe = algo_positions, subscribe
        self.indices = indices
        self.lock = RLock()
        saved = store.load_runtime_settings('live', 'MANUAL_POSITIONS') or {}
        self.records = saved.get('records', {})
        self.history = saved.get('history', [])
        for record in self.records.values():
            plan = record.get('position', {}).get('exit_plan') or {}
            plan.setdefault('activated_at', datetime.now(IST).isoformat())
            if (not record.get('armed') and not record.get('pending') and not record.get('blocked')
                    and plan.get('trailing_mode') in INDEX_3M_MODES
                    and int(plan.get('trailing_lots') or 0) > 0
                    and str(record.get('notice') or '').startswith('Broker add detected')):
                record['armed'] = True
            if record.get('armed'):
                record['notice'] = 'Restarted: restoring automated exits after candle recovery'
        self.candles, self.quotes = {}, {}
        self.last_refresh = 0.0
        self.error = None
        self.available = False
        self.active_orders = []
        self._subscribed = set()
        self._metadata = {}

    def _save(self):
        self.store.save_runtime_settings('live', {
            'records': self.records, 'history': self.history,
        }, 'MANUAL_POSITIONS')

    def pause(self, reason):
        with self.lock:
            for record in self.records.values():
                record['armed'] = False
                record['notice'] = reason + '; review and save exits to activate again'
            self._save()

    def rewarm(self):
        """A reconnect must not bridge missing candles with incomplete indicators."""
        with self.lock:
            for record in self.records.values():
                if record['armed'] and record['position']['exit_plan'].get('trailing_mode', 'OFF') != 'OFF':
                    try:
                        self._warm(record, datetime.now(IST))
                    except Exception as exc:
                        record['warm_pending'] = True
                        record['notice'] = RECOVERY_PENDING + str(exc)
            self._save()

    @staticmethod
    def _key(row):
        return ':'.join(str(row.get(k, '')).upper() for k in
                        ('exchangeSegment', 'securityId', 'productType'))

    def _owned(self, row):
        return [p for p in self.algo_positions()
                if p.security_id == str(row['securityId'])
                and p.product_type.upper() == str(row['productType']).upper()]

    def _instrument(self, record):
        p = record['position']
        return Instrument(p['security_id'], record['segment'], 'OPTIDX', p['symbol'],
                          p['strike'], p['side'], lot_size=record['lot_size'],
                          tick_size=p['tick_size'])

    def _open_average(self, row, orders, owned):
        """Recover an unshared intraday cost basis only from a complete fill history."""
        fallback = float(row.get('costPrice') or row.get('buyAvg') or 0)
        if owned or str(row.get('productType', '')).upper() != 'INTRADAY':
            return fallback
        fills = []
        for order in orders:
            if self._key(order) != self._key(row):
                continue
            quantity = int(float(order.get('filledQty') or 0))
            if quantity <= 0:
                continue
            stamp = order.get('exchangeTime') or order.get('createTime')
            price = float(order.get('averageTradedPrice') or 0)
            if (not stamp or order.get('orderStatus') != 'TRADED'
                    or not math.isfinite(price) or price <= 0):
                return fallback
            fills.append((str(stamp), str(order.get('orderId', '')), quantity,
                          price, order.get('transactionType')))
        if not fills:
            return fallback
        buys = sum(f[2] for f in fills if f[4] == 'BUY')
        sells = sum(f[2] for f in fills if f[4] == 'SELL')
        if (buys != int(float(row.get('buyQty') or 0))
                or sells != int(float(row.get('sellQty') or 0))
                or buys - sells != int(float(row.get('netQty') or 0))):
            return fallback
        quantity, average = 0, 0.0
        ordered = []
        for stamp in sorted({f[0] for f in fills}):
            group = [f for f in fills if f[0] == stamp]
            # A complete same-second round trip while flat cannot affect
            # the cost of a later reopened position. Other ties are ambiguous.
            if len(group) > 1:
                if (sum(f[2] if f[4] == 'BUY' else -f[2] for f in ordered) == 0
                        and sum(f[2] if f[4] == 'BUY' else -f[2] for f in group) == 0):
                    continue
                return fallback
            ordered.extend(group)
        for _, _, size, price, side in ordered:
            if side == 'BUY':
                average = (quantity * average + size * price) / (quantity + size)
                quantity += size
            elif side == 'SELL' and size <= quantity:
                quantity -= size
                if quantity == 0:
                    average = 0.0
            else:
                return fallback
        return average if quantity > 0 else fallback

    @staticmethod
    def _order_time(order):
        try:
            value = datetime.fromisoformat(order.get('exchangeTime') or order.get('createTime') or '')
            return value if value.tzinfo else value.replace(tzinfo=IST)
        except ValueError:
            return None

    @staticmethod
    def _algo_order(order):
        correlation = str(order.get('correlationId') or '').upper()
        return correlation.startswith((
            'QS', 'SQS', 'PQS', 'SPQS', 'MAC-', 'SMAC-', 'PMAC-', 'SPMAC-',
            'NICL-', 'SICL-', 'NICP-', 'SICP-', 'VWM', 'PVWM'))

    def _entry_details(self, orders, key, exit_order_id=None):
        """Reconstruct the open buy cycle; ambiguous fill ordering stays unknown."""
        fills = [o for o in orders if self._key(o) == key and o.get('orderStatus') == 'TRADED'
                 and float(o.get('filledQty') or 0) > 0]
        if not fills or any(self._order_time(o) is None for o in fills):
            return {}
        quantity, average, entries = 0, 0.0, []
        for stamp in sorted({self._order_time(o) for o in fills}):
            group = [o for o in fills if self._order_time(o) == stamp]
            if len(group) > 1:
                net = sum(int(o['filledQty']) * (1 if o['transactionType'] == 'BUY' else -1) for o in group)
                if quantity == 0 and net == 0 and not any(str(o.get('orderId')) == exit_order_id for o in group):
                    continue
                return {}
            order = group[0]
            if str(order.get('orderId')) == exit_order_id:
                break
            size, price = int(order['filledQty']), float(order.get('averageTradedPrice') or 0)
            if not math.isfinite(price) or price <= 0:
                return {}
            if order['transactionType'] == 'BUY':
                average = (quantity * average + size * price) / (quantity + size)
                quantity += size
                entries.append(order)
            elif order['transactionType'] == 'SELL' and size <= quantity:
                quantity -= size
                if not quantity:
                    average, entries = 0.0, []
            else:
                return {}
        if not quantity or not entries:
            return {}
        # Algo-owned fills must never be presented as a manual-only entry.
        if any(self._algo_order(o) for o in entries):
            return {}
        return dict(entry_price=average, entry_time=self._order_time(entries[0]).isoformat(),
                    entry_order_ids=[str(o['orderId']) for o in entries],
                    entry_fills=[dict(order_id=str(o['orderId']), quantity=int(o['filledQty']),
                                      price=float(o['averageTradedPrice']),
                                      timestamp=self._order_time(o).isoformat()) for o in entries])

    def _enrich_history(self, orders):
        used_exit_ids = {str(item.get('exit_order_id')) for item in self.history
                         if item.get('exit_order_id')}
        for item in self.history:
            if item.get('entry_order_ids'):
                continue
            stamp = datetime.fromisoformat(item['timestamp'])
            matches = [o for o in orders if o.get('transactionType') == 'SELL'
                       and o.get('orderStatus') == 'TRADED'
                       and o.get('tradingSymbol') == item['symbol']
                       and (not item.get('product_type') or o.get('productType') == item['product_type'])
                       and (not item.get('security_id') or str(o.get('securityId')) == item['security_id'])
                       and (not item.get('quantity') or int(o.get('filledQty') or 0) == item['quantity'])
                       and (item.get('exit_price') is None or abs(float(o.get('averageTradedPrice') or 0) - item['exit_price']) < .001)
                       and self._order_time(o) is not None
                       and abs((self._order_time(o) - stamp).total_seconds()) < 30]
            if not matches and item.get('exit_price') is None:
                # Older versions recorded broker-flat positions at refresh time,
                # which may be minutes after the manual Dhan fill. Recover the
                # nearest preceding manual SELL for the exact contract.
                matches = [o for o in orders if o.get('transactionType') == 'SELL'
                           and o.get('orderStatus') == 'TRADED'
                           and o.get('tradingSymbol') == item['symbol']
                           and (not item.get('product_type') or o.get('productType') == item['product_type'])
                           and (not item.get('security_id') or str(o.get('securityId')) == item['security_id'])
                           and str(o.get('orderId')) not in used_exit_ids
                           and str(o.get('correlationId') or '').upper() in ('', 'NA', 'NONE', 'NULL')
                           and self._order_time(o) is not None
                           and self._order_time(o).date() == stamp.date()
                           and self._order_time(o) <= stamp]
                matches.sort(key=self._order_time, reverse=True)
                matches = matches[:1]
            if len(matches) != 1:
                continue
            order = matches[0]
            details = self._entry_details(orders, self._key(order), str(order['orderId']))
            if not details:
                continue
            item.update(quantity=int(order['filledQty']), exit_price=float(order['averageTradedPrice']))
            if item.get('lot_size'):
                item['lots'] = item['quantity'] // item['lot_size']
            item.setdefault('original_recorded_pnl', item.get('pnl'))
            item.update(details, exit_order_id=str(order['orderId']),
                        exit_time=self._order_time(order).isoformat(), product_type=order['productType'],
                        security_id=str(order['securityId']), exchange_segment=order['exchangeSegment'],
                        pnl=(item['exit_price'] - details['entry_price']) * item['quantity'],
                        entry_source='Dhan order book')
            used_exit_ids.add(str(order['orderId']))

    def _external_close_history(self, record, key, orders):
        """Build a realized trade when an externally sold position disappears."""
        p = record['position']
        quantity = int(p.get('remaining_quantity') or p.get('quantity') or 0)
        opened = datetime.fromisoformat(p['opened_at'])
        sells = [o for o in orders if self._key(o) == key
                 and str(o.get('transactionType', '')).upper() == 'SELL'
                 and str(o.get('orderStatus', '')).upper() == 'TRADED'
                 and int(float(o.get('filledQty') or 0)) == quantity
                 and self._order_time(o) is not None
                 and self._order_time(o) >= opened]
        if len(sells) != 1:
            return dict(reason='Closed or no manual quantity remains',
                        timestamp=datetime.now(IST).isoformat())
        order = sells[0]
        exit_order_id = str(order['orderId'])
        entry = record.get('entry_details') or self._entry_details(orders, key, exit_order_id)
        entry_price = float(entry.get('entry_price') or p['entry_price'])
        exit_price = float(order.get('averageTradedPrice') or 0)
        if not math.isfinite(exit_price) or exit_price <= 0:
            return dict(reason='Closed or no manual quantity remains',
                        timestamp=datetime.now(IST).isoformat())
        return dict(reason='Manual exit detected from Dhan order book',
                    timestamp=self._order_time(order).isoformat(),
                    exit_time=self._order_time(order).isoformat(),
                    exit_order_id=exit_order_id, exit_price=exit_price,
                    entry_price=entry_price, entry_time=entry.get('entry_time'),
                    entry_order_ids=entry.get('entry_order_ids', []),
                    entry_fills=entry.get('entry_fills', []),
                    entry_source='Dhan order book', quantity=quantity,
                    lots=quantity // record['lot_size'],
                    pnl=(exit_price - entry_price) * quantity)

    def refresh(self, *, force=False):
        with self.lock:
            if not force and time.monotonic() - self.last_refresh < 10:
                return
            self.last_refresh = time.monotonic()
            try:
                provider = getattr(self, 'account_snapshot_provider', None)
                if provider is not None and not force:
                    snapshot = provider()
                    rows, orders = snapshot['positions'], snapshot['orders']
                else:
                    rows, orders = self.rest.positions(), self.rest.orders()
                self._enrich_history(orders)
                self.active_orders = [o for o in orders
                                      if str(o.get('orderStatus', '')).upper() in OPEN_ORDER_STATUSES]
                seen = set()
                for row in rows:
                    net = int(float(row.get('netQty') or 0))
                    owned = self._owned(row)
                    remaining = net - sum(p.remaining_quantity if p.remaining_quantity is not None
                                          else p.quantity for p in owned)
                    if remaining <= 0:
                        continue
                    if str(row.get('drvOptionType', '')).upper() not in {'CALL', 'PUT', 'CE', 'PE'}:
                        continue
                    if str(row.get('exchangeSegment', '')).upper() not in {'NSE_FNO', 'BSE_FNO'}:
                        continue
                    meta_key = (row['exchangeSegment'], str(row['securityId']))
                    meta = self._metadata.get(meta_key)
                    if meta is None:
                        meta = self.rest.instrument_metadata({str(row['securityId'])}, row['exchangeSegment'])[str(row['securityId'])]
                        self._metadata[meta_key] = meta
                    kind = str(row.get('instrument') or row.get('instrumentType') or meta.get('instrument_type', '')).upper()
                    if kind != 'OPTIDX':
                        continue
                    key = self._key(row)
                    seen.add(key)
                    avg = self._open_average(row, orders, owned)
                    if not math.isfinite(avg) or avg <= 0:
                        raise ValueError('Manual position has no valid broker average')
                    record = self.records.get(key)
                    if record is None:
                        lot = meta['lot_size']
                        side = 'CALL' if row['drvOptionType'].upper() in {'CALL', 'CE'} else 'PUT'
                        pos = Position('MAN-' + uuid4().hex[:20], side, str(row['securityId']),
                                       str(row.get('tradingSymbol') or meta['symbol']),
                                       float(row.get('drvStrikePrice') or 0), remaining,
                                       remaining // lot, avg, 0, 0, meta['tick_size'], datetime.now(IST),
                                       strategy_id=('SENSEX_' if row['exchangeSegment'] == 'BSE_FNO' else 'NIFTY_') + 'MANUAL',
                                       product_type=str(row.get('productType') or 'INTRADAY').upper())
                        pos.exit_plan = default_manual_trail(
                            row['exchangeSegment'], remaining // lot, pos.symbol)
                        record = dict(position=pos.to_dict(), lot_size=lot, segment=row['exchangeSegment'],
                                      armed=True,
                                      notice='Automatic 3m index reversal exit active',
                                      pending=None, blocked=None)
                        self.records[key] = record
                    pos = record['position']
                    # The Dhan position key is authoritative. Older records were
                    # accidentally persisted with Position's INTRADAY default.
                    pos['product_type'] = str(row.get('productType') or 'INTRADAY').upper()
                    flow = [row.get(k) for k in ('buyQty', 'sellQty', 'dayBuyQty', 'daySellQty')]
                    changed = (pos['remaining_quantity'] != remaining or abs(pos['entry_price'] - avg) > .001
                               or (record.get('flow') is not None and record['flow'] != flow
                                   and record.get('expected_flow_change') is not True))
                    record['flow'] = flow
                    record['expected_flow_change'] = False
                    if changed:
                        old_quantity = int(pos['remaining_quantity'])
                        old_lots = old_quantity // record['lot_size']
                        external_add = (remaining > old_quantity and not owned
                                        and remaining % record['lot_size'] == 0
                                        and not pos.get('protective_order_id')
                                        and not self._external_orders(record))
                        preserved_plan = dict(pos.get('exit_plan') or {})
                        was_armed = bool(record.get('armed'))
                        pos.update(remaining_quantity=remaining, quantity=remaining,
                                   lots=remaining // record['lot_size'], entry_price=avg,
                                   highest_price=max(avg, pos.get('last_price') or avg,
                                                     pos.get('highest_price') or avg))
                        if external_add:
                            # A completed same-contract BUY is still the same logical trade.
                            # Keep its active exits and extend an all-lots trail to the new lots.
                            if int(preserved_plan.get('trailing_lots', 0)) == old_lots:
                                preserved_plan['trailing_lots'] = pos['lots']
                            pos['exit_plan'] = preserved_plan
                            record['armed'] = True
                            record['notice'] = ('Broker add detected; existing exits remain active'
                                                if was_armed else
                                                'Broker add detected; automatic 3m index exit activated')
                        else:
                            record['armed'] = True
                            record['notice'] = 'Broker quantity/average changed; automatic 3m index exit reactivated'
                            pos['trade_id'] = 'MAN-' + uuid4().hex[:20]
                            pos['exit_plan'] = default_manual_trail(
                                record['segment'], pos['lots'], pos['symbol'])
                        # An existing broker stop must be explicitly reconciled after external changes.
                        if pos.get('protective_order_id'):
                            record['blocked'] = 'Existing SL needs reconciliation after external quantity change'
                    record['shared'] = bool(owned)
                    record['entry_details'] = self._entry_details(orders, key) if not owned else {}
                    details = record['entry_details']
                    entry_stamp = details.get('entry_time')
                    if entry_stamp and record.get('high_entry_time') != entry_stamp:
                        entry_at = datetime.fromisoformat(entry_stamp)
                        now = datetime.now(IST)
                        # Exclude the entry-minute bar unless entry was at its start:
                        # its high may have occurred before the fill.
                        start = entry_at.replace(second=0, microsecond=0)
                        if entry_at != start:
                            start += timedelta(minutes=1)
                        try:
                            bars = getattr(self.rest, 'cached_intraday', self.rest.intraday)(self._instrument(record), start, now)
                            highs = [c.high for c in bars if start <= c.timestamp < now.replace(second=0, microsecond=0)]
                            pos['highest_price'] = max([pos.get('highest_price') or avg, avg, *highs])
                            record['high_entry_time'] = entry_stamp
                            record['high_source'] = 'Post-entry completed candles and observed ticks; entry-minute pre-fill prices excluded'
                        except Exception:
                            record['high_source'] = 'Observed ticks; historical high recovery pending'
                    record['broker_net'] = net
                    record['expiry'] = str(row.get('drvExpiryDate') or meta.get('expiry') or '')[:10]
                    record['ownership_pending'] = any(p.execution_pending or p.exit_plan.get('pending') for p in owned)
                    inst = self._instrument(record)
                    if key not in self._subscribed:
                        self.subscribe([inst])
                        self._subscribed.add(key)
                        if record['armed'] and pos['exit_plan'].get('trailing_mode', 'OFF') != 'OFF':
                            try:
                                self._warm(record, datetime.now(IST))
                            except Exception as exc:
                                record['notice'] = RECOVERY_PENDING + str(exc)
                    if late_session(datetime.now(IST)):
                        self._prepare_session_exit(record, datetime.now(IST))
                    if record.get('warm_pending'):
                        # Retried on every refresh until the candles load. The notice
                        # must follow: a stale "pending" read as a dead exit (3 Dec 2026).
                        try:
                            self._warm(record, datetime.now(IST))
                        except Exception as exc:
                            record['notice'] = RECOVERY_PENDING + str(exc)
                        else:
                            if str(record.get('notice') or '').startswith(RECOVERY_PENDING):
                                record['notice'] = 'Automatic exit active: candles recovered'
                for key in list(self.records):
                    if key not in seen:
                        record = self.records[key]
                        # Keep uncertain orders visible until reconciliation; never silently re-arm.
                        if record.get('pending'):
                            record['armed'] = False
                            record['blocked'] = 'Position no longer present; reconcile pending order'
                        else:
                            previous = record['position']
                            close = self._external_close_history(record, key, orders)
                            self.history.append(dict(symbol=previous['symbol'], trade_id=previous['trade_id'],
                                                     security_id=previous['security_id'], product_type=previous['product_type'],
                                                     strategy_id=previous['strategy_id'], highest_price=previous['highest_price'],
                                                     target_price=previous['target_price'], hard_stop_price=previous['hard_stop_price'],
                                                     exit_plan=dict(previous['exit_plan']), lot_size=record['lot_size'],
                                                     **close))
                            del self.records[key]
                            self._subscribed.discard(key)
                self.error, self.available = None, True
                self._save()
            except Exception as exc:
                self.error, self.available = str(exc), False

    def _external_orders(self, record):
        p = record['position']
        known = {p.get('protective_order_id')}
        known.update(pos.protective_order_id for pos in self.algo_positions())
        return [o for o in self.active_orders
                if str(o.get('securityId')) == p['security_id']
                and str(o.get('exchangeSegment') or record['segment']).upper() == record['segment'].upper()
                and str(o.get('productType', '')).upper() == p['product_type'].upper()
                and str(o.get('orderId')) not in known]

    def _resolve_conflicting_exit_orders(self, record):
        """Cancel exact-contract external SELL orders before a managed exit."""
        orders = self._external_orders(record)
        buys = [o for o in orders if str(o.get('transactionType', '')).upper() != 'SELL']
        if any(not o.get('exchangeSegment') for o in orders):
            raise ValueError('An external Dhan order has no exchange segment; manual review required')
        if buys:
            ids = ', '.join(str(o.get('orderId', '?')) for o in buys)
            raise ValueError('Active non-exit order(s) require manual review: ' + ids)
        cancelled = []
        for order in orders:
            order_id = str(order.get('orderId') or '')
            if not order_id:
                raise ValueError('Dhan returned an active exit order without an order ID')
            try:
                status = self.broker._cancel_order(order_id)
            except Exception as exc:
                raise ValueError(f'Existing manual SL/target {order_id} could not be cancelled: {exc}') from exc
            if status not in {'CANCELLED', 'REJECTED', 'EXPIRED', 'TRADED'}:
                raise ExitCancellationPending(
                    f'Existing manual SL/target {order_id} is {status}; position refreshed before any new exit')
            cancelled.append(order_id)
        if cancelled:
            record['notice'] = ('Cancelled conflicting Dhan exit order(s) '
                                + ', '.join(cancelled) + '; submitting dashboard exit')
            self.active_orders = [o for o in self.active_orders
                                  if str(o.get('orderId')) not in cancelled]
            self._save()
        return cancelled

    def _check(self, key, trade_id):
        if not self.available:
            raise ValueError(self.error or 'Waiting for Dhan positions')
        record = self.records.get(key)
        if record is None or record['position']['trade_id'] != trade_id:
            raise ValueError('Position changed or closed; refresh the table')
        if record.get('pending') or record.get('blocked') or record.get('ownership_pending'):
            raise ValueError(record.get('blocked') or 'Reconcile pending execution first')
        if self._external_orders(record):
            raise ValueError('An external Dhan order is pending for this position; resolve it before managing exits')
        if record['position']['remaining_quantity'] % record['lot_size']:
            raise ValueError('Manual quantity is not a complete lot; reconcile in Dhan')
        return record

    def adopt_algo_position(self, position):
        """Move exit management to Manual without touching the broker position."""
        with self.lock:
            self.refresh(force=True)
            if position.execution_pending or position.exit_plan.get('pending'):
                raise ValueError('An algo execution is pending; reconcile it before transfer')
            rows = [row for row in self.rest.positions()
                    if str(row.get('securityId')) == position.security_id
                    and str(row.get('productType', '')).upper() == position.product_type.upper()
                    and int(float(row.get('netQty') or 0)) != 0]
            if len(rows) != 1:
                raise ValueError('Dhan position does not uniquely match this algo position')
            row = rows[0]
            quantity = int(position.remaining_quantity or position.quantity)
            if int(float(row.get('netQty') or 0)) != quantity:
                raise ValueError('Dhan quantity changed; reconcile before transferring ownership')
            key = self._key(row)
            if key in self.records:
                raise ValueError('Manual manager already has this contract')
            meta_key = (row['exchangeSegment'], str(row['securityId']))
            meta = self._metadata.get(meta_key)
            if meta is None:
                meta = self.rest.instrument_metadata(
                    {str(row['securityId'])}, row['exchangeSegment'])[str(row['securityId'])]
                self._metadata[meta_key] = meta
            record = {
                'position': position.to_dict(),
                'lot_size': int(meta['lot_size']),
                'segment': row['exchangeSegment'],
                'armed': False,
                'notice': ('Ownership transferred from ' + position.strategy_id
                           + '; review and save exits to activate'),
                'pending': None,
                'blocked': None,
                'origin': {
                    'strategy_id': position.strategy_id,
                    'trade_id': position.trade_id,
                },
            }
            record['position']['strategy_id'] = (
                ('SENSEX_' if row['exchangeSegment'] == 'BSE_FNO' else 'NIFTY_')
                + 'MANUAL')
            self.records[key] = record
            self._save()
            return key, position.trade_id

    def release_to_algo(self, key, trade_id, strategy_id):
        """Return a previously transferred position to its original algo owner."""
        with self.lock:
            self.refresh(force=True)
            record = self._check(key, trade_id)
            origin = record.get('origin') or {}
            if origin.get('strategy_id') != strategy_id:
                raise ValueError('This position was not transferred from that strategy')
            position = Position.from_dict(record['position'])
            position.strategy_id = strategy_id
            position.trade_id = str(origin['trade_id'])
            position.execution_pending = None
            del self.records[key]
            self._save()
            return position

    def _prepare_session_exit(self, record, now):
        """Freeze all remaining manual lots onto the post-15:15 option rule."""
        p, plan = record['position'], record['position']['exit_plan']
        if not late_session(now):
            return
        switched = plan.get('session_exit_date') != now.date().isoformat()
        if switched:
            plan.update(session_exit_date=now.date().isoformat(),
                        session_previous_mode=plan.get('trailing_mode'),
                        trailing_mode=LATE_EXIT_RULE,
                        trailing_lots=p['remaining_quantity'] // record['lot_size'],
                        activated_at=now.replace(hour=15, minute=15, second=0, microsecond=0).isoformat())
        if record.get('opposite_instrument') or (
                not switched and time.monotonic() - record.get('_session_warm_attempt', 0) < 30):
            return
        record['_session_warm_attempt'] = time.monotonic()
        try:
            # Warm the held leg independently: it can exit even if opposite
            # contract lookup temporarily fails.
            self._warm(record, now)
            expiry = datetime.fromisoformat(record['expiry']).date()
            default = default_manual_trail(record['segment'], p['lots'], p['symbol'])
            index = self.indices[INDEX_3M_MODES[default['trailing_mode']]]
            call_id, put_id = self.rest.option_security_ids(
                expiry, p['strike'], p['strike'], index.security_id, index.exchange_segment)
            held_id = call_id if p['side'] == 'CALL' else put_id
            if held_id != p['security_id']:
                raise ValueError('Opposite contract lookup does not match held strike/expiry')
            opposite_id = put_id if p['side'] == 'CALL' else call_id
            meta = self.rest.instrument_metadata({opposite_id}, record['segment'])[opposite_id]
            record['opposite_instrument'] = dict(security_id=opposite_id,
                exchange_segment=record['segment'], instrument_type='OPTIDX',
                symbol=meta['symbol'], strike=p['strike'],
                side='PUT' if p['side'] == 'CALL' else 'CALL',
                lot_size=meta['lot_size'], tick_size=meta['tick_size'])
            opposite = Instrument(**record['opposite_instrument'])
            self.subscribe([opposite])
            self._warm(record, now)
            record['notice'] = 'After 15:15: held/opposite option 1m ST exits active'
        except Exception as exc:
            record['notice'] = 'After 15:15: held-leg exit active; opposite data recovery pending: ' + str(exc)

    def _warm(self, record, now):
        record['warm_pending'] = True
        instruments = [self._instrument(record)]
        mode = record['position']['exit_plan'].get('trailing_mode')
        if mode == LATE_EXIT_RULE and record.get('opposite_instrument'):
            instruments.append(Instrument(**record['opposite_instrument']))
        if mode in INDEX_MODES:
            # Runner supplies (Nifty, Bank Nifty, Sensex), using configured IDs.
            instruments = [self.indices[INDEX_MODES[mode]]]
        elif mode in {'ANY_INDEX', 'TWO_INDICES'}:
            instruments += list(self.indices)
        for inst in instruments:
            bars = getattr(self.rest, 'cached_intraday', self.rest.intraday)(inst, now - timedelta(days=7), now)
            self.candles[inst.security_id] = [c for c in bars if c.timestamp + timedelta(minutes=1) <= now]
        record['warm_pending'] = False

    def configure(self, key, trade_id, values):
        with self.lock:
            self.refresh(force=True)
            record = self._check(key, trade_id)
            p = Position.from_dict(record['position'])
            mode = str(values.get('trailing_mode', 'OFF')).upper()
            if mode not in TRAILING_MODES:
                raise ValueError('Unknown trailing mode')
            target = nonnegative(values.get('target_price', 0), 'Target price')
            stop = nonnegative(values.get('stop_price', 0), 'SL price')
            retrace = nonnegative(values.get('retrace_points', 0), 'Retrace points')
            percent = nonnegative(values.get('retrace_percent', 0), 'Retrace percent')
            if percent not in (0, 10, 20):
                raise ValueError('Select fixed points, 10%, or 20% retrace')
            partial = integer(values.get('partial_exit_lots', 0), 'Partial lots')
            partial_price = nonnegative(values.get('partial_exit_price', 0), 'Partial price')
            trailing = integer(values.get('trailing_lots', 0), 'Trailing lots')
            lots = p.remaining_quantity // record['lot_size']
            if partial and (partial >= lots or partial_price <= 0):
                raise ValueError('Partial exit needs a positive price and must leave at least one lot')
            if mode != 'OFF' and not 1 <= trailing <= lots:
                raise ValueError('Trailing lots must be between one and remaining lots')
            if stop == 0 and p.protective_order_id:
                raise ValueError('An active broker SL cannot be disabled here; edit its price instead')
            now = datetime.now(IST)
            tick = self.quotes.get(p.security_id)
            if stop and (tick is None or not 0 <= (now - tick.timestamp).total_seconds() <= 10):
                raise ValueError('Wait for a fresh option quote before setting the SL')
            if stop and stop >= tick.price:
                raise ValueError('SL must be below the current option price')
            plan = dict(trailing_mode=mode, trailing_lots=trailing if mode != 'OFF' else 0,
                        partial_exit_lots=partial, partial_exit_price=partial_price,
                        retrace_points=retrace, retrace_percent=percent, activated_at=now.isoformat(), partial_done=False)
            p.target_price = round_to_tick(target, p.tick_size, 'up') if target else 0
            p.hard_stop_price = round_to_tick(stop, p.tick_size, 'down') if stop else 0
            if stop and p.hard_stop_price <= 0:
                raise ValueError('SL must be at least one tick')
            p.exit_plan = plan
            # Save protective mutation intent first. Unknown outcomes require an explicit reconcile.
            if stop:
                corr = 'MST-' + uuid4().hex[:20]
                record['pending'] = dict(correlation_id=corr, kind='stop')
                record['armed'] = False
                self._save()
                try:
                    if p.protective_order_id:
                        record['pending']['order_id'] = p.protective_order_id
                        self._save()
                        self.broker.update_protective_stop(p)
                    else:
                        p.protective_order_id = self.broker._place_protective_stop(
                            self._instrument(record), p.remaining_quantity, p.hard_stop_price,
                            corr, p.product_type)
                except Exception as exc:
                    record['blocked'] = 'SL outcome requires reconciliation: ' + str(exc)
                    self._save()
                    raise
                record['pending'] = None
            record.update(position=p.to_dict(), armed=True, notice='', blocked=None)
            if mode != 'OFF':
                try:
                    self._warm(record, now)
                    # Index trailing exits are risk controls.  The most recently
                    # completed index candle may already have reversed while the
                    # operator was saving this plan, so assess it immediately
                    # instead of waiting for another three-minute candle.
                    if (mode in INDEX_3M_MODES
                            and self._trail_signal(record, now, initialize=True)):
                        self.sell(key, p.trade_id, plan['trailing_lots'], 'Manual trailing exit')
                except Exception as exc:
                    record['notice'] = 'Trailing warming up: ' + str(exc)
            self._save()
            return {'ok': True, 'message': 'Manual position exits saved'}

    def _recover_failed_exit(self, record, position, correlation_id):
        """Retry only a confirmed zero-fill terminal exit with cancellable conflicts."""
        failed = self.broker.order_by_correlation(correlation_id)
        if not failed:
            raise ValueError('Exit outcome unknown; replacement sell withheld until broker confirms')
        if (str(failed.get('orderStatus', '')).upper() not in {'REJECTED', 'CANCELLED', 'EXPIRED'}
                or max(float(failed.get('filledQty') or 0), float(failed.get('tradedQty') or 0)) != 0):
            raise ValueError('Exit may be active or filled; reconcile before replacement sell')
        self.active_orders = [o for o in self.rest.orders()
                              if str(o.get('orderStatus', '')).upper() in OPEN_ORDER_STATUSES]
        conflicts = self._external_orders(record)
        if not conflicts:
            raise ValueError('No conflicting pending order found; broker rejection requires review')
        cancelled = self._resolve_conflicting_exit_orders(record)
        # Re-read both order and position state after cancellations. A competing
        # stop may have filled while cancellation was in flight.
        rows = [r for r in self.rest.positions() if self._key(r) == self._key({
            'securityId': position.security_id, 'productType': position.product_type,
            'exchangeSegment': record['segment']})]
        owned = sum(p.remaining_quantity if p.remaining_quantity is not None else p.quantity
                    for row in rows for p in self._owned(row))
        remaining = sum(int(float(row.get('netQty') or 0)) for row in rows) - owned
        if remaining != position.remaining_quantity:
            raise ValueError('Broker quantity changed during exit recovery; replacement withheld')
        self.active_orders = [o for o in self.rest.orders()
                              if str(o.get('orderStatus', '')).upper() in OPEN_ORDER_STATUSES]
        if self._external_orders(record):
            raise ValueError('Conflicting order still active after cancellation; replacement withheld')
        position.execution_pending = None
        self.store.event('WARNING', 'MANUAL_EXIT_CONFLICT_RECOVERED',
                         strategy_id=position.strategy_id, trade_id=position.trade_id,
                         failed_correlation_id=correlation_id,
                         broker_reason=failed.get('omsErrorDescription') or failed.get('remarks'),
                         cancelled_order_ids=cancelled)
        return cancelled

    def sell(self, key, trade_id, lots=None, reason='Manual dashboard exit'):
        with self.lock:
            self.refresh(force=True)
            record = self.records.get(key)
            if record is None or record['position']['trade_id'] != trade_id:
                raise ValueError('Position changed or closed; refresh the table')
            if not self.available:
                raise ValueError(self.error or 'Waiting for Dhan positions')
            if record.get('pending') or record.get('blocked') or record.get('ownership_pending'):
                raise ValueError(record.get('blocked') or 'Reconcile pending execution first')
            if reason != 'Manual dashboard exit' and not record['armed']:
                raise ValueError('Position changed; automated exits are suspended until reviewed')
            original_quantity = int(record['position']['remaining_quantity'])
            exit_all = lots is None or int(lots) * record['lot_size'] == original_quantity
            try:
                cancelled = self._resolve_conflicting_exit_orders(record)
            except ExitCancellationPending as exc:
                record['exit_requested'] = dict(lots=lots, reason=reason)
                record['notice'] = 'Waiting for Dhan cancellation: ' + str(exc)
                self._save()
                return {'ok': True, 'message': record['notice']}
            except Exception as exc:
                record.update(armed=False, blocked='Exit blocked: ' + str(exc))
                self._save()
                raise
            if cancelled:
                # A stop/target may fill while cancellation is in flight. Read
                # broker quantity again before creating any new SELL.
                rows = [row for row in self.rest.positions() if self._key(row) == key]
                owned = sum(p.remaining_quantity if p.remaining_quantity is not None else p.quantity
                            for row in rows for p in self._owned(row))
                remaining = sum(int(float(row.get('netQty') or 0)) for row in rows) - owned
                if remaining <= 0:
                    self.refresh(force=True)
                    return {'ok': True, 'message': 'Dhan exit already filled; no replacement sell needed'}
                if remaining > original_quantity or remaining % record['lot_size']:
                    record.update(armed=False, blocked='Quantity changed during cancellation; reconcile before selling')
                    self._save()
                    raise ValueError(record['blocked'])
                if remaining < original_quantity:
                    record['position'].update(remaining_quantity=remaining, quantity=remaining,
                                              lots=remaining // record['lot_size'])
                    record['position']['exit_plan']['trailing_lots'] = min(
                        int(record['position']['exit_plan'].get('trailing_lots') or 0),
                        remaining // record['lot_size'])
                lots = None if exit_all else min(int(lots), remaining // record['lot_size'])
                self.active_orders = [order for order in self.rest.orders()
                                      if str(order.get('orderStatus', '')).upper() in OPEN_ORDER_STATUSES
                                      and str(order.get('orderId')) not in cancelled]
            record.pop('exit_requested', None)
            record = self._check(key, trade_id)
            if reason != 'Manual dashboard exit' and not record['armed']:
                raise ValueError('Position changed; automated exits are suspended until reviewed')
            p = Position.from_dict(record['position'])
            count = integer(lots, 'Exit lots', 1) if lots is not None else p.remaining_quantity // record['lot_size']
            quantity = count * record['lot_size']
            if quantity > p.remaining_quantity:
                raise ValueError('Exit lots exceed manual quantity')
            corr = 'MEX-' + uuid4().hex[:20]
            record['pending'] = dict(correlation_id=corr, kind='exit')
            self._save()
            try:
                for attempt in range(2):
                    try:
                        result = (self.broker.close(p, reason, p.last_price or p.entry_price, corr)
                                  if quantity == p.remaining_quantity else
                                  self.broker.partial_close(p, quantity, reason, p.last_price or p.entry_price, corr))
                        break
                    except Exception:
                        if attempt:
                            raise
                        cancelled.extend(self._recover_failed_exit(record, p, corr))
                        corr = 'MEX-' + uuid4().hex[:20]
                        record['pending'] = dict(correlation_id=corr, kind='exit', recovery_attempt=1)
                        record['notice'] = 'Conflicting exit orders cancelled; retrying exit'
                        record['position'] = p.to_dict()
                        self._save()
            except Exception as exc:
                record.update(armed=False, blocked='Exit outcome requires reconciliation: ' + str(exc))
                record['position'] = p.to_dict()
                self._save()
                raise
            self.history.append(dict(trade_id=p.trade_id, strategy_id=p.strategy_id,
                                     security_id=p.security_id, side=p.side, strike=p.strike,
                                     product_type=p.product_type, exchange_segment=record['segment'],
                                     entry_price=p.entry_price, entry_time=None,
                                     detected_at=p.opened_at.isoformat(), highest_price=p.highest_price,
                                     target_price=p.target_price, hard_stop_price=p.hard_stop_price,
                                     exit_plan=dict(p.exit_plan), lot_size=record['lot_size'],
                                     lots=result.exit_fill.quantity // record['lot_size'],
                                     exit_order_id=result.exit_fill.order_id,
                                     exit_time=result.exit_fill.timestamp.isoformat(),
                                     correlation_id=corr, is_partial=result.is_partial,
                                     symbol=p.symbol, quantity=result.exit_fill.quantity,
                                     exit_price=result.exit_fill.average_price, reason=reason,
                                     pnl=result.pnl, timestamp=datetime.now(IST).isoformat()))
            if cancelled:
                self.history[-1]['cancelled_conflicting_order_ids'] = cancelled
            self.history[-1].update(record.get('entry_details', {}))
            self.store.event('INFO', 'MANUAL_POSITION_EXIT', strategy_id=p.strategy_id,
                             trade_id=p.trade_id, order_id=result.exit_fill.order_id,
                             quantity=result.exit_fill.quantity, reason=reason)
            if result.is_partial:
                p.lots = p.remaining_quantity // record['lot_size']
                p.exit_plan['trailing_lots'] = min(p.exit_plan.get('trailing_lots', 0), p.lots)
                p.exit_plan['partial_exit_lots'] = min(p.exit_plan.get('partial_exit_lots', 0), max(0, p.lots - 1))
                if reason == 'Manual configured partial':
                    p.exit_plan['partial_done'] = True
                if reason == 'Manual trailing exit':
                    p.exit_plan['trailing_lots'] = 0
                record.update(position=p.to_dict(), pending=None, expected_flow_change=True)
            else:
                del self.records[key]
                self._subscribed.discard(key)
            self._save()
            return {'ok': True, 'message': 'Manual position exit confirmed'}

    def add(self, key, trade_id, lots):
        """Buy more complete lots of the same manual contract and extend its SL quantity."""
        with self.lock:
            self.refresh(force=True)
            record = self._check(key, trade_id)
            p = Position.from_dict(record['position'])
            count = integer(lots, 'Add lots', 1)
            tick = self.quotes.get(p.security_id)
            now = datetime.now(IST)
            if tick is None or not 0 <= (now - tick.timestamp).total_seconds() <= 10:
                raise ValueError('Wait for a fresh option quote before adding lots')
            corr = 'MAD-' + uuid4().hex[:20]
            record['pending'] = dict(correlation_id=corr, kind='add')
            self._save()
            old_quantity = p.remaining_quantity
            old_average = p.entry_price
            try:
                fill = self.broker.add(
                    self._instrument(record), lots=count, reference_price=tick.price,
                    correlation_id=corr, product_type=p.product_type)
                new_quantity = old_quantity + fill.quantity
                p.entry_price = ((old_average * old_quantity)
                                 + (fill.average_price * fill.quantity)) / new_quantity
                p.quantity += fill.quantity
                p.remaining_quantity = new_quantity
                p.lots = new_quantity // record['lot_size']
                p.last_price = tick.price
                p.highest_price = max(p.highest_price, tick.price, fill.average_price)
                p.exit_plan['trailing_lots'] = min(
                    p.lots, max(int(p.exit_plan.get('trailing_lots', 0)), count))
                record['position'] = p.to_dict()
                record['pending']['order_id'] = fill.order_id
                self._save()
                if p.protective_order_id:
                    self.broker.update_protective_stop(p, quantity=new_quantity)
            except Exception as exc:
                record.update(armed=False, blocked='Add-lots outcome requires reconciliation: ' + str(exc))
                record['position'] = p.to_dict()
                self._save()
                raise
            record.update(position=p.to_dict(), pending=None, expected_flow_change=True,
                          notice=f'Added {count} lot(s) at {fill.average_price:.2f}', blocked=None)
            self.store.event('INFO', 'MANUAL_POSITION_ADD', strategy_id=p.strategy_id,
                             trade_id=p.trade_id, order_id=fill.order_id,
                             quantity=fill.quantity, price=fill.average_price)
            self._save()
            return {'ok': True, 'message': f'Added {count} lot(s) at {fill.average_price:.2f}'}

    def reconcile(self, key, trade_id):
        with self.lock:
            record = self.records.get(key)
            if not record or record['position']['trade_id'] != trade_id:
                raise ValueError('Position changed; refresh')
            pending = record.get('pending')
            if pending:
                order = (self.broker.order_by_id(pending['order_id']) if pending.get('order_id') else
                         self.broker.order_by_correlation(pending['correlation_id']))
                if not order:
                    raise ValueError('Broker has not confirmed the order outcome; do not retry the exit')
                status = str(order.get('orderStatus', '')).upper()
                if pending['kind'] == 'stop' and status in {'PENDING', 'CONFIRM'}:
                    record['position']['protective_order_id'] = str(order['orderId'])
                    record['position']['hard_stop_price'] = float(order.get('triggerPrice') or 0)
                elif status not in {'TRADED', 'CANCELLED', 'REJECTED', 'EXPIRED'}:
                    raise ValueError('Order is still pending; wait for Dhan confirmation')
                record['pending'] = None
            record.update(armed=False, blocked=None, notice='Reconciled; review and save exits to activate')
            record['position']['execution_pending'] = None
            self.refresh(force=True)
            if not self.available:
                raise ValueError(self.error)
            self._save()
            return {'ok': True, 'message': 'Broker position refreshed; review before activating exits'}

    def clear_stale(self, key, trade_id):
        """Remove a manual record only after a fresh exact-contract broker check."""
        with self.lock:
            record = self.records.get(key)
            if not record or record['position']['trade_id'] != trade_id:
                raise ValueError('Position changed; refresh')
            parts = key.split(':')
            if len(parts) != 3 or not all(parts):
                raise ValueError('Invalid manual position key')
            segment, security_id, product_type = (part.upper() for part in parts)
            rows, orders = self.rest.positions(), self.rest.orders()
            matching_positions = [row for row in rows
                                  if str(row.get('securityId', '')).upper() == security_id
                                  and str(row.get('exchangeSegment', '')).upper() == segment
                                  and str(row.get('productType', '')).upper() == product_type]
            if any(int(float(row.get('netQty') or 0)) != 0 for row in matching_positions):
                raise ValueError('Dhan still has an open quantity for this manual contract')
            active = [order for order in orders
                      if str(order.get('securityId', '')).upper() == security_id
                      and str(order.get('exchangeSegment', '')).upper() == segment
                      and str(order.get('productType', '')).upper() == product_type
                      and str(order.get('orderStatus', '')).upper() in OPEN_ORDER_STATUSES]
            if active:
                ids = ', '.join(str(order.get('orderId', '?')) for order in active)
                raise ValueError('Dhan still has active order(s): ' + ids)
            p = record['position']
            p['product_type'] = product_type
            self.history.append(dict(symbol=p['symbol'], trade_id=p['trade_id'],
                                     security_id=security_id, product_type=product_type,
                                     exchange_segment=segment, strategy_id=p['strategy_id'],
                                     entry_price=p['entry_price'], detected_at=p['opened_at'],
                                     highest_price=p['highest_price'], target_price=p['target_price'],
                                     hard_stop_price=p['hard_stop_price'], exit_plan=dict(p['exit_plan']),
                                     lot_size=record['lot_size'], quantity=p['remaining_quantity'],
                                     lots=p['remaining_quantity'] // record['lot_size'],
                                     reason='Manual Dhan exit confirmed broker-flat; stale record cleared',
                                     timestamp=datetime.now(IST).isoformat()))
            del self.records[key]
            self._subscribed.discard(key)
            self._enrich_history(orders)
            self.error, self.available = None, True
            self._save()
            return {'ok': True, 'message': 'Stale manual record cleared after Dhan broker verification'}

    def on_tick(self, tick, allow_exits=True):
        with self.lock:
            if not math.isfinite(tick.price) or tick.price <= 0 or not 0 <= (datetime.now(IST) - tick.timestamp).total_seconds() <= 10:
                return
            self.quotes[tick.security_id] = tick
            for key, record in list(self.records.items()):
                p = record['position']
                if p['security_id'] != tick.security_id:
                    continue
                p['last_price'] = tick.price
                old_high = p.get('highest_price') or p['entry_price']
                p['highest_price'] = max(old_high, p['entry_price'], tick.price)
                if p['highest_price'] != old_high:
                    # Persisting every new high rewrites all records + history
                    # with an fsync; once per second is enough for recovery.
                    now_mono = time.monotonic()
                    if now_mono - getattr(self, '_last_high_save', 0.0) >= 1.0:
                        self._last_high_save = now_mono
                        self._save()
                # Keep dashboard LTP/high/retrace current even while automated
                # exits are suspended for feed recovery or candle backfill.
                if not allow_exits:
                    continue
                if not record['armed'] or record.get('pending') or record.get('blocked'):
                    continue
                requested = record.get('exit_requested')
                if requested:
                    if time.monotonic() - record.get('_last_cancel_retry', 0) < 2:
                        continue
                    record['_last_cancel_retry'] = time.monotonic()
                    try:
                        self.sell(key, p['trade_id'], requested['lots'], requested['reason'])
                    except Exception as exc:
                        record['notice'] = str(exc)
                    continue
                plan = p['exit_plan']
                if late_session(datetime.now(IST)):
                    try:
                        if self._trail_signal(record, datetime.now(IST)):
                            self.sell(key, p['trade_id'], reason='Manual after-15:15 option ST exit')
                    except Exception as exc:
                        record['notice'] = str(exc)
                    continue
                reason, lots = None, None
                fixed_lots = max(0, p['remaining_quantity'] // record['lot_size'] - plan.get('trailing_lots', 0))
                # Broker SL handles the fixed stop; avoid a competing software SELL.
                if p['target_price'] > 0 and tick.price >= p['target_price'] and fixed_lots:
                    reason, lots = 'Manual target hit', fixed_lots
                elif (retrace_limit := (p['highest_price'] * float(plan.get('retrace_percent', 0)) / 100
                                         if plan.get('retrace_percent', 0)
                                         else plan.get('retrace_points', 0))) > 0 and p['highest_price'] - tick.price >= retrace_limit:
                    reason = 'Manual retrace exit'
                elif (plan.get('partial_exit_lots', 0) and not plan.get('partial_done')
                      and tick.price >= plan['partial_exit_price']):
                    reason, lots = 'Manual configured partial', plan['partial_exit_lots']
                if reason:
                    try:
                        self.sell(key, p['trade_id'], lots, reason)
                    except Exception as exc:
                        record['notice'] = str(exc)
                elif plan.get('trailing_mode') in INDEX_3M_MODES and plan.get('trailing_lots'):
                    # Also assess on fresh option ticks: the index close may
                    # have arrived before a usable option quote.
                    try:
                        if self._trail_signal(record, datetime.now(IST)):
                            self.sell(key, p['trade_id'], plan['trailing_lots'], 'Manual trailing exit')
                    except Exception as exc:
                        record['notice'] = str(exc)

    def _trail_signal(self, record, now, initialize=False):
        if record.get('warm_pending'):
            return False
        from .ma_crossover_strategy import sma_hlc3, values
        from .vwma_strategy import calculate_vwma
        p, plan = record['position'], record['position']['exit_plan']
        if late_session(now):
            return bool(option_pair_exit(self.candles, p['security_id'],
                        (record.get('opposite_instrument') or {}).get('security_id'), now))
        mode = plan.get('trailing_mode', 'OFF')
        source_id = (self.indices[INDEX_MODES[mode]].security_id
                     if mode in INDEX_MODES else p['security_id'])
        bars = self.candles.get(source_id, [])
        if mode.endswith('3M'):
            bars = aggregate_1m_to_3m(bars)
        minutes = 3 if mode.endswith('3M') else 1
        fresh_seconds = 180 if mode in INDEX_3M_MODES else 60
        if not bars or not 0 <= (now - bars[-1].timestamp - timedelta(minutes=minutes)).total_seconds() < fresh_seconds:
            return False
        bar, triggered = bars[-1], False
        if not initialize and bar.timestamp + timedelta(minutes=minutes) <= datetime.fromisoformat(plan['activated_at']):
            return False
        if mode in INDEX_MODES:
            reading = calculate_supertrend(bars, 21, 1)
            if reading.trend not in {'UP', 'DOWN'}:
                return False
            opposite = 'DOWN' if p['side'] == 'CALL' else 'UP'
            triggered = reading.trend == opposite
            plan['trend'] = reading.trend
            plan['trailing_line'] = reading.supertrend
            plan['trailing_index'] = INDEX_NAMES[INDEX_MODES[mode]]
        elif mode in {'TWO_INDICES', 'ANY_INDEX'}:
            histories = [self.candles.get(inst.security_id, []) for inst in self.indices]
            if not all(h and h[-1].timestamp == bar.timestamp for h in histories):
                return False
            trends = [calculate_supertrend(h, 21, 1).trend for h in histories]
            if any(t not in {'UP', 'DOWN'} for t in trends):
                return False
            opposite = 'DOWN' if p['side'] == 'CALL' else 'UP'
            triggered = trends.count(opposite) >= (2 if mode == 'TWO_INDICES' else 1)
        elif mode in {'SUPERTREND_1M', 'SUPERTREND_3M', 'SUPERTREND_10_2_1M', 'HELD_OPTION'}:
            reading = calculate_supertrend(bars, 21 if mode == 'HELD_OPTION' else 10,
                                           2 if mode in {'SUPERTREND_3M', 'SUPERTREND_10_2_1M'} else 1)
            triggered = reading.trend == 'DOWN' and (mode == 'SUPERTREND_10_2_1M' or plan.get('trend') == 'UP')
            if reading.trend in {'UP', 'DOWN'}:
                plan['trend'] = reading.trend
            plan['trailing_line'] = reading.supertrend
        elif mode == 'MA_CROSSOVER_1M':
            triggered = values(bars).trend == 'DOWN'
        else:
            if mode == 'VWAP_1M':
                today = [c for c in bars if c.timestamp.date() == bar.timestamp.date()]
                volume = sum(c.volume for c in today)
                line = sum(c.typical_price * c.volume for c in today) / volume if volume else None
            elif mode == 'VWMA_3M':
                line = calculate_vwma(bars, 20)
            elif mode == 'SMA14_3M':
                line = sma_hlc3(bars, 14)
            else:
                return False
            plan['trailing_line'] = line
            triggered = line is not None and bar.close < line
        stamp = bar.timestamp.isoformat()
        duplicate = plan.get('last_bar') == stamp
        plan['last_bar'] = stamp
        # Saving an option-based trail establishes its baseline; index modes are
        # different because the index candle is the operator-selected safety
        # control and is already complete when the plan is armed.
        return triggered and not duplicate and (not initialize or mode in INDEX_3M_MODES)

    def on_candle(self, candle, now):
        with self.lock:
            relevant = {r['position']['security_id'] for r in self.records.values()}
            relevant.update(inst.security_id for inst in self.indices)
            relevant.update(r['opposite_instrument']['security_id'] for r in self.records.values()
                            if r.get('opposite_instrument'))
            if candle.security_id not in relevant:
                return
            series = self.candles.setdefault(candle.security_id, [])
            if not series or series[-1].timestamp < candle.timestamp:
                series.append(candle)
                del series[:-5000]
            for key, record in list(self.records.items()):
                p, plan = record['position'], record['position']['exit_plan']
                if not record['armed'] or record.get('pending') or record.get('blocked') or not plan.get('trailing_lots'):
                    continue
                tick = self.quotes.get(p['security_id'])
                if not tick or not 0 <= (now - tick.timestamp).total_seconds() <= 10:
                    continue
                try:
                    if self._trail_signal(record, now):
                        self.sell(key, p['trade_id'], None if late_session(now) else plan['trailing_lots'],
                                  'Manual after-15:15 option ST exit' if late_session(now) else 'Manual trailing exit')
                except Exception as exc:
                    record['notice'] = str(exc)

    def status(self):
        with self.lock:
            rows = []
            for key, r in self.records.items():
                p = Position.from_dict(r['position'])
                p.lots = p.remaining_quantity // r['lot_size']
                default = default_manual_trail(r['segment'], p.lots, p.symbol)
                if not p.exit_plan:
                    p.exit_plan = default
                preferred = default['trailing_mode']
                external = self._external_orders(r)
                external_buys = [order for order in external
                                 if str(order.get('transactionType', '')).upper() != 'SELL']
                monitored = [dict(order_id=str(order.get('orderId') or ''),
                                  status=order.get('orderStatus'),
                                  order_type=order.get('orderType'),
                                  side=order.get('transactionType')) for order in external]
                notice = r['notice']
                if external and not external_buys and not r.get('exit_requested'):
                    notice = (notice + ' · ' if notice else '') + (
                        f'Monitoring {len(external)} Dhan exit order(s); will cancel before dashboard risk exit')
                rows.append(dict(key=key, **p.to_dict(), lot_size=r['lot_size'], pnl=p.unrealized_pnl,
                                 trailing_modes={preferred: TRAILING_MODES[preferred], **TRAILING_MODES},
                                 origin=r.get('origin'),
                                 armed=r['armed'], shared=r.get('shared', False),
                                 blocked=r.get('blocked') or ('External Dhan buy order pending' if external_buys else None),
                                 monitored_orders=monitored,
                                 pending=bool(r.get('pending')), notice=notice))
            today = datetime.now(IST).date().isoformat()
            trades = []
            for i, h in enumerate(self.history):
                if str(h.get('exit_time') or h.get('timestamp', ''))[:10] != today:
                    continue
                trades.append(dict(h, trade_id=h.get('trade_id', 'manual-history-' + str(i)),
                                   execution_mode='manual', strategy_id=h.get('strategy_id', 'MANUAL'),
                                   status='CLOSED' if h.get('exit_price') is not None else 'UNCONFIRMED',
                                   exit_time=h.get('exit_time') or h.get('timestamp'),
                                   exit_reason=h.get('reason'), profit_loss=h.get('pnl')))
            for row in rows:
                details = self.records[row['key']].get('entry_details', {})
                trades.append(dict(row, **{k: v for k, v in details.items() if k != 'entry_price'},
                                   execution_mode='manual', status='OPEN', profit_loss=row['pnl']))
            realized = sum(float(t.get('profit_loss') or 0) for t in trades if t['status'] == 'CLOSED')
            open_pnl = sum(float(r['pnl']) for r in rows)
            return dict(positions=rows, error=self.error, available=self.available,
                        realized_pnl=realized, open_pnl=open_pnl, total_pnl=realized + open_pnl,
                        trailing_modes=TRAILING_MODES, history_count=len(self.history), trades=trades)
