from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
import math

from .models import Candle, EntrySignal, ExitSignal, Instrument, Position, Side

def one_step_itm_strikes(spot: float, step: int = 50) -> tuple[float, float]:
    """Nearest ITM CALL/PUT; exact ATM moves one strike to each side."""
    if not math.isfinite(float(spot)) or spot <= 0 or step <= 0:
        raise ValueError("spot and strike step must be positive")
    scaled = float(spot) / step
    if math.isclose(scaled, round(scaled), abs_tol=1e-9):
        atm = round(scaled) * step
        return float(atm - step), float(atm + step)
    return float(math.floor(scaled) * step), float(math.ceil(scaled) * step)


def itm_plus_one_strikes(spot: float, step: int = 50) -> tuple[float, float]:
    call_itm, put_itm = one_step_itm_strikes(spot, step)
    return call_itm - step, put_itm + step


QS_STRIKE_RULES = ("ITM+1", "ATM")


def quick_scalp_strikes(spot: float, step: int, rule: str = "ITM+1",
                        call_offset: int = 0, put_offset: int = 0) -> tuple[float, float]:
    """Quick Scalp CALL/PUT strikes from the 09:15 close (= the price at 09:16:00).

    ITM+1 (the original rule): the second strike in the money on each side.
    ATM: the nearest strike, moved by the offsets: +2 = two strikes ITM, -1 = one OTM
    (CALL: ATM - offset steps; PUT: ATM + offset steps), as for the Nifty ST deployments.
    """
    if str(rule).upper() != "ATM":
        return itm_plus_one_strikes(spot, step)
    if not math.isfinite(float(spot)) or spot <= 0 or step <= 0:
        raise ValueError("spot and strike step must be positive")
    atm = math.floor((float(spot) + step / 2) / step) * step
    return float(atm - int(call_offset) * step), float(atm + int(put_offset) * step)


@dataclass
class VwapAccumulator:
    price_volume: float = 0.0
    volume: float = 0.0
    _minutes: dict[datetime, Candle] = field(default_factory=dict, repr=False)

    def load(self, candles: list[Candle]) -> None:
        self._minutes = {candle.timestamp.replace(second=0, microsecond=0): candle
                         for candle in candles}
        self._recalculate()

    def add(self, candle: Candle) -> None:
        self._minutes[candle.timestamp.replace(second=0, microsecond=0)] = candle
        self._recalculate()

    def _recalculate(self) -> None:
        self.price_volume = sum(c.typical_price * max(0.0, c.volume)
                                for c in self._minutes.values())
        self.volume = sum(max(0.0, c.volume) for c in self._minutes.values())

    @property
    def value(self) -> float | None:
        return None if self.volume <= 0 else self.price_volume / self.volume

    def projected(self, current: Candle | None) -> float | None:
        if current is None or current.volume <= 0:
            return self.value
        minute = current.timestamp.replace(second=0, microsecond=0)
        existing = self._minutes.get(minute)
        pv = self.price_volume
        volume = self.volume
        if existing is not None:
            pv -= existing.typical_price * max(0.0, existing.volume)
            volume -= max(0.0, existing.volume)
        pv += current.typical_price * current.volume
        volume += current.volume
        return None if volume <= 0 else pv / volume


@dataclass
class LegState:
    instrument: Instrument
    opening_high: float
    vwap: VwapAccumulator = field(default_factory=VwapAccumulator)
    previous_close: float | None = None
    trade_count: int = 0
    max_trades: int | None = None  # None means unlimited re-entries
    last_exit_time: datetime | None = None
    pending: bool = False
    _locked: bool = False
    candles: list[Candle] = field(default_factory=list, repr=False)

    @property
    def used(self) -> bool:
        if self._locked:
            return True
        if self.max_trades is not None and self.max_trades > 0:
            return self.trade_count >= self.max_trades
        return False

    @used.setter
    def used(self, value: bool) -> None:
        self._locked = bool(value)


