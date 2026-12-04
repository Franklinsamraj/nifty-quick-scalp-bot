"""Asynchronous broker margin estimates and unsettled BUY reservations."""
from concurrent.futures import ThreadPoolExecutor
from threading import RLock
import math
import time


class ExecutionBudget:
    def __init__(self, client, *, clock=time.monotonic):
        self.client, self.clock = client, clock
        self.lock = RLock()
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='entry-margin')
        self.pending, self.estimates, self.reservations = {}, {}, {}

    @staticmethod
    def _matching_positions(snapshot, reservation):
        return [row for row in snapshot['positions']
                if str(row.get('securityId')) == reservation['security_id']
                and str(row.get('productType', '')).upper() == reservation['product']
                and str(row.get('exchangeSegment', reservation['exchange'])) == reservation['exchange']]

    def estimate(self, instrument, quantity, price, product):
        key = instrument.exchange_segment, instrument.security_id, quantity, product
        with self.lock:
            for other, completed in list(self.pending.items()):
                if other == key or not completed.done():
                    continue
                self.pending.pop(other)
                try:
                    result, submitted, stamp = self._unpack(completed.result())
                    total, brokerage = float(result.get('totalMargin', 0)), float(result.get('brokerage', 0))
                    if math.isfinite(total) and total > 0 and math.isfinite(brokerage) and brokerage >= 0:
                        self.estimates[other] = (stamp, submitted,
                                                 max(total, other[2] * submitted) * 1.01 + max(50, brokerage))
                except Exception:
                    pass
            future = self.pending.get(key)
            if future is not None and future.done():
                self.pending.pop(key)
                try:
                    result, submitted_price, stamp = self._unpack(future.result())
                except Exception as exc:
                    raise ValueError('Broker margin estimate unavailable: ' + str(exc)) from exc
                total = float(result.get('totalMargin', 0))
                brokerage = float(result.get('brokerage', 0))
                if not math.isfinite(total) or total <= 0 or not math.isfinite(brokerage) or brokerage < 0:
                    raise ValueError('Broker returned an invalid margin estimate')
                self.estimates[key] = (stamp, submitted_price,
                                       max(total, quantity * submitted_price) * 1.01 + max(50, brokerage))
                if len(self.estimates) > 128:
                    oldest = min(self.estimates, key=lambda item: self.estimates[item][0])
                    self.estimates.pop(oldest, None)
            value = self.estimates.get(key)
            if value and self.clock() - value[0] <= 10 and abs(price - value[1]) <= value[1] * .01:
                return value[2]
            if key not in self.pending:
                self._submit(key, instrument, quantity, price, product)
            raise ValueError('Broker margin estimate is refreshing; no BUY submitted')

    def _submit(self, key, instrument, quantity, price, product):
        """Queue one asynchronous /margincalculator request. Caller holds self.lock."""
        if len(self.pending) >= 32:
            raise ValueError('Margin service is busy; waiting for current requests')
        payload = dict(dhanClientId=self.client.client_id,
                       exchangeSegment=instrument.exchange_segment,
                       transactionType='BUY', quantity=quantity,
                       productType=product, securityId=instrument.security_id,
                       price=price)
        def fetch():
            result = self.client.request('POST', '/margincalculator', payload=payload)
            # Stamp when the broker answered, not when someone later harvests it.
            return result.get('data', result), price, self.clock()
        self.pending[key] = self.executor.submit(fetch)

    def _unpack(self, payload):
        """(data, price[, answered_at]) -> (data, price, answered_at)."""
        stamp = payload[2] if len(payload) > 2 else self.clock()
        return payload[0], payload[1], stamp

    def prewarm(self, instrument, quantity, price, product, refresh_after=5.0):
        """Keep an estimate fresh ahead of a likely entry. Never raises.

        estimate() only trusts a value for 10 s, so a cold or expired estimate
        makes the first signal start the lookup instead of sending the BUY.
        Refreshing at ``refresh_after`` seconds keeps the old value valid until
        the new one lands, so entries never see a gap.
        """
        key = instrument.exchange_segment, instrument.security_id, quantity, product
        with self.lock:
            try:
                self.estimate(instrument, quantity, price, product)  # harvests finished fetches
            except ValueError:
                return  # fetch just started, still in flight, or service busy
            value = self.estimates.get(key)
            if (value and key not in self.pending
                    and self.clock() - value[0] >= refresh_after):
                try:
                    self._submit(key, instrument, quantity, price, product)
                except ValueError:
                    pass

    def available(self, snapshot):
        funds = snapshot['funds']
        available = float(funds.get('availabelBalance', funds.get('availableBalance')))
        if not math.isfinite(available) or available < 0:
            raise ValueError('Invalid broker available balance')
        started = snapshot.get('request_started_at', snapshot['captured_at'])
        with self.lock:
            for correlation, reservation in list(self.reservations.items()):
                if reservation.get('settled_at') is None or started <= reservation['settled_at']:
                    continue
                rows = self._matching_positions(snapshot, reservation)
                net = sum(int(float(row.get('netQty') or 0)) for row in rows)
                # Cumulative purchases remain visible after a completed exit.
                # A timer or an unrelated balance change cannot prove settlement.
                purchases = sum(int(float(row.get('buyQty') or 0)) for row in rows)
                if (net >= reservation['expected_net']
                        or purchases >= reservation['expected_buy_qty']):
                    self.reservations.pop(correlation)
            return max(0, available - sum(row['amount'] for row in self.reservations.values()))

    def reserve(self, correlation, amount, instrument, quantity, product, snapshot):
        with self.lock:
            if correlation in self.reservations:
                raise ValueError('Entry already has an unresolved funds reservation')
            if not math.isfinite(amount) or amount <= 0 or quantity <= 0:
                raise ValueError('Invalid entry reservation')
            available = self.available(snapshot)
            if available < amount:
                raise ValueError(f'Insufficient reserved funds: need Rs.{amount:.2f}; available Rs.{available:.2f}')
            identity = dict(security_id=instrument.security_id, product=product.upper(),
                            exchange=instrument.exchange_segment)
            rows = self._matching_positions(snapshot, identity)
            previous_net = sum(int(float(row.get('netQty') or 0)) for row in rows)
            previous_buy = sum(int(float(row.get('buyQty') or 0)) for row in rows)
            self.reservations[correlation] = dict(amount=amount, security_id=instrument.security_id,
                                                  product=product.upper(), expected_net=previous_net + quantity,
                                                  exchange=instrument.exchange_segment,
                                                  expected_buy_qty=previous_buy + quantity,
                                                  created_at=self.clock(), settled_at=None)

    def settle(self, correlation):
        with self.lock:
            if correlation in self.reservations:
                self.reservations[correlation]['settled_at'] = self.clock()

    def reject(self, correlation):
        with self.lock:
            self.reservations.pop(correlation, None)

    def status(self):
        with self.lock:
            return dict(pending_estimates=len(self.pending), reservations=len(self.reservations),
                        reserved=sum(row['amount'] for row in self.reservations.values()),
                        oldest_reservation_seconds=max(
                            (max(0, self.clock() - row['created_at']) for row in self.reservations.values()), default=0),
                        unresolved_reservations=sum(row['settled_at'] is None for row in self.reservations.values()))
