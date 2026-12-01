"""Run the real DashboardServer with synthetic data so the Updated Dashboard and Strategy pages
can be checked in a browser:  python deployment/preview_deployment_pages.py [port]   (login: op / pw)."""
import json
import math
import random
import sys
import threading
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import os
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from quick_scalp_live.dashboard import DashboardServer
from quick_scalp_live.deployments import param_specs
from quick_scalp_live.deployment_names import auto_name
from quick_scalp_live.marketdata import aggregate_1m_to_3m, aggregate_1m_to_5m
from quick_scalp_live.models import Candle

IST = ZoneInfo("Asia/Kolkata")
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8791
random.seed(7)
NOW = datetime.now(IST).replace(second=0, microsecond=0)
OPEN = NOW.replace(hour=9, minute=15)
if NOW < OPEN + timedelta(minutes=90):
    OPEN = NOW - timedelta(minutes=150)
BASE_PRICE = {"13": 22560.0, "51": 73040.0, "46001": 142.0, "46002": 118.0, "51001": 310.0, "46003": 96.0}


def series(sid):
    rng, price, out, t = random.Random(int(sid)), BASE_PRICE[sid], [], OPEN
    vol = price * (0.0009 if len(sid) == 2 else 0.012)
    while t <= NOW:
        o = price
        c = max(1.0, o + rng.gauss(0, vol))
        out.append(Candle(sid, t, round(o, 2), round(max(o, c) + abs(rng.gauss(0, vol / 2)), 2),
                          round(min(o, c) - abs(rng.gauss(0, vol / 2)), 2), round(c, 2), rng.randint(50, 900)))
        price, t = c, t + timedelta(minutes=1)
    return out


SERIES = {sid: series(sid) for sid in BASE_PRICE}


def candles(security_id, tf, st=None, st_tfs=()):
    from quick_scalp_live.runner import TradingBot
    if tf not in (1, 3, 5, 15):
        return {"ok": False, "status_code": 422, "error": "tf must be 1, 3, 5 or 15"}
    bars = SERIES.get(security_id)
    if bars is None:
        return {"ok": False, "status_code": 404, "error": "Instrument is not subscribed yet"}
    if security_id == "51001":
        return {"ok": False, "status_code": 202, "pending": True, "error": "refreshing"}
    minutes = bars
    bars = TradingBot._chart_aggregate(bars, tf)
    payload = {"ok": True, "security_id": security_id, "symbol": "X", "tf": tf,
               "candles": [{"time": int(b.timestamp.timestamp()) + 19800, "open": b.open, "high": b.high,
                            "low": b.low, "close": b.close, "volume": b.volume} for b in bars]}
    if st:
        from quick_scalp_live.indicators import supertrend_series
        line = [{"time": int(b.timestamp.timestamp()) + 19800, "value": round(v, 2), "trend": t}
                for b, (v, t) in zip(bars, supertrend_series(bars, int(st[0]), float(st[1]))) if v is not None]
        last = line[-1] if line else None
        payload.update(supertrend=line, st={"period": int(st[0]), "multiplier": float(st[1]),
                       "value": last and last["value"], "trend": last and last["trend"],
                       "closed_value": line[-2]["value"] if len(line) > 1 else None,
                       "closed_trend": line[-2]["trend"] if len(line) > 1 else None})
        if st_tfs:
            now = datetime.now(IST)
            payload["st_multi"] = {str(o): TradingBot._supertrend_summary(
                TradingBot._chart_aggregate(minutes, o), o, (int(st[0]), float(st[1])), OPEN, now)
                for o in sorted(set(st_tfs))}
    return payload


def iso(minutes_ago):
    return (NOW - timedelta(minutes=minutes_ago)).isoformat()


def trade(i, sid, sec, symbol, side, mins_in, mins_out, pin, pout, qty, mode="paper"):
    closed = pout is not None
    return dict(trade_id=f"T{i}", strategy_id=sid, security_id=sec, symbol=symbol, side=side,
                entry_time=iso(mins_in), exit_time=iso(mins_out) if closed else None, entry_price=pin,
                exit_price=pout, quantity=qty, remaining_quantity=0 if closed else qty,
                profit_loss=round((pout - pin) * qty, 2) if closed else None,
                status="CLOSED" if closed else "OPEN", execution_mode=mode, lots=1,
                # index level and delta captured at entry / exit (analysis columns)
                entry_index_price=22540.0 + i * 3, exit_index_price=(22540.0 + i * 3 + (12 if side == "CALL" else -9)) if closed else None,
                entry_delta=0.52 if side == "CALL" else -0.48, exit_delta=(0.61 if side == "CALL" else -0.55) if closed else None)


