"""Narrow, broker-verified repair authorized for the 2026-10-01 manual MA exit.

Default is read-only. --apply requires the service stopped and backs up SQLite.
Never submits, modifies or cancels a broker order.
"""
import argparse
from datetime import datetime
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
import subprocess
from zoneinfo import ZoneInfo

from quick_scalp_live.config import load_settings
from quick_scalp_live.marketdata import DhanRestClient

TRADE = 'MAC-20261001-bd591d1f-E'
STRATEGY = 'NIFTY_MA_CROSSOVER'
SELL = '222261001148406'
BUY = '32226100199606'
DAY = '2026-10-01'
TERMINAL = {'TRADED', 'CANCELLED', 'REJECTED', 'EXPIRED'}


def require(condition, message):
    if not condition:
        raise SystemExit('Repair aborted: ' + message)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    s = load_settings(Path('/opt/nifty-quick-scalp/config.yaml'), mode='paper')
    rest = DhanRestClient(s.client_id, s.access_token, s.api_base_url, s.request_timeout)
    require(all(float(r.get('netQty') or 0) == 0 for r in rest.positions()), 'broker account is not flat')
    orders = rest.orders()
    require(all(str(r.get('orderStatus', '')).upper() in TERMINAL for r in orders),
            'nonterminal broker orders remain')
    sell = next((r for r in orders if str(r.get('orderId')) == SELL), None)
    buy = next((r for r in orders if str(r.get('orderId')) == BUY), None)
    for order, side, price in ((sell, 'SELL', '113.45'), (buy, 'BUY', '120.35')):
        require(order is not None, side + ' order missing')
        require(order.get('orderStatus') == 'TRADED' and order.get('transactionType') == side,
                side + ' order is not a confirmed fill')
        require(str(order.get('securityId')) == '40700' and order.get('productType') == 'MARGIN'
                and order.get('exchangeSegment') == 'NSE_FNO', 'contract mismatch')
        require(int(order.get('filledQty') or 0) == 65, 'fill quantity mismatch')
        require(Decimal(str(order.get('averageTradedPrice'))) == Decimal(price), 'fill price changed')
    exit_time = datetime.fromisoformat(sell['updateTime']).replace(tzinfo=ZoneInfo('Asia/Kolkata'))
    require(exit_time.date().isoformat() == DAY, 'exit date mismatch')
    pnl = float((Decimal('113.45') - Decimal('120.35')) * 65)
    db = sqlite3.connect('file:' + str(s.state_database) + '?mode=' + ('rw' if args.apply else 'ro'), uri=True)
    db.row_factory = sqlite3.Row
    trade = db.execute('SELECT * FROM trades WHERE trade_id=?', (TRADE,)).fetchone()
    require(trade is not None, 'saved trade missing')
    require(trade['strategy_id'] == STRATEGY and trade['execution_mode'] == 'live'
            and trade['security_id'] == '40700' and trade['broker_order_id'] == BUY
            and trade['quantity'] == 65 and trade['entry_price'] == 120.35, 'saved entry mismatch')
    require(datetime.fromisoformat(trade['entry_time']) < exit_time, 'exit is before entry')
    row = db.execute('SELECT * FROM strategy_daily_state WHERE strategy_id=? AND execution_mode=? AND trading_date=?',
                     (STRATEGY, 'live', DAY)).fetchone()
    require(row is not None, 'daily snapshot missing')
    if trade['status'] == 'CLOSED':
        require(trade['exit_price'] == 113.45 and trade['profit_loss'] == pnl and not row['position_json'],
                'trade was closed differently; inspect before retry')
        print(json.dumps({'already_reconciled': True, 'trade_id': TRADE, 'pnl': pnl}))
        return
    pos = json.loads(row['position_json'] or '{}')
    require(trade['status'] == 'OPEN' and pos.get('trade_id') == TRADE
            and pos.get('remaining_quantity') == 65 and trade['remaining_quantity'] == 65,
            'snapshot or remaining quantity changed')
    require(not float(trade['profit_loss'] or 0), 'unexpected previously booked P/L')
    result = {'trade_id': TRADE, 'manual_sell_order': SELL, 'quantity': 65,
              'exit_price': 113.45, 'exit_time': exit_time.isoformat(), 'pnl': pnl,
              'broker_flat': True, 'apply': args.apply}
    if not args.apply:
        print(json.dumps(result))
        return
    state = subprocess.run(['systemctl', 'is-active', 'nifty-quick-scalp'], capture_output=True, text=True).stdout.strip()
    require(state == 'inactive', 'service must be fully stopped')
    stamp = datetime.now(ZoneInfo('Asia/Kolkata')).isoformat()
    backup = str(s.state_database) + '.before-manual-ma-exit-' + datetime.now().strftime('%Y%m%d-%H%M%S')
    with sqlite3.connect(backup) as copy:
        db.backup(copy)
    extra = json.loads(row['extra_json'] or '{}')
    extra.update(manual_paused=True, consumed_side=None, last_exit_at=exit_time.isoformat(),
                 trailing_ma_mode=None, supertrend_trail={'lots': 0, 'target_exited': False, 'seen_green': False})
    reason = 'Manual broker exit reconciled (confirmed Dhan fill)'
    with db:
        db.execute('UPDATE trades SET status=?, remaining_quantity=0, exit_time=?, exit_price=?, exit_reason=?, profit_loss=? WHERE trade_id=?',
                   ('CLOSED', exit_time.isoformat(), 113.45, reason, pnl, TRADE))
        db.execute('UPDATE strategy_daily_state SET position_json=NULL, realized_pnl=realized_pnl+?, extra_json=?, updated_at=? WHERE strategy_id=? AND execution_mode=? AND trading_date=?',
                   (pnl, json.dumps(extra), stamp, STRATEGY, 'live', DAY))
        db.execute('INSERT INTO order_intents(correlation_id,created_at,role,payload_json,strategy_id,product_type,execution_mode,status,broker_order_id,outcome_reason,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                   ('MANUAL-RECON-' + SELL, stamp, 'EXIT', json.dumps({'trade_id': TRADE, 'quantity': 65, 'reason': reason}),
                    STRATEGY, 'MARGIN', 'live', 'FILLED', SELL, reason, stamp))
        db.execute('INSERT INTO events(timestamp,level,event,payload_json,strategy_id) VALUES (?,?,?,?,?)',
                   (stamp, 'WARNING', 'MANUAL_BROKER_EXIT_RECONCILED', json.dumps({**result, 'backup': backup}), STRATEGY))
    print(json.dumps({**result, 'backup': backup, 'daily_realized_pnl': row['realized_pnl'] + pnl}))
    db.close()


if __name__ == '__main__':
    main()
