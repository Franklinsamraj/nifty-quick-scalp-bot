from __future__ import annotations

from dataclasses import dataclass
from datetime import time
from pathlib import Path
import os
from typing import Any, Literal

from dotenv import load_dotenv
import yaml


LIVE_CONFIRMATION = "I_UNDERSTAND_REAL_ORDERS"


class ConfigurationError(ValueError):
    pass


def _clock(value: object, name: str) -> time:
    try:
        hour, minute = (int(part) for part in str(value).split(":"))
        return time(hour, minute)
    except (TypeError, ValueError) as exc:
        raise ConfigurationError(f"{name} must use HH:MM") from exc


def _section(data: dict[str, Any], name: str) -> dict[str, Any]:
    value = data.get(name, {})
    if not isinstance(value, dict):
        raise ConfigurationError(f"config section {name!r} must be a mapping")
    return value


@dataclass(frozen=True)
class Settings:
    project_root: Path
    client_id: str
    access_token: str
    mode: Literal["paper", "live"]
    lots: int
    max_loss_per_trade: float
    target_points: float
    max_trades_per_strike: int
    trailing_activation_minutes: int
    strike_step: int
    entry_start: time
    entry_end: time
    square_off: time
    api_base_url: str
    market_feed_url: str
    order_feed_url: str
    nifty_security_id: str
    nifty_exchange_segment: str
    nifty_instrument_type: str
    option_exchange_segment: str
    option_instrument_type: str
    request_timeout: float
    state_database: Path
    log_file: Path
    dashboard_host: str
    dashboard_port: int
    dashboard_username: str
    dashboard_password: str
    feed_stale_seconds: float
    reconcile_seconds: float
    startup_history_minutes: int
    live_confirmation: str
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    index_name: str = "NIFTY"
    sensex_security_id: str = "51"
    sensex_strike_step: int = 100
    sensex_enabled: bool = True
    exit_lots: int = 1
    # Existing Strategy Settings
    existing_strategy_enabled: bool = True
    # Index-Supertrend workers N4 (Nifty arm) and S2 (Sensex). Set false to skip
    # their contract preparation, history backfill, feed subscriptions and ticks.
    nifty_st_arm_enabled: bool = True
    sensex_st_enabled: bool = True
    existing_strategy_product_type: str = "INTRADAY"
    # VWMA Strategy Settings
    vwma_enabled: bool = False
    vwma_product_type: str = "MARGIN"
    vwma_auto_strike: bool = True
    vwma_nifty_security_id: str = "13"
    vwma_nifty_exchange_segment: str = "IDX_I"
    vwma_call_security_id: str = ""
    vwma_call_symbol: str = ""
    vwma_call_strike: float = 0.0
    vwma_put_security_id: str = ""
    vwma_put_symbol: str = ""
    vwma_put_strike: float = 0.0
    vwma_option_expiry: str = ""
    vwma_option_lot_size: int = 65
    vwma_entry_lots: int = 1
    vwma_exit_lots: int = 1
    vwma_enable_partial_exit: bool = False
    vwma_partial_exit_lots: int = 1
    vwma_after_partial_sl_action: str = "COST"
    vwma_entry_start: time = time(9, 31)
    vwma_entry_end: time = time(14, 59)
    vwma_mandatory_exit_time: time = time(15, 10)
    vwma_enable_orb_filter: bool = False
    vwma_orb_minutes: int = 5
    vwma_length: int = 20
    vwma_nifty_ema_length: int = 20
    vwma_points_sl: float = 10.0
    vwma_points_target: float = 10.0
    vwma_enable_trailing_sl: bool = True
    vwma_enable_fixed_target: bool = True
    vwma_entry_order_type: str = "MARKET"
    vwma_order_validity: str = "DAY"
    vwma_max_order_retries: int = 2
    vwma_order_timeout_seconds: float = 5.0
    vwma_max_spread_percent: float = 1.0
    vwma_max_trades_per_day: int = 2
    vwma_max_consecutive_losses: int = 2
    vwma_max_daily_loss_rupees: float | None = None
    # MA Crossover Strategy (paper-disabled until it is explicitly enabled)
    ma_crossover_enabled: bool = False
    ma_crossover_product_type: str = "MARGIN"
    ma_crossover_auto_strike: bool = True
    ma_crossover_nifty_security_id: str = "13"
    ma_crossover_nifty_exchange_segment: str = "IDX_I"
    ma_crossover_entry_lots: int = 1
    ma_crossover_exit_lots: int = 1
    ma_crossover_target_points: float = 10.0
    ma_crossover_mandatory_exit_time: time = time(15, 15)
    # S4 shares execution defaults with S3, but has independent runtime controls.
    supertrend_enabled: bool = True
    # Cross-strategy and global risk
    allow_parallel_strategy_positions: bool = True
    allow_opposite_strategy_positions: bool = False
    global_max_daily_loss_rupees: float | None = None
    global_emergency_exit_all: bool = False
    option_stop_limit_buffer_ticks: int = 2

    def validate(self) -> None:
        if not self.client_id or not self.access_token:
            raise ConfigurationError("DHAN_CLIENT_ID and DHAN_ACCESS_TOKEN are required in .env")
        if self.mode not in {"paper", "live"}:
            raise ConfigurationError("mode must be paper or live")
        if self.lots <= 0:
            raise ConfigurationError("lots must be greater than zero")
        if self.exit_lots != self.lots:
            raise ConfigurationError("strategy exit_lots must equal entry lots; partial exits are disabled")
        if self.ma_crossover_exit_lots != self.ma_crossover_entry_lots:
            raise ConfigurationError("MA crossover exit_lots must equal entry lots; partial exits are disabled")
        if self.vwma_exit_lots != self.vwma_entry_lots:
            raise ConfigurationError("VWMA exit_lots must equal entry lots; partial exits are disabled")
        if self.max_loss_per_trade < 0:
            raise ConfigurationError("max loss per trade cannot be negative")
        if self.target_points <= 0 or self.strike_step <= 0:
            raise ConfigurationError("target_points and strike_step must be positive")
        if self.sensex_enabled and (not self.sensex_security_id.isdigit() or self.sensex_strike_step <= 0):
            raise ConfigurationError("Sensex security ID and strike step must be positive integers")
        if self.max_trades_per_strike < 0 or self.max_trades_per_strike > 100:
            raise ConfigurationError("max_trades_per_strike must be between 0 and 100")
        if self.trailing_activation_minutes < 0:
            raise ConfigurationError("trailing_activation_minutes cannot be negative")
        if self.dashboard_port < 1 or self.dashboard_port > 65535:
            raise ConfigurationError("dashboard_port must be between 1 and 65535")
        loopback = self.dashboard_host in {"127.0.0.1", "localhost", "::1"}
        if not loopback and (not self.dashboard_username or not self.dashboard_password):
            raise ConfigurationError(
                "a username and dashboard password are required off loopback")
        if self.feed_stale_seconds < 3 or self.reconcile_seconds < 1:
            raise ConfigurationError("feed/reconciliation intervals are too small")
        if self.mode == "live" and self.live_confirmation != LIVE_CONFIRMATION:
            raise ConfigurationError(
                "live mode is locked; set LIVE_TRADING_CONFIRM=" + LIVE_CONFIRMATION)
        if self.option_stop_limit_buffer_ticks < 1 or self.option_stop_limit_buffer_ticks > 100:
            raise ConfigurationError("option_stop_limit_buffer_ticks must be between 1 and 100")

        # Cross-strategy product type validation
        if self.existing_strategy_product_type == self.vwma_product_type:
            raise ConfigurationError(
                f"Existing strategy product type ({self.existing_strategy_product_type}) and "
                f"VWMA strategy product type ({self.vwma_product_type}) must be different.")

        # VWMA specific validation
        if self.vwma_enabled:
            if not self.vwma_auto_strike and (not self.vwma_call_security_id or not self.vwma_put_security_id):
                raise ConfigurationError(
                    "VWMA_CALL_SECURITY_ID and VWMA_PUT_SECURITY_ID are required when VWMA strategy is enabled without auto strike.")
            if self.vwma_entry_lots <= 0:
                raise ConfigurationError("VWMA_ENTRY_LOTS must be greater than 0.")
            if self.vwma_partial_exit_lots != 0 or self.vwma_enable_partial_exit:
                raise ConfigurationError("VWMA partial exits are disabled; set enable_partial_exit false and partial_exit_lots 0.")
            if self.vwma_partial_exit_lots > self.vwma_entry_lots:
                raise ConfigurationError("VWMA_PARTIAL_EXIT_LOTS cannot exceed VWMA_ENTRY_LOTS.")
            if self.vwma_orb_minutes not in {5, 15}:
                raise ConfigurationError("VWMA_ORB_MINUTES must be 5 or 15.")
            if not self.vwma_entry_start < self.vwma_entry_end < self.vwma_mandatory_exit_time:
                raise ConfigurationError("VWMA times must satisfy entry_start < entry_end < mandatory_exit_time.")