DEPLOYMENTS = [
    dict(strategy_id="NIFTY_QS1_EXISTING", mode="paper", phase="MONITORING", manual_paused=False, realized_pnl=1820.5,
         message="Waiting for entry conditions", position=None,
         deployment=dict(id="NIFTY_QS1_EXISTING", name="Nifty scalp · 2 lots", type="QS_NIFTY", label="Nifty Quick Scalp",
                         mode="paper", created_at=iso(300), params={}),
         trade_controls=dict(entry_lots=2, target_points=12, sl_points=8, trailing_mode="VWAP_1M", trailing_lots=0),
         contracts={"CALL": dict(security_id="46001", symbol="NIFTY-22650-CE", strike=22650, lot_size=65)}),
    dict(strategy_id="NIFTY_N22_INDEX_CONSENSUS", mode="paper", phase="MONITORING", manual_paused=True, realized_pnl=-640.0,
         message="Paused", position=None,
         deployment=dict(id="NIFTY_N22_INDEX_CONSENSUS", name="N2 · 5m exit", type="N2", label="Nifty Supertrend (N2)",
                         mode="paper", created_at=iso(200), params={}),
         trade_controls=dict(entry_lots=3, target_points=0, sl_points=9, exit_rule="INDEX_ST_3M"),
         contracts={"PUT": dict(security_id="46002", symbol="NIFTY-22500-PE", strike=22500, lot_size=65)}),
    dict(strategy_id="SENSEX_QS3_EXISTING", mode="paper", phase="MONITORING", manual_paused=False, realized_pnl=0,
         message="", position=None,
         deployment=dict(id="SENSEX_QS3_EXISTING", name="Sensex slow chart", type="QS_SENSEX", label="Sensex Quick Scalp",
                         mode="paper", created_at=iso(100), params={}),
         trade_controls=dict(entry_lots=1, target_points=20, sl_points=0),
         contracts={"CALL": dict(security_id="51001", symbol="SENSEX-73000-CE", strike=73000, lot_size=20)}),
]

LADDER_PLAN = dict(exit_rule="INDEX_ST_3M", target_percent=0, ladder=[
    dict(name="T1", price=131.0, trigger="points", value=10, qty="lots", amount=1, done=True, result="Exited 1 lot(s)"),
    dict(name="T2", price=145.2, trigger="percent", value=20, qty="percent", amount=50, done=False, result=None)])
SIG = ["NiftyStWorker", "live", "INTRADAY", "ATM", 0, 0, None, None]
for n, (name, lots) in enumerate((("N2 live · ladder T1/T2", 3), ("N2 live · fixed 10 pts", 2)), start=5):
    sid = f"NIFTY_N2{n}_INDEX_CONSENSUS"
    DEPLOYMENTS.append(dict(
        strategy_id=sid, mode="live", phase="POSITION_OPEN", manual_paused=False, realized_pnl=420.0 * n,
        message="", entry_signature=SIG,
        position=dict(trade_id=f"NICL-{n}", symbol="NIFTY-22500-PE", side="PUT", security_id="46002", lots=lots,
                      quantity=65 * lots, remaining_quantity=65 * lots, entry_price=121.0, last_price=133.5,
                      highest_price=136.0, hard_stop_price=111.0, target_price=121.0,
                      exit_plan=dict(LADDER_PLAN, combined_order_id="NICL-COMBINED", combined_members=["A", "B"],
                                     target_enabled=False)),
        deployment=dict(id=sid, name=name, type="N2", label="Nifty Supertrend (N2)", mode="live",
                        created_at=iso(90), params={}, source="NIFTY_N22_INDEX_CONSENSUS" if n == 6 else None),
        trade_controls=dict(entry_lots=lots, target_points=10 if n == 6 else 0, sl_points=10, exit_rule="INDEX_ST_3M",
                            exit_ladder=[dict(trigger="points", value=10, qty="lots", amount=1),
                                         dict(trigger="percent", value=20, qty="percent", amount=50)] if n == 5 else [],
                            strike_mode="PREMIUM" if n == 6 else "ATM", target_premium=200, premium_use="TRADE",
                            call_strike_offset=0, put_strike_offset=0),
        contracts={"PUT": dict(security_id="46002", symbol="NIFTY-22500-PE", strike=22500, lot_size=65)}))

def qs_legs(call_sid, put_sid, prefix, strike, ltp_call, ltp_put):
    def leg(side, sid, ltp, high, vwap, checks):
        return dict(symbol=f"{prefix}-{strike}-{'CE' if side == 'CALL' else 'PE'}", strike=strike, security_id=sid,
                    lot_size=65, opening_high=high, vwap=vwap, projected_vwap=vwap, last_price=ltp, trade_count=0,
                    entry_checks=checks)
    base = dict(daily_entry_available=True, reentry_debounce=True, reentry_vwap_gap=True,
                within_entry_window=True, feed_safe=True, entry_feed_ready=True)
    return {"CALL": leg("CALL", call_sid, ltp_call, 150.0, 141.2,
                        dict(base, option_above_opening_high=True, option_above_projected_vwap=True, nifty_vwap_bias=True)),
            "PUT": leg("PUT", put_sid, ltp_put, 131.0, 126.4,
                       dict(base, option_above_opening_high=False, option_above_projected_vwap=False, nifty_vwap_bias=False))}


