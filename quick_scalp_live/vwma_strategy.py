from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
import logging
import math
from typing import Any, Literal
from zoneinfo import ZoneInfo

from .models import Candle, Fill, Instrument, Position, Side, TradeResult
from .indicators import calculate_supertrend

IST = ZoneInfo("Asia/Kolkata")
LOG = logging.getLogger(__name__)

VwmaState = Literal[
    "INITIALIZING",
    "WAITING_FOR_ORB",
    "MONITORING",
    "CALL_ARMED",
    "PUT_ARMED",
    "IN_POSITION",
    "DATA_INVALID",
    "DAY_LOCKED",
    "PAUSED",
    "STOPPED",
]


def calculate_vwma(candles: list[Candle], length: int = 20) -> float | None:
    """Rolling VWMA = sum(close * volume, length) / sum(volume, length)."""
    if not candles:
        return None
    window = candles[-length:]
    total_pv = sum(c.close * max(0.0, c.volume) for c in window)
    total_vol = sum(max(0.0, c.volume) for c in window)
    if total_vol <= 0:
        return None
    return total_pv / total_vol


def calculate_ema(candles: list[Candle], length: int = 20) -> float | None:
    """
    Calculate Exponential Moving Average (EMA) over candles' close prices.
    Standard EMA formula:
      multiplier k = 2 / (length + 1)
      Initial EMA = SMA of the first `length` candles (or SMA of available if fewer).
    """
    if not candles:
        return None
    closes = [c.close for c in candles]
    if len(closes) < length:
        sma = sum(closes) / len(closes)
        ema = sma
        k = 2.0 / (len(closes) + 1.0)
        for p in closes:
            ema = (p - ema) * k + ema
        return ema

    k = 2.0 / (length + 1.0)
    ema = sum(closes[:length]) / length
    for p in closes[length:]:
        ema = (p - ema) * k + ema
    return ema


def vwma_straddle_strikes(spot_price: float, strike_step: int = 50) -> tuple[float, float]:
    """
    Nearest 50-point call and put strike such that spot is between call and put strike:
    - CALL = lower boundary = floor(spot / 50) * 50
    - PUT = higher boundary = call_strike + 50
    e.g. spot 23995 -> CALL 23950, PUT 24000
         spot 24000 -> CALL 24000, PUT 24050
    """
    call_strike = math.floor(spot_price / float(strike_step)) * float(strike_step)
    put_strike = call_strike + float(strike_step)
    return call_strike, put_strike


def buffered_straddle_strikes(spot_price: float, current_call: float | None,
                              current_put: float | None, strike_step: int = 50,
                              buffer_points: float = 10.0) -> tuple[float, float]:
    """Keep the current pair until spot leaves its 10-point outer buffer."""
    if (current_call is not None and current_put is not None
            and current_call - buffer_points <= spot_price <= current_put + buffer_points):
        return float(current_call), float(current_put)
    return vwma_straddle_strikes(spot_price, strike_step)


@dataclass
class OrbRange:
    high: float | None = None
    low: float | None = None
    completed: bool = False


@dataclass
class VwmaConditionsSnapshot:
    state: str
    armed_side: Side | None
    entry_side: Side | None
    orb_high: float | None
    orb_low: float | None
    orb_completed: bool
    nifty_1m_close: float | None
    nifty_1m_ema: float | None
    nifty_1m_vwma: float | None
    nifty_3m_close: float | None
    nifty_3m_ema: float | None
    nifty_3m_vwma: float | None
    call_1m_close: float | None
    call_1m_vwma: float | None
    call_3m_close: float | None
    call_3m_vwma: float | None
    put_1m_close: float | None
    put_1m_vwma: float | None
    put_3m_close: float | None
    put_3m_vwma: float | None
    call_3m_pass: bool
    put_3m_pass: bool
    call_1m_pass: bool
    put_1m_pass: bool
    call_supertrend: float | None
    put_supertrend: float | None
    call_supertrend_trend: str
    put_supertrend_trend: str
    call_supertrend_pass: bool
    put_supertrend_pass: bool
    orb_call_pass: bool
    orb_put_pass: bool
    entry_eligible: bool
    blocking_reason: str
    position: dict[str, Any] | None
    product_type: str
    stop_price: float | None
    target_price: float | None
    daily_pnl: float
    trades_today: int
    consecutive_losses: int


