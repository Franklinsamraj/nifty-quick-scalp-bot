from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from typing import Any, Literal


Side = Literal["CALL", "PUT"]


def normalize_tick_size(value: float) -> float:
    tick = float(value)
    return tick / 100.0 if tick >= 1 else tick


@dataclass(frozen=True)
class Instrument:
    security_id: str
    exchange_segment: str
    instrument_type: str
    symbol: str
    strike: float | None = None
    side: Side | None = None
    expiry: date | None = None
    lot_size: int = 1
    tick_size: float = 0.05

    def __post_init__(self) -> None:
        object.__setattr__(self, "tick_size", normalize_tick_size(self.tick_size))


@dataclass(frozen=True)
class Tick:
    security_id: str
    timestamp: datetime
    price: float
    cumulative_volume: float | None = None


@dataclass(frozen=True)
class Candle:
    security_id: str
    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float

    @property
    def typical_price(self) -> float:
        return (self.high + self.low + self.close) / 3.0


@dataclass(frozen=True)
class EntrySignal:
    side: Side
    timestamp: datetime
    trigger_price: float
    running_vwap: float
    limit_price: float | None = None


@dataclass(frozen=True)
class ExitSignal:
    timestamp: datetime
    reason: str
    reference_price: float


@dataclass
class Position:
    trade_id: str
    side: Side
    security_id: str
    symbol: str
    strike: float
    quantity: int
    lots: int
    entry_price: float
    target_price: float
    hard_stop_price: float
    tick_size: float
    opened_at: datetime
    broker_order_id: str | None = None
    protective_order_id: str | None = None
    last_price: float | None = None
    highest_price: float | None = None
    strategy_id: str = "EXISTING"
    product_type: str = "INTRADAY"
    remaining_quantity: int | None = None
    partial_exit_filled: bool = False
    partial_target_price: float | None = None
    in_profit_zone: bool = False
    exit_plan: dict[str, Any] = field(default_factory=dict)
    execution_pending: str | None = None
    is_reentry: bool = False
    entry_stage: int = 0
    execution_broker: str = "dhan"

    def __post_init__(self) -> None:
        self.tick_size = normalize_tick_size(self.tick_size)
        self.entry_stage = max(0, int(self.entry_stage))
        self.is_reentry = self.entry_stage > 0 or self.is_reentry
        if self.remaining_quantity is None:
            self.remaining_quantity = self.quantity
        if self.highest_price is None:
            self.highest_price = max(self.entry_price, self.last_price or self.entry_price)

    def record_price(self, price: float) -> None:
        """Record the latest premium and its best level since this trade opened."""
        self.last_price = price
        self.highest_price = max(self.highest_price or self.entry_price, price)

    @property
    def entry_time(self) -> datetime:
        """Compatibility alias used by notifications and persisted trade records."""
        return self.opened_at

    @property
    def unrealized_pnl(self) -> float:
        price = self.entry_price if self.last_price is None else self.last_price
        qty = self.remaining_quantity if self.remaining_quantity is not None else self.quantity
        return (price - self.entry_price) * qty

    @property
    def retrace_from_high(self) -> float:
        """Premium points retraced from the post-entry high to the latest price."""
        price = self.entry_price if self.last_price is None else self.last_price
        return max(0.0, (self.highest_price or self.entry_price) - price)

    def to_dict(self) -> dict[str, Any]:
        value = asdict(self)
        value["opened_at"] = self.opened_at.isoformat()
        return value

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> "Position":
        payload = dict(value)
        payload["opened_at"] = datetime.fromisoformat(str(payload["opened_at"]))
        return cls(**payload)


@dataclass(frozen=True)
class Fill:
    order_id: str
    correlation_id: str
    security_id: str
    quantity: int
    average_price: float
    timestamp: datetime
    status: str = "TRADED"
    strategy_id: str = "EXISTING"
    product_type: str = "INTRADAY"


@dataclass(frozen=True)
class TradeResult:
    exit_fill: Fill
    reason: str
    pnl: float
    is_partial: bool = False
    strategy_id: str = "EXISTING"