def n2_signals(call_symbol, put_symbol):
    return dict(valid=True, required_count=2,
                checks={"CALL": {"NIFTY_5M": True, "NIFTY_3M": True}, "PUT": {"NIFTY_5M": False, "NIFTY_3M": False}},
                values={"NIFTY_5M": {"trend": "UP", "fresh": True}, "NIFTY_3M": {"trend": "UP", "fresh": True}},
                option_signals={"CALL": dict(symbol=call_symbol, trend="DOWN", fresh=True, green=False),
                                "PUT": dict(symbol=put_symbol, trend="DOWN", fresh=True, green=False)})


for row in DEPLOYMENTS:
    if row["deployment"]["type"] == "N2":
        row["index_signals"] = n2_signals("NIFTY-22550-CE", "NIFTY-22500-PE")
        row["conditions"] = {"blocking_reason": "WAITING_FOR_SELECTED_OPTION_GREEN"}
        row["contracts"] = {"CALL": dict(security_id="46001", symbol="NIFTY-22550-CE", strike=22550, ltp=150.5),
                            "PUT": dict(security_id="46002", symbol="NIFTY-22500-PE", strike=22500, ltp=133.5)}
    elif row["deployment"]["type"] == "QS_NIFTY":
        row["legs"] = qs_legs("46001", "46002", "NIFTY", 22650, 150.5, 118.0)
        row["nifty_spot"], row["nifty_vwap"] = 22561.0, 22540.5
DEPLOYMENTS[-1]["premium_strikes"] = dict(mode="TRADE", picks={"CALL": 22600, "PUT": 22450},
    trade_contracts={"CALL": dict(symbol="NIFTY-22600-CE", strike=22600, security_id="46003", ltp=96.0)}, error=None)

TRADES = [
    trade(1, "EXISTING", "46001", "NIFTY-22650-CE", "CALL", 110, 80, 128.0, 141.5, 65, "live"),
    trade(2, "EXISTING", "46001", "NIFTY-22650-CE", "CALL", 60, 45, 139.0, 133.0, 65, "live"),
    trade(3, "NIFTY_INDEX_CONSENSUS", "46002", "NIFTY-22500-PE", "PUT", 95, 70, 120.0, 131.0, 130),
    trade(4, "NIFTY_INDEX_CONSENSUS", "46002", "NIFTY-22500-PE", "PUT", 30, 5, None, None, 130) if False else
    trade(4, "NIFTY_INDEX_CONSENSUS", "46002", "NIFTY-22500-PE", "PUT", 20, 0, 121.0, None, 130),
    trade(5, "NIFTY_QS1_EXISTING", "46001", "NIFTY-22650-CE", "CALL", 70, 40, 132.0, 150.0, 130),
    trade(6, "NIFTY_N22_INDEX_CONSENSUS", "46002", "NIFTY-22500-PE", "PUT", 50, 30, 119.0, 112.5, 195),
]
for t in TRADES:                       # an open position's contract trades near the chart's last price
    if t["status"] == "OPEN":
        t["ltp"] = 118.0


def preview_oi_profiles():
    """A synthetic Nifty chain around spot, so the in-trade OI strip has something to show."""
    from quick_scalp_live import oi_profile
    spot = SERIES["13"][-1].close
    chain = {}
    for strike in range(22300, 23350, 50):
        d = (strike - spot) / 50
        ce_oi = 4e6 * math.exp(-((d - 3) ** 2) / 18) + 6e5
        pe_oi = 4.5e6 * math.exp(-((d + 4) ** 2) / 20) + 5e5
        ce = dict(last_price=max(1.0, 90 - d * 22), previous_close_price=max(1.0, 95 - d * 21),
                  oi=ce_oi, previous_oi=ce_oi * (0.8 + 0.05 * (d % 4)), security_id=46001 if strike == 22550 else 70000 + strike)
        pe = dict(last_price=max(1.0, 90 + d * 22), previous_close_price=max(1.0, 84 + d * 23),
                  oi=pe_oi, previous_oi=pe_oi * (1.15 - 0.06 * (d % 5)), security_id=46002 if strike == 22500 else 80000 + strike)
        chain[f"{strike}.000000"] = {"ce": ce, "pe": pe}
    profile = oi_profile.build(chain, spot, tracked={"46001", "46002"})
    return [dict(profile, index_id="13", expiry=NOW.date().isoformat(), at=NOW.isoformat(timespec="seconds"), age_seconds=12)]


