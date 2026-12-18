"""QMT native order execution. Compatible with embedded Python 3.6."""
import math
import time


def execute_trade(request, runtime, *, protocol, query, trading_allowed, check_limits,
                  submit, can_cancel, cancel):
    order = request.get('order')
    action = request.get('target')
    expires = request.get('expires')
    if (not protocol.valid_order(order) or action not in ('inspect', 'submit', 'cancel')
            or type(expires) not in (int, float) or not math.isfinite(expires)):
        return {'error': 'invalid_request'}
    account = order['account_id']
    state = runtime.state
    context = runtime.context_ref
    if (account != state.get('account_id') or account != state.get('configured_account_id')
            or state.get('account_type') != 'STOCK' or context is None or not query):
        return {'error': 'account_unavailable'}
    if action == 'inspect':
        return protocol.evidence(query, order)
    denied = 'state' if action == 'submit' else 'cancel_state'

    def reject(reason):
        return {denied: 'rejected', 'error': reason}

    if not trading_allowed(account):
        return reject('trading_disabled')
    if order['trade_date'] != protocol.today() or not 0 < expires - time.time() <= 5:
        return reject('expired')
    facts = protocol.evidence(query, order)
    if 'error' in facts:
        if action == 'submit' and facts['error'] != 'query_unavailable':
            return {'state': 'unknown', 'error': facts['error']}
        return reject(facts['error'])
    if action == 'cancel':
        sysid = request.get('system_id')
        if (not sysid or sysid != facts.get('system_id') or facts.get('deals_only')
                or facts['state'] not in ('open', 'partial')):
            return reject('not_cancellable')
        if (not callable(cancel) or not callable(can_cancel)
                or not can_cancel(sysid, account, 'STOCK')):
            return reject('not_cancellable')
        if time.time() >= expires or order['trade_date'] != protocol.today():
            return reject('expired')
        sent = cancel(sysid, account, 'STOCK', context)
        if sent is False:
            return reject('cancel_not_sent')
        return {'cancel_state': 'requested' if sent is True else 'unknown'}

    if facts['state'] != 'unconfirmed':
        return {'state': 'unknown', 'error': 'existing_remark'}
    if not callable(submit):
        return reject('passorder_unavailable')
    guard = check_limits(order['price'], order['volume'])
    if guard:
        return reject(guard['error'])
    if time.time() >= expires or order['trade_date'] != protocol.today():
        return reject('expired')
    state['recent_order_times'].append(time.time())
    submit(23 if order['side'] == 'BUY' else 24, 1101, account, order['symbol'], 11,
           order['price'], order['volume'], 'algo-monitor', 1, protocol.remark(order), context)
    return {'state': 'submitted'}