class QuickScalpStrategy:
    """Pure signal state for the live 09:15-high/VWAP strategy."""

    def __init__(self, entry_start: time, entry_end: time, square_off: time,
                 trailing_sl_points: float = 10.0, max_trades_per_strike: int | None = None,
                 trailing_activation_minutes: int = 0, reentry_vwap_gap: float = 20.0,
                 reentry_vwap_gap_max: float = 20.0):
        self.entry_start = entry_start
        self.entry_end = entry_end
        self.square_off = square_off
        self.trailing_sl_points = float(trailing_sl_points)
        self.max_trades_per_strike = 1
        self.trailing_activation_minutes = int(trailing_activation_minutes)
        self.legs: dict[Side, LegState] = {}
        self.position: Position | None = None
        self.day_locked = False
        self.reentry_vwap_gap = float(reentry_vwap_gap)
        self.reentry_vwap_gap_max = float(reentry_vwap_gap_max)

    def configure_leg(self, side: Side, instrument: Instrument, opening_high: float,
                      history: list[Candle]) -> None:
        if instrument.side != side:
            raise ValueError("instrument side does not match leg")
        opening = [c for c in history if c.timestamp.time() == time(9, 15)]
        if not opening:
            raise ValueError(f"{side} history has no exact 09:15 candle")
        leg = LegState(instrument=instrument, opening_high=float(opening_high),
                       max_trades=self.max_trades_per_strike)
        leg.vwap.load(history)
        leg.candles = list(history)
        leg.previous_close = history[-1].close if history else None
        self.legs[side] = leg

    def restore_used(self, sides: set[str]) -> None:
        for side, leg in self.legs.items():
            leg.used = side in sides

    def try_entry(self, side: Side, timestamp: datetime, price: float,
                  running_candle: Candle | None,
                  nifty_spot: float | None = None,
                  nifty_vwap: float | None = None) -> EntrySignal | None:
        if side not in self.legs:
            return None
        leg = self.legs[side]
        if self.position is not None:
            return None
        now = timestamp.time()
        vwap = leg.vwap.projected(running_candle)
        if (leg.trade_count >= 1 or leg.used or leg.pending
                or leg.previous_close is None or vwap is None or now < time(9, 16)):
            return None

        # Do not reuse the same running 1-minute candle after a tick-based exit.
        if leg.last_exit_time is not None:
            current_minute = timestamp.replace(second=0, microsecond=0)
            exit_minute = leg.last_exit_time.replace(second=0, microsecond=0)
            if current_minute <= exit_minute:
                return None

        # NIFTY Spot vs NIFTY VWAP filter:
        # CALL requires Nifty Spot > Nifty VWAP
        # PUT requires Nifty Spot < Nifty VWAP
        if nifty_spot is not None and nifty_vwap is not None:
            if side == "CALL" and nifty_spot <= nifty_vwap:
                return None
            if side == "PUT" and nifty_spot >= nifty_vwap:
                return None

        # Strike Conditions:
        # 1. Option LTP >= 09:15 high
        # 2. Option LTP >= Strike 1-min VWAP
        if price < leg.opening_high or price < vwap:
            return None
        if sum(item.trade_count for item in self.legs.values()) >= 1:
            # Re-entry requires option premium to clear VWAP by more than the
            # SL points configured in Entry and exit settings, without chasing
            # an option that has moved beyond the index-specific maximum gap.
            gap = price - vwap
            if (gap <= self.reentry_vwap_gap + 1e-9
                    or gap > self.reentry_vwap_gap_max + 1e-9):
                return None

        leg.pending = True
        return EntrySignal(side, timestamp, max(leg.opening_high, price), vwap)

    def entry_filled(self, position: Position) -> None:
        leg = self.legs[position.side]
        leg.pending = False
        leg.trade_count += 1
        self.position = position

    def entry_failed(self, side: Side) -> None:
        self.legs[side].pending = False

    def update_trailing_sl(self, current_vwap: float | None,
                           timestamp: datetime | None = None) -> float | None:
        if self.position is None or current_vwap is None:
            return None
        pos = self.position
        if (timestamp is not None and self.trailing_activation_minutes > 0
                and timestamp < pos.opened_at + timedelta(minutes=self.trailing_activation_minutes)):
            return None
        rounded_vwap = math.ceil((current_vwap - 1e-12) / pos.tick_size) * pos.tick_size
        if rounded_vwap > pos.hard_stop_price:
            pos.hard_stop_price = rounded_vwap
            return rounded_vwap
        return pos.hard_stop_price

    def add_completed_candle(self, side: Side, candle: Candle) -> ExitSignal | None:
        leg = self.legs[side]
        leg.vwap.add(candle)
        leg.candles = [*leg.candles[-299:], candle]
        vwap = leg.vwap.value
        leg.previous_close = candle.close
        if (self.position is not None and self.position.side == side
                and vwap is not None and candle.close < vwap):
            return ExitSignal(candle.timestamp, "1M Close Below VWAP", candle.close)
        return None

    def square_off_signal(self, now: datetime, reference_price: float) -> ExitSignal | None:
        # Square-off time is now an entry cutoff, not a forced position exit.
        return None

    def position_closed(self, exit_time: datetime | None = None,
                        exit_price: float | None = None) -> None:
        del exit_price
        if self.position is not None:
            side = self.position.side
            if side in self.legs:
                self.legs[side].last_exit_time = exit_time
        self.position = None
        self.day_locked = False


@dataclass
class RiskManager:
    max_loss_per_trade: float
    realized_pnl: float = 0.0
    trailing_sl_points: float = 10.0

    def hard_stop_price(self, entry_price: float, quantity: int, tick_size: float,
                        vwap: float | None = None) -> float:
        if quantity <= 0 or tick_size <= 0:
            raise ValueError("quantity and tick size must be positive")
        if vwap is not None:
            raw = vwap
        else:
            hard_floor = entry_price - self.trailing_sl_points
            if self.max_loss_per_trade > 0:
                loss_cap = entry_price - (self.max_loss_per_trade / quantity)
                hard_floor = max(hard_floor, loss_cap)
            raw = hard_floor
        if raw >= entry_price:
            raw = entry_price - tick_size
        raw = max(tick_size, raw)
        return math.ceil((raw - 1e-12) / tick_size) * tick_size

    def open_pnl(self, entry_price: float, current_price: float, quantity: int) -> float:
        return (current_price - entry_price) * quantity

    def exit_reason(self, position: Position, current_price: float) -> str | None:
        open_pnl = self.open_pnl(position.entry_price, current_price, position.quantity)
        if self.max_loss_per_trade > 0 and open_pnl <= -self.max_loss_per_trade:
            return "Maximum Loss Per Trade"
        if current_price <= position.hard_stop_price:
            original = position.exit_plan.get("original_stop_price") if position.exit_plan else None
            if (original is not None
                    and position.hard_stop_price > float(original) + position.tick_size / 2):
                return "Trailing SL Hit"
            return "Fixed SL Hit"
        return None

    def book(self, pnl: float) -> None:
        self.realized_pnl += pnl