def status():
    last = lambda sid: SERIES[sid][-1].close
    return dict(
        ok=True, timestamp=NOW.isoformat(), trading_date=NOW.date().isoformat(), phase="MONITORING",
        market_feed_connected=True, feed_safe_for_entries=True,
        recent=dict(trades=TRADES),
        existing_strategy=dict(strategy_id="EXISTING", mode="live", phase="MONITORING", manual_paused=False,
                               realized_pnl=7660.0, position=None, message="Flat — waiting for a signal",
                               trade_controls=dict(entry_lots=3, target_points=15, sl_points=10, trailing_mode="VWAP_1M", trailing_lots=0),
                               legs=qs_legs("46001", "46002", "NIFTY", 22650, 150.5, 118.0), nifty_spot=22561.0, nifty_vwap=22540.5,
                               conditions={"blocking_reason": ""}),
        sensex_existing_strategy=dict(strategy_id="SENSEX_EXISTING", mode="paper", phase="MONITORING", manual_paused=True,
                                      realized_pnl=0, position=None, message="Paused",
                                      trade_controls=dict(entry_lots=1, target_points=20, sl_points=0, trailing_mode="VWAP_1M", trailing_lots=0),
                                      legs={"CALL": dict(security_id="51001", symbol="SENSEX-73000-CE")}),
        index_consensus_strategy=dict(strategy_id="NIFTY_INDEX_CONSENSUS", mode="paper", phase="IN_TRADE", manual_paused=False,
                                      realized_pnl=715.0, message="",
                                      position=dict(trade_id="T4", symbol="NIFTY-22500-PE", side="PUT", security_id="46002",
                                                    quantity=130, remaining_quantity=130, entry_price=121.0, last_price=118.0,
                                                    hard_stop_price=112.0, target_price=140.0, lots=2, exit_plan=LADDER_PLAN),
                                      trade_controls=dict(entry_lots=2, target_points=0, sl_points=9, exit_rule="INDEX_ST_3M"),
                                      index_signals=n2_signals("NIFTY-22550-CE", "NIFTY-22500-PE"),
                                      conditions={"blocking_reason": "IN_TRADE"},
                                      contracts={"CALL": dict(security_id="46001", symbol="NIFTY-22550-CE", strike=22550, ltp=150.5),
                                                 "PUT": dict(security_id="46002", symbol="NIFTY-22500-PE", strike=22500, ltp=118.0)}),
        deployments=DEPLOYMENTS,
        oi_profiles=preview_oi_profiles(),
        option_greeks={"46001": dict(delta=0.5321, iv=11.2, at=NOW.isoformat(), age_seconds=8),
                       "46002": dict(delta=-0.4412, iv=12.0, at=NOW.isoformat(), age_seconds=8),
                       "46003": dict(delta=0.6105, iv=11.5, at=NOW.isoformat(), age_seconds=8)},
        index_prices={"13": last("13"), "51": last("51")},
        global_risk=dict(operational_halted=False, halt_reason=None, halted_at=None, closed_profit_halt_rupees=20000.0,
                         global_pnl_lock=None, global_pnl_lock_triggered=False, allow_parallel_strategy_positions=True,
                         allow_opposite_strategy_positions=False, global_max_daily_loss=None),
        recovery=dict(restart_paused_strategies=["NIFTY_QS1_EXISTING", "SENSEX_EXISTING"]),
        position_edits={"NICL-5": [dict(at=NOW.isoformat(), action="deployment_control:trail",
                                       changes={"exit_rule": ["INDEX_ST_3M", "HELD_ST_1M"]})]},
        position_extremes={"T4": dict(low=112.8, high=131.5, seeded=True),
                           "NICL-5": dict(low=119.2, high=136.0, seeded=True),
                           "NICL-6": dict(low=119.2, high=136.0, seeded=True)},
        dhan_account=dict(available=36969.6, utilized=12878.0, withdrawable=34963.34, sod_limit=47842.64,
                          collateral=0, overall_pnl=2642.25, broker_reported_pnl=2642.25, estimated_charges=637.1,
                          approx_pnl_after_charges=2005.15, approx_pnl_after_charges_peak=3120.4, charges_source="ESTIMATED_DHAN_TRADE_BOOK",
                          charges_captured_at=NOW.isoformat(), error=None),
        pnl_by_mode={"live": dict(realized_pnl=12280.0, open_pnl=4063.0, total_pnl=16343.0, open_count=2, open_pnl_peak=5210.5, realized_pnl_peak=13050.0, total_pnl_high=18450.0, total_pnl_high_at=iso(150), total_pnl_low=-1200.0, total_pnl_low_at=iso(320)),
                     "paper": dict(realized_pnl=1896.0, open_pnl=-390.0, total_pnl=1506.0)})


