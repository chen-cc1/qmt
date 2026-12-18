import os
import sys
import threading
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import server
from external_server import config_broadcast_loop
from shared_memory_protocol import (
    BridgeTimeout, SharedMemoryChannel, SLOT_HEADER, STATE_DONE, STATE_PROCESSING,
)


class ConfigBroadcastTest(unittest.TestCase):
    def test_reload_with_uninterrupted_heartbeat(self):
        config = dict(account_id='123', account_type='STOCK', trading_enabled=True)
        store, channel, ledger, stop = Mock(), Mock(), Mock(), Mock()
        store.snapshot.return_value = (config, 1)
        channel.qmt_is_alive.return_value = True
        channel.request.side_effect = lambda request, timeout: server._build_http_response(request)
        stop.is_set.side_effect = [False] * 5 + [True]
        state = server._create_runtime().state
        state.update(init_count=1, last_init_at=100.)
        results = []

        def advance(_):
            results.append(server._trading_allowed('123'))
            if len(results) == 1:
                # NEXUS.stop disables trading. The next init takes only two seconds.
                state.update(trading_enabled=False, init_count=2, last_init_at=102.)
            if len(results) == 3:
                # A new interpreter may reuse the previous counter.
                state.update(trading_enabled=False, last_init_at=103.)

        stop.wait.side_effect = advance
        with patch.object(server.RUNTIME, 'state', state), patch.object(server, 'TRADING_ACCOUNT', '123', create=True):
            config_broadcast_loop(channel, store, stop, ledger)
        self.assertEqual(results, [True] * 5)
        self.assertEqual(ledger.recover.call_count, 3)

    def test_retry_invalid_health_and_rejected_config_without_enabling_trading(self):
        store, channel, ledger, stop = Mock(), Mock(), Mock(), Mock()
        store.snapshot.return_value = ({'trading_enabled': False}, 1)
        channel.qmt_is_alive.side_effect = [True] * 7 + [False, True]
        stop.is_set.side_effect = [False] * 9 + [True]
        health = dict(status='ok', init_count=1, last_init_at=100.)
        channel.request.side_effect = [
            BridgeTimeout('busy'),
            (200, dict(health, init_count=True)),
            (200, dict(health, last_init_at=float('nan'))),
            (200, dict(health, error='unavailable')),
            (200, health), (200, {'status': 'ok', 'error': 'rejected'}),
            (200, health), (200, {'status': 'ok'}),
            (200, health),
            (200, health), (200, {'status': 'ok'}),
        ]
        config_broadcast_loop(channel, store, stop, ledger)
        requests = [call.args[0] for call in channel.request.call_args_list]
        self.assertEqual([r['method'] for r in requests],
                         ['GET'] * 5 + ['CONFIG', 'GET', 'CONFIG', 'GET', 'GET', 'CONFIG'])
        for req in requests:
            if req['method'] == 'CONFIG':
                self.assertIs(req['config']['trading_enabled'], False)
        self.assertEqual(ledger.recover.call_count, 2)
        self.assertEqual(store.reload.call_count, 9)


