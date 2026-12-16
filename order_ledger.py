"""Durable gateway-side claims. A crash after commit must never trigger another send."""
from contextlib import contextmanager
import json
import sqlite3
import threading
import time

from order_protocol import FINAL, remark, today, valid_id, valid_order
from shared_memory_protocol import BridgeError


def enabled(config, account):
    return (config.get('trading_enabled') is True and config.get('account_id') == account
            and config.get('account_type') == 'STOCK')


class OrderLedger:
    def __init__(self, path, channel):
        self.path = path
        self.channel = channel
        self.lock = threading.RLock()
        with self._db() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS orders(
                account TEXT, cid TEXT, intent TEXT NOT NULL, report TEXT NOT NULL,
                PRIMARY KEY(account, cid))''')

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.path)
        try:
            with db:
                db.execute('BEGIN IMMEDIATE')
                yield db
        finally:
            db.close()

    def _read(self, db, account, cid):
        row = db.execute('SELECT intent, report FROM orders WHERE account=? AND cid=?',
                         (account, cid)).fetchone()
        return (json.loads(row[0]), json.loads(row[1])) if row else (None, None)

    def _save(self, db, order, report):
        db.execute('UPDATE orders SET report=? WHERE account=? AND cid=?',
                   (json.dumps(report), order['account_id'], order['client_order_id']))

    def _request(self, action, order, system_id=''):
        try:
            code, reply = self.channel.request(dict(method='TRADE', target=action,
                order=order, system_id=system_id, expires=time.time() + 5), timeout=6)
        except (BridgeError, OSError):
            return {'error': 'transport_unknown'}
        if code != 200 or not isinstance(reply, dict):
            return {'error': 'transport_unknown'}
        if action == 'inspect' and 'error' not in reply and reply.get('state') != 'unconfirmed':
            if not {'state', 'system_id', 'filled'} <= reply.keys():
                return {'error': 'invalid_evidence'}
        return reply

    def submit(self, config, order):
        if not valid_order(order):
            return 400, {'error': 'invalid_order'}
        account, cid = order['account_id'], order['client_order_id']
        if not enabled(config, account):
            return 403, {'error': 'trading_disabled_or_account_mismatch'}
        with self.lock:
            with self._db() as db:
                previous, report = self._read(db, account, cid)
                if previous:
                    if previous != order:
                        return 409, {'error': 'order_id_conflict'}
                    return 200, report
                if order['trade_date'] != today():
                    return 400, {'error': 'invalid_trade_date'}
                if db.execute("""SELECT 1 FROM orders WHERE account=?
                        AND json_extract(report, '$.state')='unknown' LIMIT 1""", (account,)).fetchone():
                    return 409, {'error': 'unresolved_order'}
                report = dict(client_order_id=cid, remark=remark(order), state='unknown',
                              cancel_state=None, system_id='', filled=0)
                db.execute('INSERT INTO orders VALUES (?,?,?,?)',
                           (account, cid, json.dumps(order), json.dumps(report)))
            reply = self._request('submit', order)
            with self._db() as db:
                _, report = self._read(db, account, cid)
                if report['state'] == 'unknown':
                    report['state'] = reply.get('state', 'unknown')
                    if 'error' in reply:
                        report['reason'] = reply['error']
                    self._save(db, order, report)
            return (422 if report['state'] == 'rejected' else 202), report

    def status(self, config, cid):
        if not valid_id(cid):
            return 400, {'error': 'invalid_client_order_id'}
        with self.lock:
            with self._db() as db:
                order, report = self._read(db, config.get('account_id'), cid)
            if not order:
                return 404, {'error': 'order_not_found'}
            if report['state'] in FINAL:
                return 200, report
            facts = self._request('inspect', order)
            with self._db() as db:
                _, latest = self._read(db, order['account_id'], cid)
                if latest != report:
                    return 409, dict(latest, observation='concurrent_change')
                if 'error' in facts or facts.get('state') == 'unconfirmed':
                    if report['state'] == 'submitted':
                        report['state'] = 'unknown'
                        self._save(db, order, report)
                    return 200, dict(report, observation=facts.get('error', 'unconfirmed'))
                filled = facts['filled']
                if (report['system_id'] and report['system_id'] != facts['system_id']
                        or facts['state'] == 'filled' and filled != order['volume']
                        or type(filled) is not int or not report['filled'] <= filled <= order['volume']):
                    return 409, dict(report, observation='conflicting_evidence')
                report.pop('deals_only', None)
                report.update(facts)
                report.pop('reason', None)
                if report['state'] in ('cancelled', 'partial_cancelled'):
                    report['cancel_state'] = 'confirmed'
                self._save(db, order, report)
            return 200, report

    def cancel(self, config, account, cid):
        if not enabled(config, account):
            return 403, {'error': 'trading_disabled_or_account_mismatch'}
        with self.lock:
            code, report = self.status(config, cid)
            if code != 200 or report['cancel_state']:
                return code, report
            if (report['state'] not in ('open', 'partial') or report.get('observation')
                    or report.get('deals_only') or not report['system_id']):
                return 409, dict(report, error='not_cancellable')
            with self._db() as db:
                order, stored = self._read(db, account, cid)
                if stored != report or order['trade_date'] != today():
                    return 409, {'error': 'order_changed_or_expired'}
                report['cancel_state'] = 'unknown'
                self._save(db, order, report)
            reply = self._request('cancel', order, report['system_id'])
            with self._db() as db:
                _, report = self._read(db, account, cid)
                if report['cancel_state'] == 'unknown':
                    report['cancel_state'] = reply.get('cancel_state', 'unknown')
                    if 'error' in reply:
                        report['cancel_reason'] = reply['error']
                    self._save(db, order, report)
            return (409 if report['cancel_state'] == 'rejected' else 202), report

    def book(self, config):
        """Account-scoped durable intent and last observation, no broker calls."""
        account = config.get('account_id')
        if not account:
            return 403, {'error': 'missing_account'}
        with self._db() as db:
            rows = db.execute("SELECT intent, report FROM orders WHERE account=?", (account,))
            orders = [dict(intent=json.loads(intent), report=json.loads(report))
                      for intent, report in rows]
        return 200, dict(account_id=account, orders=orders)

    def recover(self, config):
        with self._db() as db:
            ids = [cid for cid, raw in db.execute('SELECT cid, report FROM orders WHERE account=?',
                   (config.get('account_id'),)) if json.loads(raw)['state'] not in FINAL]
        for cid in ids:
            self.status(config, cid)
