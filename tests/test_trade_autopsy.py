from datetime import date, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from quick_scalp_live.marketdata import DhanApiError
from quick_scalp_live.models import Candle
from quick_scalp_live.runner import TradingBot
from quick_scalp_live.trade_autopsy import compute, expiry_from_symbol

IST = ZoneInfo("Asia/Kolkata")
T0 = datetime(2026, 11, 19, 9, 40, tzinfo=IST)


def bars(sid, rows):
    return [Candle(sid, T0 + timedelta(minutes=i), o, h, l, c, 1) for i, (o, h, l, c) in enumerate(rows)]


PUT_TRADE = dict(trade_id="T1", strategy_id="NIFTY_INDEX_CONSENSUS", execution_mode="live", side="PUT",
                 symbol="NIFTY 23 NOV 25150 PUT", strike=25150.0, security_id="64450", quantity=130,
                 remaining_quantity=0, entry_time=T0.isoformat(), exit_time=(T0 + timedelta(minutes=3)).isoformat(),
                 entry_price=150.0, exit_price=160.0, profit_loss=1300.0, status="CLOSED",
                 entry_index_price=25200.0, exit_index_price=25180.0)


def test_put_autopsy_measures_option_and_index_in_the_trades_direction():
    option = bars("64450", [(150, 152, 148, 151), (151, 170, 150, 168), (168, 169, 155, 158), (158, 161, 157, 160)])
    index = bars("13", [(25200, 25205, 25190, 25195), (25195, 25196, 25160, 25165),
                        (25165, 25190, 25164, 25185), (25185, 25186, 25178, 25180)])
    out = compute(PUT_TRADE, option, index, now=T0 + timedelta(hours=1))
    assert out["closed"] and out["points"] == 10.0 and out["pnl"] == 1300.0
    o = out["option"]
    assert (o["peak"], o["low"]) == (170, 148)
    assert o["peak_profit"] == 20 * 130 and o["given_back"] == 10 * 130 and o["kept_pct"] == 50.0
    assert o["low_worth"] == -2 * 130 and o["travel"] == 22
    i = out["index"]
    assert (i["high"], i["low"]) == (25205, 25160)
    assert i["captured"] == 20.0                     # a PE wants the index to fall: 25200 -> 25180
    assert i["favour_peak"] == 40.0 and i["favour_peak_level"] == 25160   # best: the index low
    assert i["favour_low"] == -5.0                   # worst: the index high, 5 points against
    t = out["tracking"]
    assert t["capture"] == 0.5                       # 10 premium points / 20 index points
    assert t["premium_per_index"] == round(22 / 45, 3)
    assert t["moneyness"] == -50.0                   # PE 25150 with the index at 25200: 50 OTM
    assert t["expiry"] == "2026-11-23" and t["days_to_expiry"] == 4
    assert out["held_seconds"] == 180 and out["candles"] == 4
    assert out["chart"]["option"][0]["time"] == int(T0.timestamp()) + 19800


def test_open_trade_uses_the_live_price_and_remaining_quantity():
    trade = dict(PUT_TRADE, status="OPEN", exit_time=None, exit_price=None, profit_loss=None,
                 side="CALL", remaining_quantity=65)
    option = bars("64450", [(150, 155, 149, 154)])
    out = compute(trade, option, [], now=T0 + timedelta(minutes=1), last_price=157.0)
    assert not out["closed"] and out["exit_price"] == 157.0 and out["pnl"] == 7 * 65
    assert out["option"]["peak"] == 157.0             # the live price counts as reached
    assert out["index"]["captured"] is None and out["tracking"]["capture"] is None


def test_missing_candles_still_give_the_basic_numbers():
    out = compute(PUT_TRADE, [], [], now=T0 + timedelta(hours=1))
    assert out["candles_missing"] and out["points"] == 10.0 and out["option"]["peak"] == 160.0


@pytest.mark.parametrize("symbol,traded,expiry", [
    ("NIFTY 23 NOV 25150 CALL", date(2026, 11, 19), date(2026, 11, 23)),
    ("SENSEX 01 JAN 81000 PUT", date(2026, 12, 30), date(2027, 1, 1)),
    ("NIFTY-22500-PE", date(2026, 11, 19), None),
])
def test_expiry_is_read_from_the_symbol(symbol, traded, expiry):
    assert expiry_from_symbol(symbol, traded) == expiry


def autopsy_bot(trade, read):
    bot = object.__new__(TradingBot)
    bot.store = SimpleNamespace(trade=lambda trade_id: trade if trade and trade_id == trade["trade_id"] else None)
    bot.rest = SimpleNamespace(cached_intraday=read)
    bot._subscribed_instruments = {}
    bot.latest_prices = {}
    return bot


def test_runner_rebuilds_the_contract_and_reports_pending_history():
    seen = []

    def read(instrument, start, end):
        seen.append((instrument.security_id, instrument.exchange_segment, instrument.instrument_type, start.time()))
        raise DhanApiError("Finalized candles are refreshing in background")
    sensex = dict(PUT_TRADE, strategy_id="SENSEX_ST13_INDEX_CONSENSUS", security_id="821869")
    result = autopsy_bot(sensex, read).trade_autopsy("T1")
    assert result["pending"] and result["status_code"] == 202
    assert seen[0][:3] == ("821869", "BSE_FNO", "OPTIDX") and seen[0][3].hour == 9


def test_runner_computes_from_history_and_404s_unknown_trades():
    def read(instrument, start, end):
        return bars(instrument.security_id, [(150, 152, 148, 151), (151, 170, 150, 168),
                                             (168, 169, 155, 158), (158, 161, 157, 160)])
    bot = autopsy_bot(PUT_TRADE, read)
    assert bot.trade_autopsy("T1")["option"]["peak"] == 170
    assert bot.trade_autopsy("NOPE")["status_code"] == 404
