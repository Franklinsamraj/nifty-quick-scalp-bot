"""Broker-verified one-off repair for the 2026-10-01 Nifty S4 manual exit."""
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

TRADE = 'MAC-20261001-307fc8d9-E'
STRATEGY = 'NIFTY_SUPERTREND'
SECURITY = '40682'
BUY = '34226100165206'
SELL = '242261001298106'
DAY = '2026-10-01'
STALE_REQUESTS = {
    'API-dda873e9f93044499380b85a51e211c7',
    'API-736d0804696d4794ab203b9d3af7eb55',
}


def require(value, message):
    if not value:
        raise SystemExit('Repair aborted: ' + message)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    settings = load_settings(Path('/opt/nifty-quick-scalp/config.yaml'), mode='paper')
    rest = DhanRestClient(settings.client_id, settings.access_token,
                          settings.api_base_url, settings.request_timeout)
    positions = [row for row in rest.positions()
                 if str(row.get('securityId')) == SECURITY
                 and row.get('productType') == 'MARGIN']
    require(not positions or all(int(row.get('netQty') or 0) == 0 for row in positions),
            'the stale CALL is not flat at Dhan')
    orders = rest.orders()
    sell = next((row for row in orders if str(row.get('orderId')) == SELL), None)
    buy = next((row for row in orders if str(row.get('orderId')) == BUY), None)
    for order, side, price in ((buy, 'BUY', '170.45'), (sell, 'SELL', '166.55')):
        require(order and order.get('orderStatus') == 'TRADED', side + ' fill missing')
        require(order.get('transactionType') == side and str(order.get('securityId')) == SECURITY,
                side + ' contract mismatch')
        require(order.get('productType') == 'MARGIN' and int(order.get('filledQty') or 0) == 130,
                side + ' product or quantity mismatch')
        require(Decimal(str(order.get('averageTradedPrice'))) == Decimal(price),
                side + ' price changed')
    nonterminal = [row for row in orders if str(row.get('securityId')) == SECURITY
                   and str(row.get('orderStatus', '')).upper()
                   not in {'TRADED', 'CANCELLED', 'REJECTED', 'EXPIRED'}]
    require(not nonterminal, 'the stale contract has a nonterminal order')
    exit_time = datetime.fromisoformat(sell['updateTime']).replace(
        tzinfo=ZoneInfo('Asia/Kolkata'))
    pnl = float((Decimal('166.55') - Decimal('170.45')) * 130)
    db = sqlite3.connect('file:' + str(settings.state_database)
                         + '?mode=' + ('rw' if args.apply else 'ro'), uri=True)
    db.row_factory = sqlite3.Row
    trade = db.execute('SELECT * FROM trades WHERE trade_id=?', (TRADE,)).fetchone()
    require(trade and trade['strategy_id'] == STRATEGY and trade['status'] in {'OPEN', 'CLOSED'},
            'saved trade mismatch')
    state = db.execute(
        'SELECT * FROM strategy_daily_state WHERE trading_date=? AND execution_mode=? AND strategy_id=?',
        (DAY, 'live', STRATEGY)).fetchone()
    require(state, 'saved daily state missing')
    if trade['status'] == 'CLOSED':
        require(trade['exit_price'] == 166.55 and trade['profit_loss'] == pnl
                and not state['position_json'], 'trade was closed differently')
        print(json.dumps({'already_reconciled': True, 'trade_id': TRADE, 'pnl': pnl}))
        return
    position = json.loads(state['position_json'] or '{}')
    require(position.get('trade_id') == TRADE and position.get('remaining_quantity') == 130
            and trade['remaining_quantity'] == 130 and trade['broker_order_id'] == BUY,
            'saved position changed')
    stale = [dict(row) for row in db.execute(
        "SELECT correlation_id,status,broker_order_id,outcome_reason FROM order_intents "
        "WHERE correlation_id IN (?,?)", tuple(STALE_REQUESTS))]
    require(len(stale) == 2 and all(row['status'] == 'UNKNOWN'
            and not row['broker_order_id'] and 'returned 400' in (row['outcome_reason'] or '')
            for row in stale), 'old rejected API request records changed')
    result = {'trade_id': TRADE, 'manual_sell_order': SELL, 'quantity': 130,
              'exit_price': 166.55, 'exit_time': exit_time.isoformat(),
              'pnl': pnl, 'stale_api_records': len(stale), 'apply': args.apply}
    if not args.apply:
        print(json.dumps(result))
        return
    service = subprocess.run(['systemctl', 'is-active', 'nifty-quick-scalp'],
                             capture_output=True, text=True).stdout.strip()
    require(service == 'inactive', 'service must be stopped')
    stamp = datetime.now(ZoneInfo('Asia/Kolkata')).isoformat()
    backup = str(settings.state_database) + '.before-nifty-s4-repair-' + datetime.now().strftime('%Y%m%d-%H%M%S')
    with sqlite3.connect(backup) as copy:
        db.backup(copy)
    extra = json.loads(state['extra_json'] or '{}')
    extra.update(manual_paused=True, consumed_side=None, last_exit_at=exit_time.isoformat(),
                 trailing_ma_mode=None,
                 supertrend_trail={'lots': 0, 'target_exited': False, 'seen_green': False})
    reason = 'Manual broker exit reconciled (confirmed Dhan fill)'
    with db:
        db.execute('UPDATE trades SET status=?,remaining_quantity=0,exit_time=?,exit_price=?,exit_reason=?,profit_loss=? WHERE trade_id=?',
                   ('CLOSED', exit_time.isoformat(), 166.55, reason, pnl, TRADE))
        db.execute('UPDATE strategy_daily_state SET position_json=NULL,realized_pnl=realized_pnl+?,extra_json=?,updated_at=? WHERE trading_date=? AND execution_mode=? AND strategy_id=?',
                   (pnl, json.dumps(extra), stamp, DAY, 'live', STRATEGY))
        db.execute('INSERT INTO order_intents(correlation_id,created_at,role,payload_json,strategy_id,product_type,execution_mode,status,broker_order_id,outcome_reason,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                   ('MANUAL-RECON-' + SELL, stamp, 'EXIT',
                    json.dumps({'trade_id': TRADE, 'quantity': 130, 'reason': reason}),
                    STRATEGY, 'MARGIN', 'live', 'FILLED', SELL, reason, stamp))
        db.executemany("UPDATE order_intents SET status='FAILED',updated_at=? WHERE correlation_id=? AND status='UNKNOWN'",
                       [(stamp, correlation) for correlation in STALE_REQUESTS])
        db.execute('INSERT INTO events(timestamp,level,event,payload_json,strategy_id) VALUES (?,?,?,?,?)',
                   (stamp, 'WARNING', 'MANUAL_BROKER_EXIT_RECONCILED',
                    json.dumps({**result, 'backup': backup}), STRATEGY))
    print(json.dumps({**result, 'backup': backup,
                      'daily_realized_pnl': state['realized_pnl'] + pnl}))


if __name__ == '__main__':
    main()
