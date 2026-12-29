"""Check the exact page read set and the session requirement for checkout.list."""
import json
from contextlib import closing
from http.client import HTTPConnection
from urllib.parse import urlsplit
import unittest

from relay_engine import api_operator_bridge, jcs


class BridgeReadAllowlistTests(unittest.TestCase):
    def test_read_allowlist_closed(self):
        self.assertEqual(api_operator_bridge._PAGE_READS,
                         {'queue.list', 'queue.get', 'project.settings.get', 'engine.status', 'checkout.list'})
        self.assertEqual(api_operator_bridge._PAGE_OPERATIONS,
                         {'queue.answer', 'queue.dismiss', 'queue.open', 'queue.dismiss-all',
                          'project.settings.set', 'engine.stop', 'engine.project-stop',
                          'engine.project-start', 'queue.allows', 'queue.context', 'queue.revoke', 'checkout.forget', 'checkout.register', 'checkout.unregister'})

        from relay_engine.tests import test_operator_bridge_launch as launch
        fixture = launch.TestOperatorBridgeLaunch()
        self.addCleanup(fixture.doCleanups)
        _, selected = fixture.selected_store_fixture()
        origin, token = fixture.urls[selected].split('/#launch=')
        host = urlsplit(origin).netloc
        headers = {'Host': host, 'Origin': origin, 'Sec-Fetch-Site': 'same-origin',
                   'Content-Type': 'application/json'}

        def request(path, body=None):
            with closing(HTTPConnection(host, timeout=60)) as client:
                client.request('GET' if body is None else 'POST', path, body, headers)
                response = client.getresponse()
                return response.status, response.getheader('Set-Cookie'), response.read()

        route = '/api/read/checkout.list'
        self.assertEqual(request(route)[0], 403)
        status, cookie, _ = request('/api/session', jcs.jcs_encode({'launch': token}))
        self.assertEqual(status, 200)
        headers['Cookie'] = cookie.split(';', 1)[0]
        status, _, body = request(route)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)['result'], {'checkouts': [], 'truncated': 'false',
                                                      'truncated_line': None})

    def test_context_get_refused(self):
        from relay_engine.tests import test_operator_bridge_documents as documents

        page = documents.context_page(self)
        for signed in (False, True):
            with self.subTest(signed=signed):
                headers = dict(page.headers)
                if not signed:
                    del headers['Cookie']
                    del headers['X-ADT-CSRF']
                page.check_refused('route', method='GET', headers=headers)
