"""Stock order identity and broker evidence. Compatible with embedded Python 3.6."""
from datetime import datetime, timedelta, timezone
import hashlib
import math
import re

STATES = {48: 'pending', 49: 'pending', 50: 'open', 51: 'cancelling',
          52: 'cancelling', 53: 'partial_cancelled', 54: 'cancelled',
          55: 'partial', 56: 'filled', 57: 'rejected'}
FINAL = {'partial_cancelled', 'cancelled', 'filled', 'rejected'}


def today():
    return datetime.now(timezone(timedelta(hours=8))).strftime('%Y%m%d')


def valid_id(value):
    return isinstance(value, str) and re.fullmatch(r'[a-zA-Z0-9_.-]{1,64}', value)


def valid_order(order):
    if not isinstance(order, dict):
        return False
    if 'reference' in order and not valid_id(order['reference']):
        return False
    if set(order) - {'reference'} != {
            'account_id', 'trade_date', 'client_order_id', 'symbol', 'side', 'price', 'volume'}:
        return False
    price, volume = order['price'], order['volume']
    return (valid_id(order['client_order_id'])
            and isinstance(order['account_id'], str) and bool(order['account_id'])
            and isinstance(order['trade_date'], str) and re.fullmatch('[0-9]{8}', order['trade_date'])
            and isinstance(order['symbol'], str)
            and re.fullmatch(r'[0-9]{6}\.(SH|SZ|BJ)', order['symbol'])
            and order['side'] in ('BUY', 'SELL')
            and type(volume) is int and 0 < volume <= 100000
            and type(price) in (float, int) and 0 < price <= 200000
            and math.isfinite(price) and round(price, 3) == price)


def remark(order):
    identity = order['account_id'] + '/' + order['client_order_id']
    return 'qm' + hashlib.sha256(identity.encode('utf-8')).hexdigest()[:20]


def matches(row, order):
    return (getattr(row, 'm_strAccountID', None) == order['account_id']
            and getattr(row, 'm_strRemark', None) == remark(order)
            and getattr(row, 'm_strInstrumentID', '') + '.' + getattr(row, 'm_strExchangeID', '') == order['symbol']
            and getattr(row, 'm_nOffsetFlag', None) == (48 if order['side'] == 'BUY' else 49))


def evidence(query, order):
    """Only a fresh, unique order can authorize cancellation. Empty queries prove nothing."""
    account = order['account_id']
    tag = remark(order)
    rows = query(account, 'STOCK', 'ORDER')
    if rows is None:
        return {'error': 'query_unavailable'}
    found = [r for r in rows if getattr(r, 'm_strRemark', '') == tag]
    if len(found) > 1:
        return {'error': 'ambiguous_order'}
    if found:
        row = found[0]
        if (not matches(row, order) or row.m_strInsertDate != order['trade_date']
                or row.m_nVolumeTotalOriginal != order['volume']
                or round(row.m_dLimitPrice, 3) != order['price']):
            return {'error': 'order_mismatch'}
        return dict(state=STATES.get(row.m_nOrderStatus, 'unknown'),
                    system_id=str(row.m_strOrderSysID or '').strip(), filled=row.m_nVolumeTraded)
    deals = query(account, 'STOCK', 'DEAL')
    if deals is None:
        return {'error': 'query_unavailable'}
    fills = {}
    for row in deals:
        if getattr(row, 'm_strRemark', '') != tag:
            continue
        if (not matches(row, order) or row.m_strTradeDate != order['trade_date']
                or not row.m_strTradeID or not row.m_strOrderSysID):
            return {'error': 'deal_mismatch'}
        fill = (str(row.m_strOrderSysID), row.m_nVolume)
        if fills.setdefault(row.m_strTradeID, fill) != fill:
            return {'error': 'deal_conflict'}
    if not fills:
        return {'state': 'unconfirmed'}
    ids = {v[0] for v in fills.values()}
    if len(ids) != 1:
        return {'error': 'ambiguous_order'}
    filled = sum(v[1] for v in fills.values())
    return dict(state='filled' if filled == order['volume'] else 'partial',
                system_id=ids.pop(), filled=filled, deals_only=True)