def load_settings(
    config_path: str | Path,
    *,
    mode: str | None = None,
    lots: int | None = None,
    max_loss_per_trade: float | None = None,
) -> Settings:
    path = Path(config_path).expanduser().resolve()
    if not path.exists():
        raise ConfigurationError(f"config file not found: {path}")
    project_root = path.parent
    load_dotenv(project_root / ".env", override=False)
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigurationError(f"cannot load {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigurationError("config root must be a mapping")
    strategy = _section(raw, "strategy")
    risk = _section(raw, "risk")
    dhan = _section(raw, "dhan")
    operations = _section(raw, "operations")
    vwma_cfg = raw.get("vwma_strategy") if "vwma_strategy" in raw else _section(raw, "vwma")
    if not isinstance(vwma_cfg, dict):
        raise ConfigurationError("config section 'vwma_strategy' must be a mapping")
    ma_cfg = _section(raw, "ma_crossover_strategy")
    st_cfg = _section(raw, "supertrend_strategy")
    sensex_cfg = _section(raw, "sensex")
    cross_strategy = _section(raw, "cross_strategy")

    def _get_bool(key: str, default: bool, *, config: dict[str, Any] = vwma_cfg,
                  config_key: str | None = None) -> bool:
        val = os.getenv(key)
        if val is None:
            return bool(config.get(config_key or key.lower(), default))
        return val.strip().lower() in {"1", "true", "yes", "on"}

    def _get_float_opt(key: str, *, config: dict[str, Any] = vwma_cfg,
                       config_key: str | None = None) -> float | None:
        val = os.getenv(key)
        if val is not None and val.strip():
            try:
                return float(val.strip())
            except ValueError:
                pass
        cfg_val = config.get(config_key or key.lower())
        if cfg_val is not None:
            try:
                return float(cfg_val)
            except (ValueError, TypeError):
                pass
        return None

    selected_mode = str(mode or os.getenv("TRADING_MODE", "paper")).lower()
    env_access_token = os.getenv("DHAN_ACCESS_TOKEN", "").strip()
    token_path = (project_root / str(operations.get(
        "access_token_file", "runtime/dhan_access_token"))).resolve()
    try:
        persisted_access_token = token_path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        persisted_access_token = ""
    except OSError as exc:
        raise ConfigurationError(f"cannot read access token file {token_path}: {exc}") from exc
    settings = Settings(
        project_root=project_root,
        client_id=os.getenv("DHAN_CLIENT_ID", "").strip(),
        # A token saved from the dashboard intentionally overrides the startup
        # environment so daily renewals survive service restarts.
        access_token=persisted_access_token or env_access_token,
        mode=selected_mode,  # type: ignore[arg-type]
        lots=int(lots if lots is not None else os.getenv(
            "TRADING_LOTS", risk.get("lots", 1))),
        exit_lots=int(os.getenv("TRADING_EXIT_LOTS", risk.get("exit_lots", risk.get("lots", 1)))),
        max_loss_per_trade=float(max_loss_per_trade if max_loss_per_trade is not None
                                 else os.getenv("MAX_LOSS_PER_TRADE_RUPEES",
                                                risk.get("max_loss_per_trade_rupees", 0))),
        target_points=float(strategy.get("target_points", 10)),
        max_trades_per_strike=int(strategy.get("max_trades_per_strike", 0)),
        trailing_activation_minutes=int(strategy.get("trailing_activation_minutes", 0)),
        strike_step=int(strategy.get("strike_step", 50)),
        entry_start=_clock(strategy.get("entry_start", "09:16"), "entry_start"),
        entry_end=_clock(strategy.get("entry_end", "15:12"), "entry_end"),
        square_off=_clock(strategy.get("square_off", "15:15"), "square_off"),
        api_base_url=str(dhan.get("api_base_url", "https://api.dhan.co/v2")).rstrip("/"),
        market_feed_url=str(dhan.get("market_feed_url", "wss://api-feed.dhan.co")),
        order_feed_url=str(dhan.get("order_feed_url", "wss://api-order-update.dhan.co")),
        nifty_security_id=str(dhan.get("nifty_security_id", "13")),
        nifty_exchange_segment=str(dhan.get("nifty_exchange_segment", "IDX_I")),
        nifty_instrument_type=str(dhan.get("nifty_instrument_type", "INDEX")),
        option_exchange_segment=str(dhan.get("option_exchange_segment", "NSE_FNO")),
        option_instrument_type=str(dhan.get("option_instrument_type", "OPTIDX")),
        request_timeout=float(dhan.get("request_timeout_seconds", 15)),
        state_database=(project_root / str(operations.get(
            "state_database", "runtime/quick_scalp_live.sqlite3"))).resolve(),
        log_file=(project_root / str(operations.get(
            "log_file", "logs/quick_scalp_live.log"))).resolve(),
        dashboard_host=str(operations.get("dashboard_host", "127.0.0.1")),
        dashboard_port=int(os.getenv("DASHBOARD_PORT", operations.get("dashboard_port", 8700))),
        dashboard_username=os.getenv("DASHBOARD_USERNAME", "").strip(),
        dashboard_password=os.getenv("DASHBOARD_PASSWORD", ""),
        feed_stale_seconds=float(operations.get("feed_stale_seconds", 12)),
        reconcile_seconds=float(operations.get("reconcile_seconds", 2)),
        startup_history_minutes=int(operations.get("startup_history_minutes", 390)),
        live_confirmation=os.getenv("LIVE_TRADING_CONFIRM", "").strip(),
        telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
        telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID", "").strip(),
        sensex_security_id=str(sensex_cfg.get("security_id", "51")),
        sensex_strike_step=int(sensex_cfg.get("strike_step", 100)),
        sensex_enabled=_get_bool("SENSEX_ENABLED", bool(sensex_cfg.get("enabled", True)), config=sensex_cfg),
        # Existing Strategy Product Type
        existing_strategy_enabled=_get_bool("EXISTING_STRATEGY_ENABLED", True),
        nifty_st_arm_enabled=_get_bool("NIFTY_ST_ARM_ENABLED", True),
        sensex_st_enabled=_get_bool("SENSEX_ST_ENABLED", True),
        existing_strategy_product_type=os.getenv(
            "EXISTING_STRATEGY_PRODUCT_TYPE", "INTRADAY").strip().upper(),
        # VWMA Strategy Settings
        vwma_enabled=_get_bool("NIFTY_VWMA_ENABLED", _get_bool("VWMA_ENABLED", bool(vwma_cfg.get("enabled", False)))),
        vwma_product_type=os.getenv("NIFTY_VWMA_PRODUCT_TYPE",
                                    os.getenv("VWMA_PRODUCT_TYPE", str(vwma_cfg.get("product_type", "MARGIN")))).strip().upper(),
        vwma_auto_strike=_get_bool("VWMA_AUTO_STRIKE",
                                   _get_bool("NIFTY_VWMA_AUTO_STRIKE", bool(vwma_cfg.get("auto_strike", True)))),
        vwma_nifty_security_id=os.getenv("VWMA_NIFTY_SECURITY_ID",
                                         str(vwma_cfg.get("nifty_security_id", "13"))).strip(),
        vwma_nifty_exchange_segment=os.getenv("VWMA_NIFTY_EXCHANGE_SEGMENT",
                                              str(vwma_cfg.get("nifty_exchange_segment", "IDX_I"))).strip(),
        vwma_call_security_id=os.getenv("VWMA_CALL_SECURITY_ID",
                                        str(vwma_cfg.get("call_security_id", ""))).strip(),
        vwma_call_symbol=os.getenv("VWMA_CALL_SYMBOL",
                                   str(vwma_cfg.get("call_symbol", ""))).strip(),
        vwma_call_strike=float(os.getenv("VWMA_CALL_STRIKE", vwma_cfg.get("call_strike", 0.0))),
        vwma_put_security_id=os.getenv("VWMA_PUT_SECURITY_ID",
                                       str(vwma_cfg.get("put_security_id", ""))).strip(),
        vwma_put_symbol=os.getenv("VWMA_PUT_SYMBOL",
                                  str(vwma_cfg.get("put_symbol", ""))).strip(),
        vwma_put_strike=float(os.getenv("VWMA_PUT_STRIKE", vwma_cfg.get("put_strike", 0.0))),
        vwma_option_expiry=os.getenv("VWMA_OPTION_EXPIRY",
                                     str(vwma_cfg.get("option_expiry", ""))).strip(),
        vwma_option_lot_size=int(os.getenv("VWMA_OPTION_LOT_SIZE",
                                            vwma_cfg.get("option_lot_size", 65))),
        vwma_entry_lots=int(os.getenv("VWMA_ENTRY_LOTS", vwma_cfg.get("entry_lots", 1))),
        vwma_exit_lots=int(os.getenv("VWMA_EXIT_LOTS", vwma_cfg.get("exit_lots", vwma_cfg.get("entry_lots", 1)))),
        vwma_partial_exit_lots=int(os.getenv("VWMA_PARTIAL_EXIT_LOTS", vwma_cfg.get("partial_exit_lots", 0))),
        vwma_entry_start=_clock(os.getenv("VWMA_ENTRY_START",
                                          vwma_cfg.get("entry_start", "09:31")), "vwma_entry_start"),
        vwma_entry_end=_clock(os.getenv("VWMA_ENTRY_END",
                                        vwma_cfg.get("entry_end", "14:59")), "vwma_entry_end"),
        vwma_mandatory_exit_time=_clock(os.getenv("VWMA_MANDATORY_EXIT_TIME",
                                                 vwma_cfg.get("mandatory_exit_time", "15:10")),
                                        "vwma_mandatory_exit_time"),
        vwma_enable_orb_filter=_get_bool("VWMA_ENABLE_ORB_FILTER", bool(vwma_cfg.get("enable_orb_filter", False))),
        vwma_orb_minutes=int(os.getenv("VWMA_ORB_MINUTES", vwma_cfg.get("orb_minutes", 5))),
        vwma_length=int(os.getenv("VWMA_LENGTH", vwma_cfg.get("vwma_length", 20))),
        vwma_nifty_ema_length=int(os.getenv("VWMA_NIFTY_EMA_LENGTH", vwma_cfg.get("nifty_ema_length", 20))),
        vwma_points_sl=float(os.getenv("VWMA_POINTS_SL", vwma_cfg.get("points_sl", 10.0))),
        vwma_points_target=float(os.getenv("VWMA_POINTS_TARGET", vwma_cfg.get("points_target", 10.0))),
        vwma_enable_trailing_sl=_get_bool("VWMA_ENABLE_TRAILING_SL", bool(vwma_cfg.get("enable_trailing_sl", True))),
        vwma_enable_fixed_target=_get_bool("VWMA_ENABLE_FIXED_TARGET", True),
        vwma_entry_order_type=os.getenv("VWMA_ENTRY_ORDER_TYPE", str(vwma_cfg.get("entry_order_type", "MARKET"))).strip().upper(),
        vwma_order_validity=os.getenv("VWMA_ORDER_VALIDITY", str(vwma_cfg.get("order_validity", "DAY"))).strip().upper(),
        vwma_max_order_retries=int(os.getenv("VWMA_MAX_ORDER_RETRIES", vwma_cfg.get("max_order_retries", 2))),
        vwma_order_timeout_seconds=float(os.getenv("VWMA_ORDER_TIMEOUT_SECONDS", vwma_cfg.get("order_timeout_seconds", 5.0))),
        vwma_max_spread_percent=float(os.getenv("VWMA_MAX_SPREAD_PERCENT", vwma_cfg.get("max_spread_percent", 1.0))),
        vwma_max_trades_per_day=int(os.getenv("VWMA_MAX_TRADES_PER_DAY", vwma_cfg.get("max_trades_per_day", 2))),
        vwma_max_consecutive_losses=int(os.getenv("VWMA_MAX_CONSECUTIVE_LOSSES", vwma_cfg.get("max_consecutive_losses", 2))),
        vwma_max_daily_loss_rupees=_get_float_opt("VWMA_MAX_DAILY_LOSS_RUPEES"),
        supertrend_enabled=_get_bool("SUPERTREND_ENABLED", bool(st_cfg.get("enabled", True)), config=st_cfg),
        ma_crossover_enabled=_get_bool("MA_CROSSOVER_ENABLED", bool(ma_cfg.get("enabled", False)), config=ma_cfg),
        ma_crossover_product_type=os.getenv("MA_CROSSOVER_PRODUCT_TYPE", str(ma_cfg.get("product_type", "MARGIN"))).strip().upper(),
        ma_crossover_auto_strike=_get_bool("MA_CROSSOVER_AUTO_STRIKE", bool(ma_cfg.get("auto_strike", True)), config=ma_cfg),
        ma_crossover_nifty_security_id=os.getenv("MA_CROSSOVER_NIFTY_SECURITY_ID", str(ma_cfg.get("nifty_security_id", "13"))).strip(),
        ma_crossover_nifty_exchange_segment=os.getenv("MA_CROSSOVER_NIFTY_EXCHANGE_SEGMENT", str(ma_cfg.get("nifty_exchange_segment", "IDX_I"))).strip(),
        ma_crossover_entry_lots=int(os.getenv("MA_CROSSOVER_ENTRY_LOTS", ma_cfg.get("entry_lots", 1))),
        ma_crossover_exit_lots=int(os.getenv("MA_CROSSOVER_EXIT_LOTS", ma_cfg.get("exit_lots", ma_cfg.get("entry_lots", 1)))),
        ma_crossover_target_points=float(os.getenv("MA_CROSSOVER_TARGET_POINTS", ma_cfg.get("target_points", 10.0))),
        ma_crossover_mandatory_exit_time=_clock(os.getenv("MA_CROSSOVER_MANDATORY_EXIT_TIME", ma_cfg.get("mandatory_exit_time", "15:15")), "ma_crossover_mandatory_exit_time"),
            allow_parallel_strategy_positions=_get_bool(
            "ALLOW_PARALLEL_STRATEGY_POSITIONS", True, config=cross_strategy,
            config_key="allow_parallel_strategy_positions"),
        allow_opposite_strategy_positions=_get_bool(
            "ALLOW_OPPOSITE_STRATEGY_POSITIONS", False, config=cross_strategy,
            config_key="allow_opposite_strategy_positions"),
        global_max_daily_loss_rupees=_get_float_opt(
            "GLOBAL_MAX_DAILY_LOSS_RUPEES", config=cross_strategy,
            config_key="global_max_daily_loss_rupees"),
        global_emergency_exit_all=_get_bool(
            "GLOBAL_EMERGENCY_EXIT_ALL", False, config=cross_strategy,
            config_key="global_emergency_exit_all"),
        option_stop_limit_buffer_ticks=int(os.getenv(
            "OPTION_STOP_LIMIT_BUFFER_TICKS",
            operations.get("option_stop_limit_buffer_ticks", 2))),
    )
    settings.validate()
    return settings