class SharedMemoryChannelTest(unittest.TestCase):
    def setUp(self):
        self.channel = SharedMemoryChannel(
            name='QmtBridgeTest', slot_count=4,
            slot_payload_size=64 * 1024, quote_payload_size=64 * 1024,
        )
        self.channel.open(initialize=True)
        self.stop_event = threading.Event()
        self.worker = None

    def tearDown(self):
        self.stop_event.set()
        if self.worker is not None:
            self.worker.join(2)
        self.channel.close()

    @staticmethod
    def handler(request):
        if request.get('method') == 'CONFIG':
            return 200, {'status': 'ok', 'config': request.get('config')}
        if request.get('target') == '/slow':
            time.sleep(0.1)
        return 200, {'target': request.get('target'), 'text': '中文'}

    def start_worker(self):
        def run():
            while not self.stop_event.is_set():
                self.channel.process_requests(self.handler)
                time.sleep(0.001)
        self.worker = threading.Thread(target=run)
        self.worker.daemon = True
        self.worker.start()

    def test_request_response(self):
        self.start_worker()
        status, payload = self.channel.request({'method': 'GET', 'target': '/health'})
        self.assertEqual(200, status)
        self.assertEqual('/health', payload['target'])
        self.assertEqual('中文', payload['text'])

    def test_concurrent_requests(self):
        self.start_worker()
        errors = []

        def call(index):
            try:
                status, payload = self.channel.request(
                    {'method': 'GET', 'target': '/item?id=%s' % index}, timeout=5)
                self.assertEqual(200, status)
                self.assertEqual('/item?id=%s' % index, payload['target'])
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=call, args=(index,)) for index in range(24)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)
        self.assertEqual([], errors)

    def test_timeout_slot_is_reclaimed_after_completion(self):
        with self.assertRaises(BridgeTimeout):
            self.channel.request({'method': 'GET', 'target': '/slow'}, timeout=0.01)
        self.channel.process_requests(self.handler)
        # The timed-out request is completed and retired before the new request.
        self.start_worker()
        status, payload = self.channel.request(
            {'method': 'GET', 'target': '/health'}, timeout=1)
        self.assertEqual(200, status)
        self.assertEqual('/health', payload['target'])

    def test_orphaned_completions_do_not_block_health_or_overwrite_processing(self):
        mm = self.channel.mm
        SLOT_HEADER.pack_into(mm, self.channel._slot_offset(0), 819645, STATE_PROCESSING, 90, 0, 0)
        busy = bytes(mm[self.channel.slots_offset:self.channel._slot_offset(1)])
        for index in range(1, self.channel.slot_count):
            SLOT_HEADER.pack_into(mm, self.channel._slot_offset(index), index + 100, STATE_DONE, 35, 88, 200)
        self.start_worker()
        self.assertEqual((200, {'target': '/health', 'text': '中文'}),
                         self.channel.request({'target': '/health'}, timeout=1))
        self.assertEqual(busy, mm[self.channel.slots_offset:self.channel._slot_offset(1)])

    def test_unserializable_responses_do_not_exhaust_slots(self):
        errors = []
        for _ in range(self.channel.slot_count):
            with self.assertRaises(BridgeTimeout):
                self.channel.request({'target': '/bad'}, timeout=0.01)
            self.channel.process_requests(lambda request: (200, object()), lambda: errors.append(True))
        self.assertEqual(self.channel.slot_count, len(errors))
        self.start_worker()
        status, payload = self.channel.request({'target': '/health'}, timeout=1)
        self.assertEqual(200, status)
        self.assertEqual('/health', payload['target'])

    def test_config_and_quotes(self):
        status, payload = self._round_trip({
            'method': 'CONFIG', 'target': '/__bridge/config',
            'config': {'account_id': '123', 'quote_symbols': ['000300.SH']},
        })
        self.assertEqual(200, status)
        self.assertEqual('123', payload['config']['account_id'])
        first_sequence = self.channel.publish_quotes({'quote_sequence': 1, 'quotes': []})
        second_sequence = self.channel.publish_quotes({'quote_sequence': 2, 'quotes': [{'lastPrice': 10}]})
        sequence, snapshot = self.channel.read_quotes()
        self.assertGreater(second_sequence, first_sequence)
        self.assertEqual(second_sequence, sequence)
        self.assertEqual(10, snapshot['quotes'][0]['lastPrice'])

    def _round_trip(self, request):
        def send():
            time.sleep(0.02)
            self.channel.process_requests(self.handler)
        thread = threading.Thread(target=send)
        thread.start()
        result = self.channel.request(request, timeout=1)
        thread.join(1)
        return result


if __name__ == '__main__':
    unittest.main()
