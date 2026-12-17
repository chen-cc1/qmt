"""Exercise the actual HTTP server and crash recovery against a fake broker."""
from http.client import HTTPConnection
import json
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import server
from order_protocol import today
from shared_memory_protocol import SharedMemoryChannel
from test_gateway_worker import FakeContext


@unittest.skipUnless(sys.platform == 'win32', 'Windows named mapping')
class ProcessRecovery(unittest.TestCase):
    def http(self, method, path, data=None, auth=True):
        headers = {'Content-Type': 'application/json'}
        if auth:
            headers['Authorization'] = 'Bearer ' + self.token
        conn = HTTPConnection('127.0.0.1', self.port, timeout=10)
        try:
            body = json.dumps(data) if isinstance(data, dict) else data
            conn.request(method, path, body, headers)
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    def start_gateway(self):
        gateway = subprocess.Popen([sys.executable, str(Path(__file__).with_name('external_server.py')),
            '--port', str(self.port), '--config', str(self.config), '--shm-name', self.name],
            stdout=subprocess.PIPE)
        self.addCleanup(self.stop_gateway, gateway)
        listening = threading.Event()

        def read_logs():
            with gateway.stdout:
                for line in gateway.stdout:
                    if line.startswith(b'[qmt-gateway] listening on '):
                        listening.set()

        threading.Thread(target=read_logs, daemon=True).start()
        self.assertTrue(listening.wait(10), 'gateway unavailable')
        self.assertEqual(self.http('GET', '/health', auth=False)[0], 401)
        return gateway

    def stop_gateway(self, process):
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=5)

    def test_gateway_killed_between_native_call_and_reply(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.config = Path(folder.name) / 'fake.json'
        self.name = 'Local\\qmt-FAKE-' + secrets.token_hex(16)
        self.token = secrets.token_hex(20)
        account = '900000001'
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            self.port = sock.getsockname()[1]
        self.config.write_text(json.dumps(dict(account_id=account, account_type='STOCK',
                                              auth_token=self.token, trading_enabled=True)))
        gateway = self.start_gateway()
        channel = SharedMemoryChannel(name=self.name)
        channel.open()
        self.addCleanup(channel.close)
        orders, cancelled = [], []
        stop, ready, submitted, resume = (threading.Event() for _ in range(4))

        def place(*args):
            orders.append(SimpleNamespace(m_strRemark=args[-2], m_strAccountID=account,
                m_strInstrumentID='600000', m_strExchangeID='SH', m_nOffsetFlag=48,
                m_strOrderSysID='FAKE1', m_nOrderStatus=50, m_strInsertDate=today(),
                m_dLimitPrice=10, m_nVolumeTotalOriginal=100, m_nVolumeTraded=0))
            submitted.set()
            resume.wait(10)

        def cancel(system_id, *args):
            cancelled.append(system_id)
            orders[0].m_nOrderStatus = 54
            return True

        def route(message):
            result = server._build_http_response(message)
            if message['method'] == 'CONFIG' and result[0] == 200:
                ready.set()
            return result

        def service():
            while not stop.is_set():
                channel.update_qmt_heartbeat()
                channel.process_requests(route)
                stop.wait(.005)

        order = dict(account_id=account, client_order_id='isolated', trade_date=today(),
                     symbol='600000.SH', side='BUY', price=10, volume=100)
        with patch.dict(server.RUNTIME.state), patch.object(server.RUNTIME, 'context_ref', FakeContext()), \
                patch.multiple(server, create=True, TRADING_ACCOUNT=account, passorder=place,
                    get_trade_detail_data=lambda a, t, k: orders if k == 'ORDER' else [],
                    cancel=cancel, can_cancel_order=lambda *a: True):
            worker = threading.Thread(target=service)
            worker.start()
            try:
                self.assertTrue(ready.wait(10))
                self.assertEqual(self.http('POST', '/order', order, auth=False)[0], 401)
                self.assertEqual(self.http('GET', '/order')[0], 405)
                self.assertEqual(self.http('POST', '/order', '{"a":0,"a":1}')[0], 400)

                def first_send():
                    try:
                        self.http('POST', '/order', order)
                    except OSError:
                        pass

                client = threading.Thread(target=first_send)
                client.start()
                self.assertTrue(submitted.wait(8))
                self.stop_gateway(gateway)
                resume.set()
                client.join(10)
                ready.clear()
                gateway = self.start_gateway()
                self.assertTrue(ready.wait(10))
                for _ in range(50):
                    code, report = self.http('POST', '/order', order)
                    if report.get('state') == 'open':
                        break
                    time.sleep(.05)
                self.assertEqual((code, report['state'], len(orders)), (200, 'open', 1))
                self.assertEqual(self.http('POST', '/order', dict(order, volume=200))[0], 409)
                body = dict(account_id=account, client_order_id='isolated')
                self.assertEqual(self.http('POST', '/cancel', body)[1]['cancel_state'], 'requested')
                self.assertEqual(self.http('POST', '/cancel', body)[1]['state'], 'cancelled')
                status = self.http('GET', '/order-status?client_order_id=isolated')[1]
                self.assertEqual(status['cancel_state'], 'confirmed')
                self.assertEqual(cancelled, ['FAKE1'])
                self.assertEqual(len(orders), 1)
            finally:
                resume.set()
                stop.set()
                worker.join(10)
