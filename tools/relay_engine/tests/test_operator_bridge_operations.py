import unittest
from unittest.mock import patch

from relay_engine import api_operator_bridge, api_platform, api_wire, jcs
from relay_engine.api_principals import OperatorPrincipal
from relay_engine.tests import test_operator_bridge_documents as documents


class PageOperationRegistryTests(unittest.TestCase):
    def test_page_allows_registered_dismiss_all(self):
        names = api_operator_bridge._PAGE_OPERATIONS
        self.assertIn(
            "queue.dismiss-all", names, f"page allowlist has {sorted(names)}"
        )
        self.assertNotIn("queue.dismiss_all", names)

    def test_page_allows_settings_read_and_write_through_matching_routes(self):
        self.assertIn('project.settings.get', api_operator_bridge._PAGE_READS)
        self.assertNotIn('project.settings.set', api_operator_bridge._PAGE_READS)
        self.assertIn('project.settings.set', api_operator_bridge._PAGE_OPERATIONS)
        self.assertNotIn('project.settings.get', api_operator_bridge._PAGE_OPERATIONS)

    def test_standing_allows_require_the_page_post_route(self):
        registry = api_platform.build_platform().registry
        for name in ('queue.allows', 'queue.revoke'):
            with self.subTest(name=name):
                self.assertIn(name, api_operator_bridge._PAGE_OPERATIONS)
                self.assertNotIn(name, api_operator_bridge._PAGE_READS)
                self.assertEqual(registry.operation(name).principal, 'operator')

    def test_every_page_operation_is_registered(self):
        registry = api_platform.build_platform().registry
        for name in sorted(api_operator_bridge._PAGE_OPERATIONS):
            with self.subTest(operation=name):
                self.assertIsNotNone(registry.operation(name), name)

    def test_every_page_read_is_registered(self):
        registry = api_platform.build_platform().registry
        for name in sorted(api_operator_bridge._PAGE_READS):
            with self.subTest(operation=name):
                self.assertIsNotNone(registry.operation(name), name)

    def test_context_signed(self):
        page = documents.context_page(self)
        status, body = page.context_request()
        self.assertEqual(status, 409, (status, body, page.dispatch.call_count, page.answer.call_count))
        envelope = page.check_answer(body)
        self.assertEqual(envelope, {
            'request_id': '1',
            'error': {'code': 'E_QUEUE_STATE', 'class': 'conflict',
                      'cause': {'kind': 'item_not_found'}, 'remedy': 'refresh_list'},
        })

    def test_context_session(self):
        page = documents.context_page(self)
        headers = dict(page.headers)
        del headers['Cookie']
        page.check_refused('session', headers=headers)

    def test_context_csrf(self):
        page = documents.context_page(self)
        headers = dict(page.headers)
        token = headers['X-ADT-CSRF']
        headers['X-ADT-CSRF'] = ('A' if token[0] != 'A' else 'B') + token[1:]
        page.check_refused('csrf', headers=headers)

    def test_context_bad_json(self):
        page = documents.context_page(self)
        page.check_refused('args', body=b'{')
        page.check_refused('args', body=b' ' + jcs.jcs_encode(page.args))

    def test_context_invalid_args(self):
        from relay_engine.operator_queue import component

        page = documents.context_page(self)
        with patch.object(component, 'args_from_wire', wraps=component.args_from_wire) as handler:
            page.check_refused('args', body=b'{}')
            request = api_wire.ApiRequest('1', 'queue.context', {})
            result = page.bridge._dispatch(page.bridge._page_state(), request,
                                           principal=OperatorPrincipal('page'))
            self.assertEqual(result.response, {
                'request_id': '1',
                'error': {'code': 'E_API_PROTOCOL', 'class': 'wire',
                          'cause': {'kind': 'invalid_args'}, 'remedy': 'resend_valid_request'},
            })
            handler.assert_not_called()

    def test_context_prior_bridge(self):
        page = documents.context_page(self)
        current = api_operator_bridge._PAGE_OPERATIONS
        prior = frozenset({
            'checkout.forget', 'checkout.register', 'checkout.unregister',
            'queue.allows', 'queue.revoke', 'queue.answer', 'queue.dismiss', 'queue.open',
            'queue.dismiss-all', 'project.settings.set', 'engine.stop',
            'engine.project-stop', 'engine.project-start',
        })
        self.assertEqual(current, prior | {'queue.context'})
        with patch.object(api_operator_bridge, '_PAGE_OPERATIONS', prior):
            reply = page.context_request()
            self.assertEqual(page.dispatch.call_count, 0)
            page.check_refusal(reply, 'route')
        self.assertIs(api_operator_bridge._PAGE_OPERATIONS, current)
