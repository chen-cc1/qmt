import runpy
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock, patch

import server
from order_ledger import OrderLedger
from order_protocol import today
from shared_memory_protocol import BridgeTimeout


class Orders(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = folder.name + '/orders.sqlite3'
        self.account = '900000001'
        self.order = dict(account_id=self.account, client_order_id='test01', trade_date=today(),
                          symbol='600000.SH', side='BUY', price=10, volume=100)
        self.orders, self.deals = [], []
        self.calls = Mock()
        self.calls.cancel.return_value = True
        self.calls.can_cancel_order.return_value = True
        config = dict(account_id=self.account, account_type='STOCK', trading_enabled=True)
        self.config = config
        for p in (patch.dict(server.RUNTIME.state, dict(config, configured_account_id=self.account)),
                  patch.object(server.RUNTIME, 'context_ref', object(), create=True),
                  patch.multiple(server, create=True, TRADING_ACCOUNT=self.account,
                                 get_trade_detail_data=self.query, passorder=self.calls.passorder,
                                 can_cancel_order=self.calls.can_cancel_order, cancel=self.calls.cancel)):
            p.start()
            self.addCleanup(p.stop)
        self.ledger = OrderLedger(self.path, self)

    def query(self, account, kind, table):
        self.assertEqual((account, kind), (self.account, 'STOCK'))
        return {'ORDER': self.orders, 'DEAL': self.deals}[table]

    def request(self, payload, timeout):
        return server._build_http_response(payload)

    def place(self, **changes):
        return self.ledger.submit(self.config, dict(self.order, **changes))

    def cancel(self):
        return self.ledger.cancel(self.config, self.account, 'test01')

    def status(self):
        return self.ledger.status(self.config, 'test01')

    def report(self, state=50, **changes):
        tag = self.calls.passorder.call_args[0][-2]
        row = dict(m_strRemark=tag, m_strAccountID=self.account, m_strOrderSysID='S1',
                   m_nOrderStatus=state, m_strInsertDate=today(), m_nVolumeTotalOriginal=100,
                   m_nVolumeTraded=0, m_strInstrumentID='600000', m_strExchangeID='SH',
                   m_nOffsetFlag=48, m_dLimitPrice=10)
        self.orders.append(SimpleNamespace(**dict(row, **changes)))
        return self.orders[-1]

    def test_idempotent_and_conflict(self):
        with ThreadPoolExecutor(6) as pool:
            results = list(pool.map(lambda _: self.place(), range(12)))
        self.assertEqual(len({r['remark'] for _, r in results}), 1)
        self.assertEqual(self.place(volume=200)[0], 409)
        self.calls.passorder.assert_called_once()

    def test_effect_then_timeout_and_recovery(self):
        def late(*args):
            raise TypeError('unknown after dispatch')
        self.calls.passorder.side_effect = late
        self.assertEqual(self.place()[1]['state'], 'unknown')
        self.ledger = OrderLedger(self.path, self)
        self.assertEqual(self.status()[1]['state'], 'unknown')
        self.assertEqual(self.place(client_order_id='other')[0], 409)
        self.report(56, m_nVolumeTraded=100)
        self.ledger.recover(self.config)
        self.assertEqual(self.place()[1]['state'], 'filled')
        self.calls.passorder.assert_called_once()

    def test_cancel_is_not_completion(self):
        self.place()
        row = self.report()
        self.assertEqual(self.cancel()[1]['cancel_state'], 'requested')
        self.cancel()
        self.calls.cancel.assert_called_once_with('S1', self.account, 'STOCK', server.RUNTIME.context_ref)
        row.m_nOrderStatus = 53
        row.m_nVolumeTraded = 20
        result = self.status()[1]
        self.assertEqual((result['state'], result['filled']), ('partial_cancelled', 20))

    def test_unbound_and_ambiguous_never_cancel(self):
        self.assertEqual(self.cancel()[0], 404)
        self.place()
        self.assertEqual(self.cancel()[0], 409)
        self.report(m_strAccountID='other')
        self.assertEqual(self.cancel()[0], 409)
        self.report()
        self.report(m_strOrderSysID='S2')
        self.assertEqual(self.cancel()[0], 409)
        self.calls.cancel.assert_not_called()

    def test_bad_inputs(self):
        for change in [dict(side='B'), dict(price=float('nan')), dict(price=-1),
                       dict(symbol='invalid'), dict(volume=0), dict(volume=True),
                       dict(account_id='other'), dict(trade_date='20000101'), dict(client_order_id='')]:
            self.assertGreaterEqual(self.place(**change)[0], 400)
        self.calls.passorder.assert_not_called()

    def test_transport_timeout_and_duplicate(self):
        with patch.object(self, 'request', side_effect=BridgeTimeout()) as req:
            self.assertEqual(self.place()[1]['state'], 'unknown')
            self.assertEqual(self.place()[1]['state'], 'unknown')
            req.assert_called_once()

    def test_closed_by_default(self):
        self.config.pop('trading_enabled')
        self.assertEqual(self.place()[0], 403)
        self.assertEqual(server._build_http_response(dict(method='GET', target='/order'))[0], 405)
        self.calls.passorder.assert_not_called()

    def test_cannot_cancel_completed_wrong_symbol_or_foreign_order(self):
        self.place()
        row = self.report(m_strInstrumentID='600001')
        self.assertEqual(self.cancel()[0], 409)
        row.m_strInstrumentID = '600000'
        row.m_strRemark = 'manual'
        self.assertEqual(self.cancel()[0], 409)
        row.m_strRemark = self.place()[1]['remark']
        row.m_nOrderStatus, row.m_nVolumeTraded = 56, 100
        self.assertEqual(self.cancel()[0], 409)
        self.calls.cancel.assert_not_called()

    def test_late_cancel_exception_not_replayed_after_restart(self):
        self.place()
        row = self.report()
        self.calls.cancel.side_effect = RuntimeError()
        self.assertEqual(self.cancel()[1]['cancel_state'], 'unknown')
        self.ledger = OrderLedger(self.path, self)
        self.cancel()
        self.calls.cancel.assert_called_once()
        row.m_nOrderStatus = 54
        self.assertEqual(self.cancel()[1]['cancel_state'], 'confirmed')

    def test_deal_only_deduplicated_then_order_appears(self):
        tag = self.place()[1]['remark']
        fill = SimpleNamespace(m_strRemark=tag, m_strAccountID=self.account,
            m_strInstrumentID='600000', m_strExchangeID='SH', m_nOffsetFlag=48,
            m_strTradeDate=today(), m_strOrderSysID='S1', m_nVolume=40, m_strTradeID='D1')
        self.deals = [fill, fill]
        self.assertEqual(self.status()[1]['filled'], 40)
        self.assertEqual(self.cancel()[0], 409)
        self.report(55, m_nVolumeTraded=40)
        self.assertEqual(self.cancel()[1]['cancel_state'], 'requested')

    def test_restart_cannot_infer_rejection_from_empty_order_book(self):
        self.place()
        self.ledger = OrderLedger(self.path, self)
        self.ledger.recover(self.config)
        self.assertEqual(self.status()[1]['state'], 'unknown')
        self.assertEqual(self.place(client_order_id='different')[0], 409)

    def test_broker_refuses_cancel(self):
        self.place()
        self.report()
        self.calls.can_cancel_order.return_value = False
        self.assertEqual(self.cancel()[0], 409)
        self.calls.cancel.assert_not_called()

    def test_expired_request_and_readonly_model(self):
        request = dict(method='TRADE', target='submit', order=self.order, expires=time.time()-1)
        self.assertEqual(self.request(request, 1)[1]['error'], 'expired')
        request['expires'] = time.time() + 3
        with patch.object(server, 'TRADING_ACCOUNT', ''):
            self.assertEqual(self.request(request, 1)[1]['error'], 'trading_disabled')
        self.calls.passorder.assert_not_called()

    def test_missing_native_functions_never_send(self):
        with patch.object(server, 'passorder', None):
            self.assertEqual(self.place()[1]['reason'], 'passorder_unavailable')
        self.calls.passorder.assert_not_called()
        self.place(client_order_id='other')
        self.report()
        request = dict(method='TRADE', target='cancel', order=dict(self.order, client_order_id='other'),
                       expires=time.time() + 3, system_id='S1')
        with patch.object(server, 'can_cancel_order', None):
            self.assertEqual(self.request(request, 1), (200, {'cancel_state': 'rejected', 'error': 'not_cancellable'}))
        self.calls.cancel.assert_not_called()

    def test_native_request_rejects_invalid_expiry(self):
        for expires in (None, float('nan'), float('inf'), '10', True):
            with self.subTest(expires=expires):
                request = dict(method='TRADE', target='submit', order=self.order, expires=expires)
                self.assertEqual(self.request(request, 1), (200, {'error': 'invalid_request'}))
        self.calls.passorder.assert_not_called()

    def test_embedded_server_ignores_cached_order_modules(self):
        import order_protocol
        legacy = SimpleNamespace(**vars(order_protocol))
        legacy.valid_order = lambda order: 'reference' not in order and order_protocol.valid_order(order)
        for cached_executor in (False, True):
            with self.subTest(cached_executor=cached_executor), patch.dict(sys.modules, order_protocol=legacy):
                sys.modules.pop('order_execution', None)
                if cached_executor:
                    sys.modules['order_execution'] = SimpleNamespace(
                        execute_trade=lambda *a, **kw: {'error': 'invalid_request'})
                model = runpy.run_path(server.__file__, run_name='embedded_test',
                                       init_globals=dict(TRADING_ACCOUNT=self.account,
                                                         get_trade_detail_data=self.query,
                                                         passorder=self.calls.passorder))
                model['RUNTIME'].state.update(self.config, configured_account_id=self.account)
                model['RUNTIME'].context_ref = object()
                self.calls.passorder.reset_mock()
                for ref, expected in [('bad/ref', {'error': 'invalid_request'}),
                                      ('manual_1218', {'state': 'submitted'})]:
                    request = dict(method='TRADE', target='submit', expires=time.time()+4,
                                   order=dict(self.order, reference=ref))
                    self.assertEqual(model['_build_http_response'](request), (200, expected))
                self.calls.passorder.assert_called_once()
                self.assertIs(sys.modules['order_protocol'], legacy)

    def test_bound_system_id_must_not_change(self):
        self.place()
        row = self.report()
        self.assertEqual(self.status()[1]['system_id'], 'S1')
        row.m_strOrderSysID = 'unrelated'
        self.assertEqual(self.cancel()[0], 409)
        self.calls.cancel.assert_not_called()

    def test_no_new_call_after_broker_order_is_already_present(self):
        from order_protocol import remark
        self.orders.append(SimpleNamespace(m_strRemark=remark(self.order), m_strAccountID='other'))
        self.assertEqual(self.place()[1]['state'], 'unknown')
        self.calls.passorder.assert_not_called()

    def test_target_account_and_limit_guards(self):
        with patch.object(server, 'TRADING_ACCOUNT', 'other'):
            self.assertTrue(server._build_health_payload()['read_only'])
            self.assertEqual(self.place()[1]['reason'], 'trading_disabled')
        self.assertEqual(self.place(client_order_id='big', price=3000)[1]['reason'],
                         'notional_limit_exceeded')
        self.calls.passorder.assert_not_called()

    def test_cancel_timeout_does_not_replay_cancel(self):
        self.place()
        self.report()
        def missing(message, timeout):
            if message['target'] == 'cancel':
                raise BridgeTimeout()
            return server._build_http_response(message)
        with patch.object(self, 'request', side_effect=missing):
            self.assertEqual(self.cancel()[1]['cancel_state'], 'unknown')
        self.assertEqual(self.cancel()[1]['cancel_state'], 'unknown')
        self.calls.cancel.assert_not_called()

    def test_none_quote_is_not_empty_book(self):
        with patch.object(server, 'get_trade_detail_data', return_value=None):
            self.assertEqual(self.place()[1]['reason'], 'query_unavailable')
        self.calls.passorder.assert_not_called()


class RecoveryIndex(unittest.TestCase):
    def test_scope_and_intent(self):
        with tempfile.TemporaryDirectory() as folder:
            channel = Mock()
            channel.request.return_value = (200, {"state": "submitted"})
            ledger = OrderLedger(folder + '/db', channel)
            cfg = dict(account_id='123456', account_type='STOCK', trading_enabled=True)
            intent = dict(account_id='123456', client_order_id='a1', trade_date=today(),
                          side='BUY', symbol='600000.SH', volume=100, price=10)
            self.assertEqual(ledger.submit(cfg, dict(intent, reference=''))[0], 400)
            intent['reference'] = 'PortfolioStrategy_unit_live'
            self.assertEqual(ledger.submit(cfg, intent)[0], 202)
            self.assertEqual(ledger.submit(cfg, dict(intent, reference='second'))[0], 409)
            self.assertEqual(ledger.book(cfg)[1]['orders'][0]['intent'], intent)
            self.assertFalse(ledger.book(dict(cfg, account_id='654321'))[1]['orders'])