def control(action, payload):
    if action != "deployment_control":
        return {"ok": True, "message": "ok"}
    cmd, sid = payload.get("command"), payload.get("id")
    if cmd == "create":
        n = len(DEPLOYMENTS) + 4
        kind = payload["type"]
        row = dict(strategy_id=f"NIFTY_QS{n}_EXISTING", mode="paper", phase="PAUSED", manual_paused=True, realized_pnl=0,
                   position=None, message="", deployment=dict(id=f"NIFTY_QS{n}_EXISTING", name=auto_name(kind, payload.get("params", {})), type=kind,
                   label="Nifty Quick Scalp", mode="paper", created_at=iso(0), params=payload.get("params", {})),
                   trade_controls=payload.get("params", {}), contracts={})
        if payload.get("params", {}).get("entry_lots", 1) < 1:
            return {"ok": False, "status_code": 422, "error": "Lots must be between 1 and 100"}
        DEPLOYMENTS.append(row)
        return {"ok": True, "message": f"{row['deployment']['name']} deployed to paper (paused). Press Start to run it."}
    row = next((r for r in DEPLOYMENTS if r["strategy_id"] == sid), None)
    if row is None:
        return {"ok": False, "status_code": 404, "error": "Unknown or retired deployment"}
    if cmd == "start":
        row["manual_paused"] = False
    elif cmd == "pause":
        row["manual_paused"] = True
    elif cmd == "update":
        row["trade_controls"].update(payload.get("params", {}))
    elif cmd == "retire":
        row.update(retired=True, position=None)
    elif cmd == "ladder":
        return {"ok": True, "message": f"Exit ladder saved: {len(payload.get('exit_ladder') or [])} pending level(s)"}
    elif cmd == "clone":
        return {"ok": True, "message": f"{row['deployment']['name']} copy deployed to {payload.get('mode', 'paper').upper()} (paused)."}
    return {"ok": True, "message": "saved"}


import tempfile
from pathlib import Path
from quick_scalp_live.models import Position
from quick_scalp_live.store import StateStore
STORE = StateStore(Path(tempfile.mkdtemp()) / "preview.sqlite3")
for i, (sid, mode, days) in enumerate((("NIFTY_INDEX_CONSENSUS", "live", 0), ("NIFTY_N25_INDEX_CONSENSUS", "live", 1),
                                       ("EXISTING", "live", 2), ("NIFTY_QS1_EXISTING", "paper", 0))):
    STORE.record_entry(Position(f"LOG{i}", "PUT", "46002", "NIFTY-22500-PE", 22500, 130, 2, 121.0, 140.0, 111.0, 0.05,
                                NOW - timedelta(days=days, minutes=40), strategy_id=sid), mode)