class VwmaStrategy:
    """State machine and signal generation for NIFTY VWMA 3/3 strategy."""

    def __init__(
        self,
        *,
        nifty_instrument: Instrument,
        call_instrument: Instrument,
        put_instrument: Instrument,
        entry_start: time = time(9, 31),
        entry_end: time = time(14, 59),
        mandatory_exit: time = time(15, 10),
        orb_minutes: int = 5,
        enable_orb: bool = True,
        vwma_length: int = 20,
        nifty_ema_length: int = 20,
        points_sl: float = 10.0,
        points_target: float = 10.0,
        enable_trailing_sl: bool = True,
        enable_target: bool = True,
        entry_lots: int = 1,
        exit_lots: int = 1,
        enable_partial_exit: bool = True,
        partial_exit_lots: int = 1,
        partial_target_points: float = 10.0,
        after_partial_sl_action: str = "COST",
        remaining_exit_condition: str = "TRAILING_3M_VWMA",
        trailing_sl_condition: str = "1M_VWMA_PROFIT",
        product_type: str = "MARGIN",
        max_trades_per_day: int = 2,
        max_consecutive_losses: int = 2,
        max_daily_loss_rupees: float | None = None,
    ):
        self.nifty = nifty_instrument
        self.call = call_instrument
        self.put = put_instrument
        self.entry_start = entry_start
        self.entry_end = entry_end
        self.mandatory_exit = mandatory_exit
        self.orb_minutes = orb_minutes
        self.enable_orb = enable_orb
        self.vwma_length = vwma_length
        self.nifty_ema_length = nifty_ema_length
        self.points_sl = points_sl
        self.points_target = points_target
        self.enable_trailing_sl = enable_trailing_sl
        self.enable_target = enable_target
        self.entry_lots = entry_lots
        self.exit_lots = exit_lots
        self.enable_partial_exit = enable_partial_exit
        self.partial_exit_lots = partial_exit_lots
        self.partial_target_points = partial_target_points
        self.after_partial_sl_action = after_partial_sl_action.upper()
        self.remaining_exit_condition = remaining_exit_condition.upper()
        self.trailing_sl_condition = trailing_sl_condition.upper()
        self.product_type = product_type
        self.max_trades_per_day = max_trades_per_day
        self.max_consecutive_losses = max_consecutive_losses
        self.max_daily_loss_rupees = max_daily_loss_rupees

        # Candlestick history
        self.candles_1m: dict[str, list[Candle]] = {
            self.nifty.security_id: [],
            self.call.security_id: [],
            self.put.security_id: [],
        }
        self.candles_3m: dict[str, list[Candle]] = {
            self.nifty.security_id: [],
            self.call.security_id: [],
            self.put.security_id: [],
        }

        # Strategy State
        self.state: VwmaState = "INITIALIZING"
        self.armed_side: Side | None = None
        self.armed_candle_time: datetime | None = None
        self.orb = OrbRange()
        self.position: Position | None = None
        self.last_exit_at: datetime | None = None
        self.blocking_reason: str = ""

        # Daily Risk Metrics
        self.trades_today: int = 0
        self.entry_attempts_today: int = 0
        self.consecutive_losses: int = 0
        self.realized_pnl: float = 0.0
        self.day_locked: bool = False
        self.manual_paused: bool = False

    def reset_day(self) -> None:
        """Reset internal candle buffers and day state for a new session."""
        for sec_id in self.candles_1m:
            self.candles_1m[sec_id].clear()
        for sec_id in self.candles_3m:
            self.candles_3m[sec_id].clear()
        self.state = "INITIALIZING"
        self.armed_side = None
        self.armed_candle_time = None
        self.orb = OrbRange()
        self.position = None
        self.trades_today = 0
        self.entry_attempts_today = 0
        self.last_exit_at = None
        self.consecutive_losses = 0
        self.realized_pnl = 0.0
        self.day_locked = False
        self.blocking_reason = ""

    def restore_day_state(
        self,
        *,
        trades_today: int,
        consecutive_losses: int,
        realized_pnl: float,
        day_locked: bool,
        position: Position | None,
        manual_paused: bool,
        last_exit_at: datetime | None = None,
    ) -> None:
        self.trades_today = trades_today
        self.consecutive_losses = consecutive_losses
        self.realized_pnl = realized_pnl
        # Retained in persisted state for backward compatibility only.
        self.day_locked = False
        self.position = position
        self.manual_paused = manual_paused
        self.last_exit_at = last_exit_at
        if self.position is not None:
            self.state = "IN_POSITION"
        elif self.manual_paused:
            self.state = "PAUSED"

    def update_orb(self, now: datetime) -> None:
        """Calculate ORB high/low from completed 1M NIFTY candles between 09:15 and ORB end."""
        if self.orb.completed:
            return
        cutoff_minute = 15 + self.orb_minutes
        orb_end = time(9, cutoff_minute)
        nifty_candles = self.candles_1m.get(self.nifty.security_id, [])
        orb_candles = [
            c for c in nifty_candles
            if time(9, 15) <= c.timestamp.time() < orb_end
        ]
        if now.time() >= orb_end and len(orb_candles) >= self.orb_minutes:
            self.orb.high = max(c.high for c in orb_candles)
            self.orb.low = min(c.low for c in orb_candles)
            self.orb.completed = True
            LOG.info("[VWMA] [ORB] %d-min ORB established: High=%.2f, Low=%.2f",
                     self.orb_minutes, self.orb.high, self.orb.low)

    def set_contracts(self, call_instrument: Instrument, put_instrument: Instrument) -> None:
        """Update active CALL and PUT instruments and initialize candle collections."""
        self.call = call_instrument
        self.put = put_instrument
        self.candles_1m.setdefault(call_instrument.security_id, [])
        self.candles_1m.setdefault(put_instrument.security_id, [])
        self.candles_3m.setdefault(call_instrument.security_id, [])
        self.candles_3m.setdefault(put_instrument.security_id, [])

    def on_candle_1m_completed(self, candle: Candle) -> None:
        """Record completed 1-minute candle."""
        self.candles_1m.setdefault(candle.security_id, [])
        history = self.candles_1m[candle.security_id]
        if not history or candle.timestamp > history[-1].timestamp:
            history.append(candle)
        elif candle.timestamp == history[-1].timestamp:
            history[-1] = candle

    def on_candle_3m_completed(self, candle: Candle) -> None:
        """Record completed 3-minute candle and evaluate 3/3 setup arming."""
        self.candles_3m.setdefault(candle.security_id, [])
        history = self.candles_3m[candle.security_id]
        if not history or candle.timestamp > history[-1].timestamp:
            history.append(candle)
        elif candle.timestamp == history[-1].timestamp:
            history[-1] = candle

        # When all three 3M candles for this timestamp exist, evaluate setup arming
        self._evaluate_3m_setup(candle.timestamp)

    def _evaluate_3m_setup(self, candle_time: datetime) -> None:
        result = self.entry_conditions(candle_time + timedelta(minutes=3))
        self.armed_side = result.armed_side
        self.armed_candle_time = candle_time if result.armed_side else None
        if self.position is None:
            self.state = f"{result.armed_side}_ARMED" if result.armed_side else "MONITORING"

    def entry_conditions(self, now: datetime):
        from .entry_conditions import evaluate
        return evaluate(self.candles_1m, self.candles_3m,
                        {"INDEX": self.nifty.security_id, "CALL": self.call.security_id,
                         "PUT": self.put.security_id}, now, "VWMA", self.vwma_length)

    def check_entry_signal(self, now: datetime, *, require_fresh: bool = False) -> tuple[Side | None, str]:
        if self.manual_paused:
            return None, "PAUSED"
        if self.position is not None:
            return None, "POSITION_OPEN"
        if not self.entry_start <= now.time() <= self.entry_end or now.time() >= self.mandatory_exit:
            return None, "OUTSIDE_ENTRY_WINDOW"
        result = self.entry_conditions(now)
        self.armed_side = result.armed_side
        self.state = f"{result.armed_side}_ARMED" if result.armed_side else "MONITORING"
        reason = result.reason if not result.valid else (
            "ENTRY_READY" if result.entry_side else
            f"CALL {result.counts['CALL']}/8; PUT {result.counts['PUT']}/8")
        return result.entry_side, reason

    def _reentry_candle_ready(self, candle: Candle, now: datetime) -> bool:
        # Candle color and post-exit candle waiting are not entry conditions.
        return True

    def calculate_stop_price(self, entry_price: float, tick_size: float = 0.05) -> float:
        """Fixed point stop-loss for every option premium."""
        stop = entry_price - self.points_sl
        stop = max(tick_size, stop)
        return math.floor(stop / tick_size) * tick_size

    def calculate_target_price(self, entry_price: float, tick_size: float = 0.05) -> float:
        """Fixed point target for every option premium."""
        tgt = entry_price + self.points_target
        return math.ceil(tgt / tick_size) * tick_size

    def calculate_partial_target_price(self, entry_price: float, tick_size: float = 0.05) -> float:
        """Fixed point partial target for every option premium."""
        tgt = entry_price + self.partial_target_points
        return math.ceil(tgt / tick_size) * tick_size

    def update_trailing_stop(self, tick_size: float = 0.05) -> float | None:
        """
        Trailing SL calculation:
        1. Starts with default SL point (points_sl).
        2. Once position moves into profit zone (last_price > entry_price),
           trails SL with 1-minute VWMA of the active option strike.
        Ratchets hard_stop_price upwards only (never lowers).
        """
        if not self.enable_trailing_sl or self.position is None:
            return None
        pos = self.position

        # Mark in_profit_zone once price crosses above entry price
        if pos.last_price and pos.last_price > pos.entry_price:
            pos.in_profit_zone = True

        cond = (self.trailing_sl_condition or "1M_VWMA_PROFIT").upper()
        if cond in {"1M_VWMA", "1M_VWMA_PROFIT"}:
            in_profit = getattr(pos, "in_profit_zone", False) or (pos.last_price is not None and pos.last_price > pos.entry_price)
            if not in_profit:
                return None
            candles = self.candles_1m.get(pos.security_id, [])
            if not candles:
                return None
            current_vwma = calculate_vwma(candles, self.vwma_length)
            if current_vwma is None:
                return None
            candidate_stop = math.floor(current_vwma / tick_size) * tick_size
            if candidate_stop > pos.hard_stop_price:
                old_stop = pos.hard_stop_price
                pos.hard_stop_price = candidate_stop
                LOG.info("[VWMA] Trailing SL ratcheted from %.2f to %.2f based on 1M VWMA %.2f (Profit Zone)",
                         old_stop, candidate_stop, current_vwma)
                return candidate_stop

        elif cond in {"3M_VWMA_RATCHET", "3M_VWMA"}:
            candles = self.candles_3m.get(pos.security_id, [])
            if not candles:
                return None
            current_vwma = calculate_vwma(candles, self.vwma_length)
            if current_vwma is None:
                return None
            candidate_stop = math.floor(current_vwma / tick_size) * tick_size
            if candidate_stop > pos.hard_stop_price:
                old_stop = pos.hard_stop_price
                pos.hard_stop_price = candidate_stop
                LOG.info("[VWMA] Trailing SL ratcheted from %.2f to %.2f based on 3M VWMA %.2f",
                         old_stop, candidate_stop, current_vwma)
                return candidate_stop

        elif cond in {"POINTS", "POINTS_TRAILING"}:
            if pos.last_price and pos.last_price > pos.entry_price:
                trail_stop = pos.last_price - self.points_sl
                candidate_stop = math.floor(trail_stop / tick_size) * tick_size
                if candidate_stop > pos.hard_stop_price:
                    pos.hard_stop_price = candidate_stop
                    return candidate_stop

        return None

    def check_live_exits(self, ltp: float, now: datetime) -> str | None:
        """
        Check immediate LTP-based exits in priority order:
        1. Opposite strike 3M setup armed (Immediate Trend Reversal Exit)
        2. Stop-loss:
           - Default SL point initially
           - 1M VWMA Trailing SL once position moves into profit zone
        3. Mandatory 15:10 exit
        4. Target Exits (if target configured and reached)
        """
        pos = self.position
        if pos is None:
            return None

        # Priority 2: Opposite strike 3M setup armed (Immediate Trend Reversal Exit)
        if (pos.side == "CALL" and self.armed_side == "PUT") or (pos.side == "PUT" and self.armed_side == "CALL"):
            return f"Opposite Strike 3M Setup Armed ({self.armed_side} 3/3)"

        # Priority 1 & 3: Stop-loss (Default SL point, ratcheted with 1M VWMA once in profit zone)
        if ltp <= pos.hard_stop_price:
            if getattr(pos, "in_profit_zone", False) and pos.hard_stop_price > (pos.entry_price - self.points_sl):
                return "VWMA Trailing Stop Loss (1M VWMA)"
            return "VWMA Fixed Stop Loss"

        # Mandatory 15:10 exit
        effective_time = (now if now is not None else datetime.now(IST)).time()
        if effective_time >= self.mandatory_exit:
            return "15:10 Mandatory Exit"

        # Target Exits
        if self.enable_target:
            # Case A: Partial target (if partial exit is enabled, configured, and not yet filled)
            if (self.enable_partial_exit and not pos.partial_exit_filled
                    and self.partial_exit_lots > 0 and pos.lots > self.partial_exit_lots):
                partial_tgt = pos.partial_target_price or pos.target_price
                if ltp >= partial_tgt:
                    return "VWMA Partial Target Hit"

            # Case B: Full target exit
            target_applicable = False
            if not self.enable_partial_exit or self.partial_exit_lots <= 0 or pos.lots <= self.partial_exit_lots:
                # No partial exit configured for this position; full target applies
                target_applicable = True
            elif pos.partial_exit_filled and self.remaining_exit_condition in {"FULL_TARGET", "BOTH", "TRAILING_AND_TARGET"}:
                # Remaining lots trade to full target
                target_applicable = True

            if target_applicable and ltp >= pos.target_price:
                return "VWMA Full Target Hit"

        return None

    def check_candle_exits(self, ltp: float, now: datetime) -> str | None:
        """
        Check Candle-Close Exits:
        - Opposite 3M setup armed (Trend Reversal Exit)
        - Completed 1M option close < 1M VWMA (Trailing SL Exit in Profit Zone)
        - Mandatory 15:10 exit
        """
        pos = self.position
        if pos is None:
            return None

        # Check mandatory 15:10 exit
        effective_time = (now if now is not None else datetime.now(IST)).time()
        if effective_time >= self.mandatory_exit:
            return "15:10 Mandatory Exit"

        # Check opposite strike 3M setup armed (Trend Reversal Exit)
        nifty_3m_list = self.candles_3m.get(self.nifty.security_id, [])
        call_3m_list = self.candles_3m.get(self.call.security_id, [])
        put_3m_list = self.candles_3m.get(self.put.security_id, [])
        if pos.side == "CALL":
            if self.armed_side == "PUT":
                return "Opposite Strike 3M Setup Armed (PUT 3/3)"
            nifty_3m = nifty_3m_list[-1] if nifty_3m_list else None
            call_3m = call_3m_list[-1] if call_3m_list else None
            put_3m = put_3m_list[-1] if put_3m_list else None
            if nifty_3m and call_3m and put_3m:
                n_ema = calculate_ema(nifty_3m_list, self.nifty_ema_length)
                c_vwma = calculate_vwma(call_3m_list, self.vwma_length)
                p_vwma = calculate_vwma(put_3m_list, self.vwma_length)
                if n_ema and c_vwma and p_vwma:
                    if put_3m.close > p_vwma and nifty_3m.close < n_ema and call_3m.close < c_vwma:
                        return "Opposite Strike 3M Setup Armed (PUT 3/3)"

        elif pos.side == "PUT":
            if self.armed_side == "CALL":
                return "Opposite Strike 3M Setup Armed (CALL 3/3)"
            nifty_3m = nifty_3m_list[-1] if nifty_3m_list else None
            call_3m = call_3m_list[-1] if call_3m_list else None
            put_3m = put_3m_list[-1] if put_3m_list else None
            if nifty_3m and call_3m and put_3m:
                n_ema = calculate_ema(nifty_3m_list, self.nifty_ema_length)
                c_vwma = calculate_vwma(call_3m_list, self.vwma_length)
                p_vwma = calculate_vwma(put_3m_list, self.vwma_length)
                if n_ema and c_vwma and p_vwma:
                    if call_3m.close > c_vwma and nifty_3m.close > n_ema and put_3m.close < p_vwma:
                        return "Opposite Strike 3M Setup Armed (CALL 3/3)"

        # Trailing SL check:
        cond = (self.trailing_sl_condition or "1M_VWMA_PROFIT").upper()
        if cond in {"1M_VWMA", "1M_VWMA_PROFIT"}:
            if getattr(pos, "in_profit_zone", False) or ltp > pos.entry_price:
                opt_1m_list = self.candles_1m.get(pos.security_id, [])
                opt_1m = opt_1m_list[-1] if opt_1m_list else None
                opt_1m_vwma = calculate_vwma(opt_1m_list, self.vwma_length) if opt_1m_list else None
                if opt_1m and opt_1m_vwma and opt_1m.close < opt_1m_vwma:
                    return "1M Option Close < 1M VWMA (Trailing SL Exit)"
        elif cond in {"3M_VWMA_RATCHET", "3M_VWMA", "3M_VWMA_CLOSE"}:
            if ltp > pos.entry_price:
                opt_1m_list = self.candles_1m.get(pos.security_id, [])
                opt_1m = opt_1m_list[-1] if opt_1m_list else None
                opt_3m_vwma = calculate_vwma(self.candles_3m.get(pos.security_id, []), self.vwma_length)
                if opt_1m and opt_3m_vwma and opt_1m.close < opt_3m_vwma:
                    return "1M Close Below 3M VWMA (Trailing SL)"

        return None

    def on_entry_filled(self, position: Position) -> None:
        """Invoked when an entry order is confirmed filled."""
        self.position = position
        self.armed_side = None
        self.armed_candle_time = None
        self.state = "IN_POSITION"
        self.trades_today += 1

    def entry_failed(self, side: Side) -> None:
        """Invoked when an entry order is rejected by the broker."""
        self.armed_side = None
        self.armed_candle_time = None
        self.state = "MONITORING"

    def on_partial_exit_filled(self, exited_qty: int, pnl: float,
                               *, remaining_quantity_already_updated: bool = False) -> None:
        """Invoked when partial target order fills."""
        if self.position is not None:
            self.position.partial_exit_filled = True
            if not remaining_quantity_already_updated:
                current_rem = self.position.remaining_quantity or self.position.quantity
                self.position.remaining_quantity = max(0, current_rem - exited_qty)
            self.realized_pnl += pnl

            # After partial exit SL action:
            # - COST: Move SL to entry price
            # - 3M_VWMA: Move SL to 3M VWMA
            # - UNCHANGED: Keep existing hard stop
            if self.after_partial_sl_action == "COST":
                old_stop = self.position.hard_stop_price
                self.position.hard_stop_price = max(self.position.hard_stop_price, self.position.entry_price)
                LOG.info("[VWMA] Partial exit filled; moved SL to entry price (cost): %.2f (was %.2f)",
                         self.position.hard_stop_price, old_stop)
            elif self.after_partial_sl_action in {"3M_VWMA", "3M_VWMA_RATCHET"}:
                candles = self.candles_3m.get(self.position.security_id, [])
                current_3m_vwma = calculate_vwma(candles, self.vwma_length)
                if current_3m_vwma is not None:
                    candidate = math.floor(current_3m_vwma / self.position.tick_size) * self.position.tick_size
                    old_stop = self.position.hard_stop_price
                    self.position.hard_stop_price = max(self.position.hard_stop_price, candidate)
                    LOG.info("[VWMA] Partial exit filled; moved SL to 3M VWMA: %.2f (was %.2f)",
                             self.position.hard_stop_price, old_stop)

    def on_position_closed(self, result: TradeResult) -> None:
        """Invoked when position is completely closed."""
        self.last_exit_at = result.exit_fill.timestamp
        self.realized_pnl += result.pnl
        if result.pnl < 0:
            self.consecutive_losses += 1
        else:
            self.consecutive_losses = 0

        self.position = None
        self.state = "MONITORING"

    def apply_runtime_settings(
        self,
        *,
        enable_orb: bool | None = None,
        points_sl: float | None = None,
        points_target: float | None = None,
        entry_lots: int | None = None,
        exit_lots: int | None = None,
        enable_partial_exit: bool | None = None,
        partial_exit_lots: int | None = None,
        partial_target_points: float | None = None,
        after_partial_sl_action: str | None = None,
        remaining_exit_condition: str | None = None,
        trailing_sl_condition: str | None = None,
    ) -> None:
        if enable_orb is not None:
            self.enable_orb = bool(enable_orb)
        if points_sl is not None:
            self.points_sl = float(points_sl)
        if points_target is not None:
            self.points_target = float(points_target)
        if entry_lots is not None:
            self.entry_lots = int(entry_lots)
        if exit_lots is not None:
            self.exit_lots = int(exit_lots)
        if enable_partial_exit is not None:
            self.enable_partial_exit = bool(enable_partial_exit)
        if partial_exit_lots is not None:
            self.partial_exit_lots = int(partial_exit_lots)
        if partial_target_points is not None:
            self.partial_target_points = float(partial_target_points)
        if after_partial_sl_action is not None:
            self.after_partial_sl_action = str(after_partial_sl_action).upper()
        if remaining_exit_condition is not None:
            self.remaining_exit_condition = str(remaining_exit_condition).upper()
        if trailing_sl_condition is not None:
            self.trailing_sl_condition = str(trailing_sl_condition).upper()

    def _latest_matching_candle(self, security_id: str, minutes: int,
                                timestamp: datetime) -> Candle | None:
        collection = self.candles_3m.get(security_id, []) if minutes == 3 else self.candles_1m.get(security_id, [])
        for c in reversed(collection):
            if c.timestamp == timestamp:
                return c
        return None

    def get_conditions_snapshot(self, now: datetime) -> VwmaConditionsSnapshot:
        """Compile a full diagnostics conditions snapshot for API and monitoring."""
        n_1m_list = self.candles_1m.get(self.nifty.security_id, [])
        c_1m_list = self.candles_1m.get(self.call.security_id, [])
        p_1m_list = self.candles_1m.get(self.put.security_id, [])

        n_3m_list = self.candles_3m.get(self.nifty.security_id, [])
        c_3m_list = self.candles_3m.get(self.call.security_id, [])
        p_3m_list = self.candles_3m.get(self.put.security_id, [])

        n_1m = n_1m_list[-1] if n_1m_list else None
        c_1m = c_1m_list[-1] if c_1m_list else None
        p_1m = p_1m_list[-1] if p_1m_list else None

        n_3m = n_3m_list[-1] if n_3m_list else None
        c_3m = c_3m_list[-1] if c_3m_list else None
        p_3m = p_3m_list[-1] if p_3m_list else None

        nifty_1m_ema = calculate_ema(n_1m_list, self.nifty_ema_length)
        nifty_1m_vwma = calculate_vwma(n_1m_list, self.vwma_length)
        call_1m_vwma = calculate_vwma(c_1m_list, self.vwma_length)
        put_1m_vwma = calculate_vwma(p_1m_list, self.vwma_length)

        nifty_3m_ema = calculate_ema(n_3m_list, self.nifty_ema_length)
        nifty_3m_vwma = calculate_vwma(n_3m_list, self.vwma_length)
        call_3m_vwma = calculate_vwma(c_3m_list, self.vwma_length)
        put_3m_vwma = calculate_vwma(p_3m_list, self.vwma_length)

        call_3m_pass = bool(c_3m and n_3m and p_3m and call_3m_vwma and nifty_3m_ema and put_3m_vwma
                            and c_3m.close > call_3m_vwma and n_3m.close > nifty_3m_ema and p_3m.close < put_3m_vwma)
        put_3m_pass = bool(p_3m and n_3m and c_3m and put_3m_vwma and nifty_3m_ema and call_3m_vwma
                           and p_3m.close > put_3m_vwma and n_3m.close < nifty_3m_ema and c_3m.close < call_3m_vwma)

        call_1m_pass = bool(c_1m and n_1m and p_1m and call_1m_vwma and nifty_1m_ema and put_1m_vwma
                            and c_1m.close > call_1m_vwma and n_1m.close > nifty_1m_ema and p_1m.close < put_1m_vwma)
        put_1m_pass = bool(p_1m and n_1m and c_1m and put_1m_vwma and nifty_1m_ema and call_1m_vwma
                           and p_1m.close > put_1m_vwma and n_1m.close < nifty_1m_ema and c_1m.close < call_1m_vwma)
        call_st = calculate_supertrend(c_1m_list, 10, 2.0)
        put_st = calculate_supertrend(p_1m_list, 10, 2.0)

        orb_call_pass = bool(self.orb.completed and self.orb.high is not None and n_1m and n_1m.close > self.orb.high)
        orb_put_pass = bool(self.orb.completed and self.orb.low is not None and n_1m and n_1m.close < self.orb.low)

        eligible_side, reason = self.check_entry_signal(now, require_fresh=True)

        return VwmaConditionsSnapshot(
            state=self.state,
            armed_side=self.armed_side,
            entry_side=eligible_side,
            orb_high=self.orb.high,
            orb_low=self.orb.low,
            orb_completed=self.orb.completed,
            nifty_1m_close=n_1m.close if n_1m else None,
            nifty_1m_ema=nifty_1m_ema,
            nifty_1m_vwma=nifty_1m_vwma,
            nifty_3m_close=n_3m.close if n_3m else None,
            nifty_3m_ema=nifty_3m_ema,
            nifty_3m_vwma=nifty_3m_vwma,
            call_1m_close=c_1m.close if c_1m else None,
            call_1m_vwma=call_1m_vwma,
            call_3m_close=c_3m.close if c_3m else None,
            call_3m_vwma=call_3m_vwma,
            put_1m_close=p_1m.close if p_1m else None,
            put_1m_vwma=put_1m_vwma,
            put_3m_close=p_3m.close if p_3m else None,
            put_3m_vwma=put_3m_vwma,
            call_3m_pass=call_3m_pass,
            put_3m_pass=put_3m_pass,
            call_1m_pass=call_1m_pass,
            put_1m_pass=put_1m_pass,
            call_supertrend=call_st.supertrend,
            put_supertrend=put_st.supertrend,
            call_supertrend_trend=call_st.trend,
            put_supertrend_trend=put_st.trend,
            call_supertrend_pass=call_st.trend == "UP",
            put_supertrend_pass=put_st.trend == "UP",
            orb_call_pass=orb_call_pass,
            orb_put_pass=orb_put_pass,
            entry_eligible=eligible_side is not None,
            blocking_reason=reason,
            position=self.position.to_dict() if self.position else None,
            product_type=self.product_type,
            stop_price=self.position.hard_stop_price if self.position else None,
            target_price=self.position.target_price if self.position else None,
            daily_pnl=self.realized_pnl,
            trades_today=self.trades_today,
            consecutive_losses=self.consecutive_losses,
        )
