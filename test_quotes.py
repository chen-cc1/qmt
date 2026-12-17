import unittest
from types import SimpleNamespace
from unittest.mock import patch

import server


class QuoteSubscription(unittest.TestCase):
    def test_tick_reaches_quote_cache(self):
        code = '600000.SH'
        tick = {'time': 1797472800000, 'lastPrice': 10.5}

        def subscribe_quote(stock_code, period, dividend_type, result_type='', callback=None):
            if callback and result_type == 'dict':
                callback({stock_code: tick})
            return 1

        with patch.object(server, 'RUNTIME', server._create_runtime()):
            server._set_manual_quote_symbol(code, True)
            server._ensure_quote_subscriptions(SimpleNamespace(subscribe_quote=subscribe_quote))
            snapshot = server._build_quotes_payload()
            self.assertEqual(snapshot['quote_subscription_count'], 1)
            self.assertEqual(snapshot['quote_count'], 1)
            self.assertEqual(snapshot['quotes'][0]['data'][code], tick)