# A few days of closed live trades for the record page.
import sqlite3 as _sqlite3
_rng = random.Random(11)
with _sqlite3.connect(STORE.path) as _db:
    for _n in range(36):
        _sid = ("NIFTY_INDEX_CONSENSUS", "EXISTING", "SENSEX_ST13_INDEX_CONSENSUS")[_n % 3]
        _side = "CALL" if _rng.random() < .55 else "PUT"
        _day = (NOW - timedelta(days=5 - _n // 7)).replace(hour=9, minute=20) + timedelta(minutes=_rng.randint(0, 330))
        _entry = round(_rng.uniform(35, 340), 2)
        _exit = round(max(1, _entry + _rng.gauss(4, 18)), 2)
        _qty = 20 if _sid.startswith("SENSEX") else 65 * _rng.choice((1, 2, 3))
        _idx = 81900.0 if _sid.startswith("SENSEX") else 25200.0
        _move = (_exit - _entry) / 0.5 * (1 if _side == "CALL" else -1)
        _db.execute("""INSERT INTO trades (trade_id,trading_date,execution_mode,side,security_id,symbol,strike,lots,
            quantity,entry_time,entry_price,target_price,hard_stop_price,tick_size,exit_time,exit_price,exit_reason,
            profit_loss,status,strategy_id,product_type,remaining_quantity,highest_price,entry_index_price,exit_index_price)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (f"REC{_n}", _day.date().isoformat(), "live", _side, str(90000 + _n),
             ("SENSEX 19 NOV 81900 " if _sid.startswith("SENSEX") else "NIFTY 23 NOV 25200 ") + _side, _idx, 1, _qty,
             _day.isoformat(), _entry, 0, 0, 0.05, (_day + timedelta(minutes=_rng.randint(3, 50))).isoformat(), _exit,
             _rng.choice(("Retrace Exit", "Fixed Target Hit", "Nifty 3m close 25177.45 above Supertrend 25152.95 (21,1)", "Ladder T1 Target")),
             round((_exit - _entry) * _qty, 2), "CLOSED", _sid, "INTRADAY", 0,
             round(max(_entry, _exit) + abs(_rng.gauss(6, 5)), 2) if _n % 4 else None,
             _idx, _idx + _move))
# Entry intents and refusals for the signal funnel: every mock trade filled on its first
# or second attempt, plus refused, rejected and blocked signals that never became a leg.
with _sqlite3.connect(STORE.path) as _db:
    _rows = _db.execute("SELECT trade_id, entry_time, strategy_id, side FROM trades WHERE trade_id LIKE 'REC%'").fetchall()
    for _tid, _entry, _sid, _side in _rows:
        _at = datetime.fromisoformat(_entry)
        if int(_tid[3:]) % 4 == 0:
            _db.execute("INSERT INTO order_intents (correlation_id,created_at,role,payload_json,strategy_id,execution_mode,status,outcome_reason) VALUES (?,?,?,?,?,?,?,?)",
                        (_tid + "-r", (_at - timedelta(seconds=5)).isoformat(), "ENTRY", json.dumps({"side": _side}), _sid, "live", "FAILED",
                         "Broker margin estimate is refreshing; no BUY submitted"))
        _db.execute("INSERT INTO order_intents (correlation_id,created_at,role,payload_json,strategy_id,execution_mode,status,outcome_reason) VALUES (?,?,?,?,?,?,?,?)",
                    (_tid, (_at - timedelta(seconds=2)).isoformat(), "ENTRY", json.dumps({"side": _side}), _sid, "live", "FILLED", None))
    for _n in range(9):
        _sid = ("NIFTY_INDEX_CONSENSUS", "SENSEX_ST13_INDEX_CONSENSUS", "EXISTING")[_n % 3]
        _at = (NOW - timedelta(days=_n % 5)).replace(hour=10 + _n % 4, minute=3 + _n, second=3)
        _reason = ("Broker margin estimate is refreshing; no BUY submitted",
                   "RMS:34226111835206:You have insufficient funds. Please add Rs.309.57 to trade.",
                   "Insufficient funds: estimated premium Rs.22260.00; available Rs.19227.18. Check funds and explicitly resume.")[_n % 3]
        _db.execute("INSERT INTO order_intents (correlation_id,created_at,role,payload_json,strategy_id,execution_mode,status,outcome_reason) VALUES (?,?,?,?,?,?,?,?)",
                    (f"MISS{_n}", _at.isoformat(), "ENTRY", json.dumps({"side": "CALL" if _n % 2 else "PUT"}), _sid, "live", "FAILED", _reason))
    for _n in range(3):
        _at = (NOW - timedelta(days=_n)).replace(hour=9, minute=16, second=34)
        _db.execute("INSERT INTO events (timestamp,level,event,payload_json,strategy_id) VALUES (?,?,?,?,?)",
                    (_at.isoformat(), "INFO", "ENTRY_BLOCKED_POLICY", json.dumps({"side": "CALL", "reason": "ENTRY_SAFETY_SNAPSHOT_STALE"}), "EXISTING"))
# More legs for the setups page: an archived worker with a long losing run, and enough
# recent N2 legs for a verdict.
with _sqlite3.connect(STORE.path) as _db:
    for _n in range(38):
        _old = _n < 24
        _sid = "NIFTY_VWMA" if _old else "NIFTY_INDEX_CONSENSUS"
        _day = (NOW - timedelta(days=(60 - _n // 4) if _old else (_n - 24) // 3)).replace(hour=9 + _n % 5, minute=20 + _n % 30)
        _entry = 100.0 + _n
        _exit = _entry + ((-4 if _n % 3 else 3) if _old else (9 if _n % 4 else -5))
        _db.execute("""INSERT INTO trades (trade_id,trading_date,execution_mode,side,security_id,symbol,strike,lots,
            quantity,entry_time,entry_price,target_price,hard_stop_price,tick_size,exit_time,exit_price,exit_reason,
            profit_loss,status,strategy_id,product_type,remaining_quantity) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (f"SET{_n}", _day.date().isoformat(), "live", "CALL", "47000", "NIFTY 23 NOV 25200 CALL", 25200, 1, 65,
             _day.isoformat(), _entry, 0, 0, 0.05, (_day + timedelta(minutes=12)).isoformat(), _exit, "Target",
             round((_exit - _entry) * 65, 2), "CLOSED", _sid, "INTRADAY", 0))
# Screener mock: a prepared universe, a few scans and one pick (display only).
from quick_scalp_live import screener as _scr
_ss = _scr.ScreenerStore(STORE.path.parent / "screener.sqlite3")
_ss.set_status("prepare", {"ok": True, "at": NOW.replace(hour=8, minute=35).isoformat(), "universe": 40,
                           "with_volume_baseline": 40, "events": {"TCS": "Financial Results"},
                           "events_source": "NSE event calendar", "fno_stocks": 218})
_ss.set_status("scan", {"ok": True, "at": NOW.isoformat(), "market": "open", "instruments": 801, "seconds": 0.11,
                        "scored": 40, "picks_new": 0})
_names = [("RELIANCE", 1, 1, 1, 0.8, 0.6, 0.9, 0.8, 0.4), ("HDFCBANK", 2, 1, -1, -0.9, -0.7, -0.8, -0.6, -0.3),
          ("ICICIBANK", 3, 0, 1, 0.4, 0.2, 0.5, 0.3, 0.1), ("INFY", 4, 0, -1, -0.3, 0.0, -0.4, -0.2, 0.0),
          ("SBIN", 5, 0, 1, 0.9, 0.7, 0.8, 0.9, 0.2), ("TCS", 6, 0, 1, 0.7, 0.6, 0.6, 0.9, 0.3),
          ("AXISBANK", 7, 0, 1, 0.1, 0.0, 0.2, 0.0, 0.0), ("LT", 8, 0, -1, -0.2, -0.1, 0.0, -0.4, -0.1)]
for _k in range(6):
    _ts = NOW - timedelta(minutes=5 * (5 - _k))
    _rows = []
    for _sym, _rank, _pick, _dir, _oi, _rv, _fl, _st, _rs in _names:
        _f = 0.4 + 0.12 * _k
        _c = {"oi": _oi * _f, "rvol": _rv * _f, "flow": _fl * _f, "structure": _st, "rs": _rs, "book": 0.1 * _dir}
        _score, _direction, _agree = _scr.combine(_c)
        _side = "CE" if _score >= 0 else "PE"
        _spread = 3.4 if _sym == "SBIN" else 0.6
        _ask = 24.5 + _rank
        _gate = None if _pick and _k >= 4 and _direction else ("event: Financial Results" if _sym == "TCS" else
                ("spread 3.4% of premium" if _sym == "SBIN" and _direction else
                 (f"score {_score:+d}, needs ±60" if not _direction else ("agreement 3/6, needs 4" if not _pick else None))))
        _rows.append({"symbol": _sym, "rank": _rank, "score": _score, "direction": _direction, "lean": _side, "agree": _agree,
                      "components": _c, "notes": {"oi_label": "long build-up" if _oi > 0.3 else "short build-up" if _oi < -0.3 else "neutral",
                                                  "oi_chg_pct": round(_oi * 4, 2), "rvol": round(1 + abs(_rv) * 2, 2), "vwap_pct": round(_st * 0.6, 2),
                                                  "or_break": 1 if _st > 0.7 else -1 if _st < -0.5 else 0, "rs_pct": round(_rs, 2),
                                                  "ce_oi_added": 1200, "pe_oi_added": 3400, "call_volume_share": 0.62},
                      "price": 1000 + _rank * 10, "change_pct": round(_oi * 1.6, 2), "expiry": "2026-11-23", "lot": 500,
                      "contract": {"security_id": f"S{_rank}{_side}", "display": f"{_sym} 23 NOV {1000 + _rank * 10} {'CALL' if _side == 'CE' else 'PUT'}",
                                   "strike": 1000 + _rank * 10, "side": _side, "lot": 500, "bid": round(_ask * (1 - _spread / 200), 2),
                                   "ask": _ask, "spread_pct": _spread, "lots_traded": 4200, "lot_cost": round(_ask * 500),
                                   "charges_pts": 0.19},
                      "gate": _gate, "pick": _gate is None, "event": "Financial Results" if _sym == "TCS" else None})
    _ss.save_scan(NOW.date(), _ts, _rows)
# Screener Supertrend strategy mock: a state per mock scan minute, one closed and one open paper trade,
# and the previous day rebuilt from history (scores cannot be rebuilt).
_ss.set_status("st", {"ok": True, "at": NOW.isoformat(), "market": "open", "feed": {"connected": True},
                      "stocks_live": 8, "warm_left": 0, "open": 1, "signals": 0})
def _st_rows(_k, _when):
    out = []
    for _n, (_sym, _rank, *_rest) in enumerate(_names):
        _up = _n % 3 != 1
        _al = _n in (0, 4) or (_n == 1 and _k >= 2)
        _t = {"15": "UP" if _up else "DOWN", "5": ("UP" if _up else "DOWN") if _al else ("DOWN" if _up else "UP"),
              "3": "UP" if _up else "DOWN", "1": "UP"}
        _dir = (("CE" if _up else "PE") if _al else None)
        _pos = ({"side": "CE", "strike": 1050.0, "display": "SBIN 1050 CE", "entry": 22.4, "entry_at": "10:05",
                 "mark": round(22.4 + 0.6 * _k, 2), "lot": 750, "pts": round(0.6 * _k, 2)} if _sym == "SBIN" and _k >= 2 else None)
        out.append({"symbol": _sym, "at": _when.strftime("%H:%M"), "price": 1000 + _rank * 10 + _k, "t": _t,
                    "v": {"15": 990.0 + _rank, "5": 995.0 + _rank, "3": 998.0 + _rank, "1": 1001.0},
                    "stale": [], "dir": _dir, "atm": 1000 + _rank * 10,
                    "ce": {"security_id": f"C{_rank}", "display": f"{_sym} CE", "trend": "UP" if _up else "DOWN", "value": 20.1,
                           "close": 21.0, "bar": _when.strftime("%H:%M"), "fresh": _sym != "INFY", "ltp": 21.2},
                    "pe": {"security_id": f"P{_rank}", "display": f"{_sym} PE", "trend": "DOWN" if _up else "UP", "value": 18.4,
                           "close": 18.0, "bar": _when.strftime("%H:%M"), "fresh": True, "ltp": 17.9},
                    "signal": _sym == "SBIN" and _k == 2, "pos": _pos,
                    "gate": None if _pos or _dir else "not aligned: 15m green · 5m red · 3m green",
                    "event": "Financial Results" if _sym == "TCS" else None,
                    "picks": {"RELIANCE": {"CE": "10:00"}, "SBIN": {"CE": "10:02"}, "HDFCBANK": {"PE": "10:05"}}.get(_sym, {})})
    return out
for _k in range(6):
    _ts = NOW - timedelta(minutes=5 * (5 - _k))
    _ev = []
    if _k == 2:
        _ev.append({"type": "entry", "symbol": "SBIN", "side": "CE", "strike": 1050.0, "security_id": "C5", "display": "SBIN 1050 CE",
                    "lot": 750, "entry_at": _ts.replace(second=0, microsecond=0).isoformat(), "entry": 22.4,
                    "signal": "15m·5m·3m green, CE 1m green, PE 1m red"})
    if _k == 1:
        _e = {"symbol": "RELIANCE", "side": "CE", "strike": 1010.0, "security_id": "C1", "display": "RELIANCE 1010 CE", "lot": 500,
              "entry_at": (_ts - timedelta(minutes=20)).replace(second=0, microsecond=0).isoformat(), "entry": 18.0,
              "signal": "15m·5m·3m green, CE 1m green, PE 1m red"}
        _ev.append(dict(_e, type="exit", exit_at=_ts.replace(second=0, microsecond=0).isoformat(), exit=21.5,
                        reason="RELIANCE 3m close 1012.40 below Supertrend 1013.10 (21,1)", pts=3.5, charges=48.2, pnl=1701.8,
                        high=24.6, high_at=(_ts - timedelta(minutes=8)).replace(second=0, microsecond=0).isoformat(), lots=1))
    _ss.save_st(NOW.date(), _ts.replace(second=3, microsecond=0).isoformat(), _st_rows(_k, _ts), _ev)
_prev = NOW - timedelta(days=1 if NOW.weekday() else 3)
_ss.replace_st_day(_prev.date(), [((_prev.replace(hour=9, minute=16 + _i, second=3, microsecond=0)).isoformat(),
                                    _st_rows(_i % 6, _prev.replace(hour=9, minute=16 + _i))) for _i in range(30)],
                   [{"symbol": "HDFCBANK", "side": "PE", "strike": 1020.0, "security_id": "P2", "display": "HDFCBANK 1020 PE",
                     "lot": 550, "entry_at": _prev.replace(hour=9, minute=31, second=0, microsecond=0).isoformat(), "entry": 15.0,
                     "exit_at": _prev.replace(hour=9, minute=40, second=0, microsecond=0).isoformat(), "exit": 13.2,
                     "reason": "HDFCBANK 3m close 1021.00 above Supertrend 1019.80 (21,1)", "pts": -1.8, "charges": 44.0,
                     "pnl": -1034.0, "signal": "15m·5m·3m red, PE 1m green, CE 1m red"}], "history")
STORE.event("INFO", "POSITION_EXIT_EDITED", strategy_id="NIFTY_INDEX_CONSENSUS", trade_id="LOG0",
            action="index_consensus_control:modify-position", changes={"target_price": [140.0, 150.0]})
def autopsy(trade_id):
    """Trade details for the preview: the mock trade over its mock candles."""
    from quick_scalp_live.trade_autopsy import compute
    row = next((t for t in TRADES if t["trade_id"] == trade_id), None)
    if row is None:
        return {"ok": False, "status_code": 404, "error": "Trade not found"}
    strike = next((int(part) for part in row["symbol"].split("-") if part.isdigit()), None)
    trade = dict(row, strike=strike)
    index = SERIES["51" if row["strategy_id"].startswith("SENSEX_") else "13"]
    return compute(trade, SERIES.get(row["security_id"], []), index, now=NOW)


server = DashboardServer("127.0.0.1", PORT, "op", "pw", status, control, candles_provider=candles, store=STORE,
                         autopsy_provider=autopsy)
server.start()
print("READY", PORT, flush=True)
while True:
    time.sleep(1)
