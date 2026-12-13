"""Page registration and unregistration over the checkout component, with isolated catalogue and ledger files."""
import errno
import os
import shlex
import shutil
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import Mock, patch

from adapters import hook_files
from relay_engine import api_checkout, api_platform, api_wire, checkout_acts as acts
from relay_engine import checkout_cli, checkout_lock
from relay_engine.api_principals import OperatorPrincipal
from relay_engine.api_protocol import ComponentRefusal, SeatBinding
from relay_engine.tests import test_checkout_acts as fixture


PAGE = OperatorPrincipal('page')
PANEL = OperatorPrincipal('frank_panel')
SEAT = SeatBinding(fixture.P, 'team', 'seat', 'occupant', 'key', 'session', 1)
DENIED = ComponentRefusal('E_API_AUTH', 'not_signed_in')
OP = 'checkout.register'
REMOVE = 'checkout.unregister'
SAMPLE = dict(checkout_id='cccccccc-cccc-4ccc-8ccc-000000000001', git_common_dir='/common', worktree_path='/resolved checkout')
ROOT = '/selected store'
TOP = '/resolved checkout'


class PageTests(fixture.CheckoutActFixture):
    def setUp(self):
        super().setUp()
        self.registry = api_platform.build_platform().registry
        self.inspect = lambda fd: fixture.clean_state()
        self.resolve = Mock(side_effect=hook_files.resolve_checkout_path)

    def page(self, path, principal=PAGE, repository='repo-a', project='example'):
        hooks = fixture.stand_in_hooks(resolve_checkout_path=self.resolve, inspect_hooks=self.inspect)
        context = SimpleNamespace(port=self.writer, clock=self.clock, store_root=ROOT, checkout_hooks=hooks)
        component = api_checkout.checkout_component()
        args = dict(project=project, repository=repository, worktree_path=path)
        result = component.handlers[OP](args, principal, component.port_factory(context))
        if not isinstance(result, ComponentRefusal):
            api_wire.encode_api_response({'request_id': '1', 'result': result}, self.registry, OP, None)
        return result

    def test_page_register_resolves_in_service(self):
        op = self.registry.operation(OP)
        self.assertEqual((op.principal, op.effect, op.retry, op.browser_get),
                         ('operator', 'operator_confirmed_act', 'none', 'none'))
        self.assertEqual(self.page('relative')['answer']['code'], 'path_not_absolute')
        self.resolve.assert_not_called()
        common, real = self.clone('real checkout')
        link = self.base / 'alias'
        link.symlink_to(real)
        terminal = hook_files.resolve_checkout_path(str(link))
        self.assertEqual((terminal.git_common_dir, terminal.worktree_path), (common, real))
        result = self.page(str(link))
        self.resolve.assert_called_once_with(str(link))
        self.assertEqual(result['answer']['code'], 'registered')
        self.assertEqual(self.routes()[0][3], real)
        self.assertIsNotNone(self.id_file(common))
        # Both surfaces observe the same registration when repeated.
        other = self.register(common, real, ctx=self.ctx(fixture.stand_in_hooks()))
        self.assertEqual(self.page(str(link))['answer'], acts.answer_mapping(other))

    def test_page_register_resolver_answers(self):
        plain, bare = self.base / 'plain', self.base / 'bare'
        plain.mkdir()
        self.git('init', '-q', '--bare', str(bare))
        for path in (str(plain), str(bare)):
            result = self.page(path)
            self.assertEqual(result['answer']['code'], 'not_a_checkout')
            self.assertEqual(result['text'], path + ' is not inside a Git working copy. Nothing changed. '
                             'Give the path of a folder in a Git checkout that has its files checked out.')
        self.assertFalse(self.routes())
        self.resolve.side_effect = None
        for message in (None, 'fatal'):
            self.resolve.return_value = fixture.plain('git_no_answer', git_message=message)
            expected = message or 'no answer within 10 seconds'
            self.assertEqual(self.page(TOP)['text'],
                             f'Git did not answer for {TOP}: {expected}. Nothing changed; try again.')
        self.resolve.return_value = fixture.plain('unknown')
        self.assertEqual(self.page(TOP), fixture.HANDLER_FAULT)

    def test_checkout_acts_principals(self):
        common, path = self.clone()
        ctx = self.ctx(fixture.stand_in_hooks())
        with patch.object(checkout_lock, 'hold') as hold, patch('os.open') as opened:
            for principal in (PANEL, SEAT, fixture.TERMINAL):
                self.assertEqual(self.call(REMOVE, SAMPLE, principal), DENIED)
                self.assertEqual(self.page(path, principal), DENIED)
                if principal != fixture.TERMINAL:
                    self.assertEqual(self.unregister(common, path, principal=principal, ctx=ctx),
                                     ComponentRefusal('E_API_AUTH', 'not_operator'))
                    self.assertEqual(self.register(common, path, principal=principal, ctx=ctx),
                                     ComponentRefusal('E_API_AUTH', 'not_operator'))
            self.resolve.assert_not_called()
            opened.assert_not_called()
            hold.assert_not_called()
        self.assertEqual(self.register(common, path, ctx=ctx).code, 'registered')
        self.assertEqual(self.page(path)['answer']['code'], 'already_registered')
        self.assertEqual(self.call(REMOVE, self.selection(path))['answer']['code'], 'unregistered')
        self.assertEqual(self.register(common, path, ctx=ctx).code, 'registered')
        self.assertEqual(self.unregister(common, path, ctx=ctx).code, 'unregistered')

    def test_register_repository_name(self):
        for name in ['Repo', 'a b', 'a.b', 'a/b', 'a@b', 'a:b', '-ab', '', 'a' * 33]:
            with self.subTest(name=name):
                self.assertEqual(self.page(TOP, PANEL, name), DENIED)
                answer = self.page(TOP, repository=name)['answer']
                self.assertEqual((answer['code'], answer['values']), ('repository_name_invalid', {'name': name}))
        self.resolve.assert_not_called()
        _, path = self.clone()
        self.assertEqual(self.page(path, repository='a' * 32)['answer']['code'], 'registered')
        self.resolve.assert_called_once_with(path)

    def dispatch(self, hooks, path=TOP, *, operation=OP, args=None):
        """Use the real protocol and component with injected Adapter results."""
        from relay_engine import api_protocol, api_schema

        artifact = api_schema.export_schema(self.registry, '3.0')
        runtime = api_protocol.RuntimeContext('scratch-store', 'isolated', 'test', '3.0.0',
                                              'a' * 64, True, {'3.0': artifact})
        context = SimpleNamespace(port=self.writer, clock=self.clock, store_root=ROOT, checkout_hooks=hooks)
        ports = {operation: api_checkout.checkout_component().port_factory(context)}
        hello = api_wire.ApiRequest('1', 'protocol.connect', {'supported': {'min': '3.0', 'max': '3.0'}})
        connected = api_protocol.dispatch_api(api_protocol.initial_connection_state(), hello,
                                               runtime, self.registry, ports)
        if args is None:
            args = dict(project='example', repository='repo-a', worktree_path=path)
        request = api_wire.ApiRequest('2', operation, args)
        return api_protocol.dispatch_api(connected.state, request, runtime, self.registry, ports,
                                         principal=PAGE).response

    def test_page_register_long_outside_text(self):
        for size in (4096, 4097, 65537):
            with self.subTest(size=size):
                message = 'first\n' + 'x' * (size - 11) + '\nlast'
                self.assertEqual(len(message), size)
                resolver = Mock(return_value=fixture.plain('git_no_answer', git_message=message))
                response = self.dispatch(fixture.stand_in_hooks(resolve_checkout_path=resolver))
                self.assertIn('result', response)
                result = response['result']
                self.assertEqual(result['answer']['code'], 'git_no_answer')
                self.assertEqual(result['answer']['values']['git_message'], message)
                self.assertEqual(result['text'], f'Git did not answer for {TOP}: {message}. Nothing changed; try again.')
        common, path = self.clone()
        value = '/' + 'h' * 4097
        hooks = fixture.stand_in_hooks(
            resolve_checkout_path=hook_files.resolve_checkout_path,
            install_hooks=lambda fd: fixture.plain('hooks_dir_elsewhere', value=value, scope='global'))
        response = self.dispatch(hooks, path)
        self.assertIn('result', response)
        result = response['result']
        self.assertEqual(result['answer']['code'], 'hooks_dir_elsewhere')
        self.assertEqual(result['answer']['values']['value'], value)
        self.assertEqual(result['text'],
                         f"This checkout's Git runs hooks from {value}, set in your global Git settings. "
                         "The kit only installs its hooks into the checkout's own hooks folder. Nothing changed. "
                         f"Set `core.hooksPath` in this checkout to {common}/hooks; your other repositories "
                         "keep theirs. Then try again on this page.")

    def test_page_register_over_frame(self):
        # The two ASCII copies alone fill a frame, before any fields or surrounding words.
        message = 'x' * (api_wire.MAX_API_FRAME // 2)
        resolver = Mock(return_value=fixture.plain('git_no_answer', git_message=message))
        hooks = fixture.stand_in_hooks(resolve_checkout_path=resolver)
        before = self.routes(), self.repositories()
        with patch.object(acts, 'register_act') as act, patch.object(checkout_lock, 'hold') as hold:
            response = self.dispatch(hooks)
            resolver.assert_called_once_with(TOP)
            act.assert_not_called()
            hold.assert_not_called()
        self.assertEqual((response['error']['code'], response['error']['cause']['kind']),
                         ('E_API_INTERNAL', 'handler_fault'))
        self.assertEqual((self.routes(), self.repositories()), before)

    def injected(self, code, values, steps=(), status='refused'):
        self.resolve.side_effect = None
        self.resolve.return_value = fixture.plain('resolved', git_common_dir='/common', worktree_path=TOP)
        answer = acts.ActAnswer(status, code, tuple(acts.StepOutcome(*step) for step in steps), values=values)
        with patch.object(acts, 'register_act', return_value=answer) as act:
            result = self.page('/typed alias')
            act.assert_called_once()
        self.assertEqual(result['answer'], acts.answer_mapping(answer))
        return result['text']

    def test_page_register_words(self):
        # Inject the answer only. The handler selects the page form and renders the full line.
        names = dict(project='example', repository='repo-a')
        fault = dict(git_common_dir='/common', error_name='EACCES', error_message='denied')
        late = (('e', 'installed'), ('f', 'new'))
        incomplete = (('f', 'new'),)
        cases = [
            ('project_not_found', dict(project='example'), (),
             'There is no project named example. Nothing changed. Check the name, then try again on this '
             'page.'),
            ('new_unservable', names, (),
             'The project example is stopped, and repo-a is a new repository name for it. Nothing changed.'
             ' Start the project, then try again on this page.'),
            ('hooks_dir_elsewhere', dict(scope='global', value='/external', own_hooks='/own'), (),
             "This checkout's Git runs hooks from /external, set in your global Git settings. The kit only"
             " installs its hooks into the checkout's own hooks folder. Nothing changed. Set "
             '`core.hooksPath` in this checkout to /own; your other repositories keep theirs. Then try '
             'again on this page.'),
            ('hooks_dir_elsewhere', dict(scope='local', value='/external', own_hooks='/own'), (),
             "This checkout's Git runs hooks from /external, set in local. The kit only installs its hooks"
             " into the checkout's own hooks folder. Nothing changed. Move these hooks into /own and "
             'remove the setting, then try again on this page.'),
            ('hooks_dir_elsewhere', dict(scope='local', value='tracked', own_hooks='/own'), (),
             "This checkout's Git runs hooks from tracked, a folder of the project's own tracked files. "
             "The kit only installs its hooks into the checkout's own hooks folder and does not write into"
             " the project's files. Nothing changed. Move these hooks into /own and remove the setting, "
             'then try again on this page.'),
            ('hooks_not_a_folder', dict(path='/hooks'), (),
             "The checkout's hooks folder /hooks is a file, not a folder. Nothing changed. Replace it with"
             ' a folder, then try again on this page.'),
            ('local_hook_conflict', dict(name='pre-commit'), (),
             'pre-commit and pre-commit.adt-local both hold hooks of this project. Nothing changed. Keep '
             'the one you want at pre-commit and delete the other, then try again on this page.'),
            ('hooks_unreadable', dict(git_message='denied'), (),
             "The kit could not finish installing this checkout's hooks (denied), so this registration "
             'attempt did not finish. The hooks may have changed. Fix what the message names, then try '
             'again on this page; it is safe and never ends a registration.'),
            ('checkout_busy', {}, (),
             'Another kit command is working on this checkout. Nothing changed. Try again on this page '
             'when it has finished.'),
            ('checkout_folder_unreadable', fault, (),
             'The checkout folder /common could not be opened (EACCES: denied). Nothing changed. Fix the '
             "folder's permissions or the disk, then try again on this page."),
            ('checkout_id_file_unreadable', fault, (),
             "This checkout's id file in /common could not be read (EACCES: denied). Nothing changed. Fix "
             "the file's permissions or the disk, then try again on this page."),
            ('checkout_lock_failed', fault, (),
             'The kit could not lock the checkout folder /common (EACCES: denied). Nothing changed. Try '
             'again on this page; if it fails again, check the disk.'),
            ('runtime_not_ready', {}, (),
             "The engine cannot read this project's records right now. Nothing changed. Try again on this "
             'page later.'),
            ('runtime_not_ready', {}, late,
             "The engine cannot read this project's records right now, so this registration attempt did "
             "not finish.\nThe kit's hooks are installed.\nThis checkout's id file was written.\nTry again on"
             ' this page later; it is safe and never ends a registration.'),
            ('runtime_not_ready', {}, incomplete,
             "The engine cannot read this project's records right now, so this registration attempt did "
             'not finish.\nWhat this attempt did to this checkout before stopping could not be read.\nTry '
             'again on this page later; it is safe and never ends a registration.'),
            ('new_unservable', names, late,
             'The project example is stopped, and repo-a is a new repository name for it, so this '
             "registration attempt did not finish.\nThe kit's hooks are installed.\nThis checkout's id file "
             'was written.\nStart the project, then try again on this page; it is safe and never ends a '
             'registration.'),
            ('new_unservable', names, incomplete,
             'The project example is stopped, and repo-a is a new repository name for it, so this '
             'registration attempt did not finish.\nWhat this attempt did to this checkout before stopping '
             'could not be read.\nStart the project, then try again on this page; it is safe and never ends'
             ' a registration.'),
        ]
        for code, values, steps, expected in cases:
            with self.subTest(code=code, values=values, steps=steps):
                text = self.injected(code, values, steps)
                self.assertEqual(text, expected)
                for forbidden in ('--checkout .', 'same command', 'run this', 'What the command', '--store-root'):
                    self.assertNotIn(forbidden, text)
                view = checkout_cli.answer_from_mapping(acts.answer_mapping(acts.ActAnswer(
                    'refused', code, tuple(acts.StepOutcome(*step) for step in steps), values=values)))
                self.assertNotIn('on this page', checkout_cli.render(view, act='register'))

    def test_page_target_words(self):
        for code, values, start in [
            ('checkout_registered_elsewhere', dict(other_project='old', other_repository='other'),
             'This checkout is registered with old as other.'),
            ('checkout_registered_elsewhere', dict(other_project='old'),
             "This checkout is registered with old; its repository's name cannot be read right now."),
            ('checkout_registered_elsewhere', dict(project='old'),
             "This checkout is registered with old, but that project's records do not name its repository."),
            ('checkout_route_unmatched', dict(project='old', repository='other'),
             'This checkout has an open registration for old as other, but its id file is missing or '
             'names another registration.'),
        ]:
            self.assertEqual(self.injected(code, values), start + ' Nothing changed. ' + warning(TOP))

    def test_replacement_and_truncated_list(self):
        from relay_engine import checkout_route, checkout_store
        common, path = self.clone('real checkout')
        self.assertEqual(self.page(path)['answer']['code'], 'registered')
        first = self.id_file(common)
        message = self.page(path, repository='different')['text']
        self.assertEqual(message, 'This checkout is registered with example as repo-a. Nothing changed. '
                         + warning(path))
        self.assertEqual(self.unregister(common, path, ctx=self.ctx(fixture.stand_in_hooks())).status, 'ok')
        self.assertEqual(self.page(path)['answer']['code'], 'registered')
        self.assertNotEqual(self.id_file(common), first)
        self.assertEqual(self.page(path, repository='different')['text'], message)
        for i in range(500):
            row = checkout_store.NewRoute(f'cccccccc-cccc-4ccc-8ccc-{i:012d}', fixture.P,
                                          'dddddddd-dddd-4ddd-8ddd-dddddddddddd', '/git', '/a', 1, i+1)
            checkout_store.register_route_step(self.catalogue_conn, row, ledger_order=0, now_ms=i+1)
        self.catalogue_conn.commit()
        listed = checkout_route.list_checkouts(self.writer, store_root=ROOT)
        self.assertTrue(listed.truncated)
        self.assertEqual(len(listed.entries), 500)
        self.assertNotIn(path, [item.worktree_path for item in listed.entries])
        self.assertEqual(self.page(path, repository='different')['text'], message)

    def test_page_late_refusal_names(self):
        steps = (('e', 'installed'), ('f', 'new'), ('g', 'inserted'))
        effects = ("The kit's hooks are installed.\nThis checkout's id file was written.\n"
                   "The project's records now name repo-a.")
        self.assertEqual(self.injected('runtime_not_ready', {}, steps),
                         "The engine cannot read this project's records right now, so this registration "
                         "attempt did not finish.\n" + effects +
                         "\nTry again on this page later; it is safe and never ends a registration.")
        conflict = dict(other_project='alpha', other_repository='web')
        self.assertEqual(self.injected('checkout_registered_elsewhere', conflict, steps),
                         'This checkout is registered with alpha as web.\nSo this registration attempt did not finish.\n'
                         + effects + '\n' + warning(TOP))

    def test_page_register_after_check(self):
        common, path = self.clone('folder with spaces')
        link = self.base / 'alias'
        link.symlink_to(path)
        self.inspect = lambda fd: fixture.plain('hooks_state', missing=('pre-commit',), not_current=())
        result = self.page(str(link))
        self.assertEqual(result['answer']['status'], 'partial')
        self.assertEqual(result['answer']['hooks']['missing'], ['pre-commit'])
        self.assertTrue(result['text'].endswith(
            'Registered, but the hooks are not as installed: pre-commit is missing. '
            f'Run `adt hooks status --checkout {shlex.quote(path)}` and fix what its hook lines name; '
            'its registration line always reads the default store.\n'
            'Then try again on this page; it is safe and never ends a registration.'))

    def test_page_register_progress(self):
        names = dict(project='example', repository='repo-a')
        self.assertEqual(self.injected('registered', names, (('i', 'owed'),), 'partial'),
                         "A project's record of this checkout may not be updated yet. Make sure each "
                         "project this checkout has been registered to is running.\n"
                         "Then try again on this page; it is safe and never ends a registration.")
        fault = dict(git_common_dir='/common', error_name='EACCES', error_message='denied')
        self.assertEqual(self.injected('checkout_id_file_unreadable', fault, (('e', 'installed'),)),
                         "This checkout's id file in /common could not be read or written (EACCES: denied). "
                         "It may have changed.\nSo this registration attempt did not finish.\n"
                         "The kit's hooks are installed.\nFix the folder's permissions or the disk, "
                         "then try again on this page; it is safe and never ends a registration.")
        self.assertEqual(self.injected('checkout_route_unmatched', names, (('g', 'inserted'),)),
                         'This checkout has an open registration for example as repo-a, but its id file is '
                         'missing or names another registration.\nWhat this attempt did to this checkout before '
                         'stopping could not be read.\n' + warning(TOP))

    def call(self, operation, args, principal=PAGE):
        hooks = dict(self.watched_hooks(), resolve_checkout_path=self.resolve)
        context = SimpleNamespace(port=self.writer, clock=self.clock, store_root=ROOT, checkout_hooks=hooks)
        component = api_checkout.checkout_component()
        result = component.handlers[operation](args, principal, component.port_factory(context))
        if not isinstance(result, ComponentRefusal):
            api_wire.encode_api_response({'request_id': '1', 'result': result}, self.registry, operation, None)
        return result

    def selection(self, path):
        entry, = [row for row in self.call('checkout.list', {})['checkouts'] if row['worktree_path'] == path]
        return {key: entry[key] for key in ('checkout_id', 'git_common_dir', 'worktree_path')}

    def listed(self, name='clone'):
        common, path = self.clone(name)
        self.assertEqual(self.register(common, path).code, 'registered')
        return self.selection(path)

    def saved(self, entry):
        common = Path(entry['git_common_dir'])
        return (self.routes(), self.ledger_rows(), self.id_file(common), self.listing(common / 'hooks'))

    def after_list(self, entry, change):
        # The page holds its original selection while the terminal changes the checkout.
        gate = Barrier(2, timeout=30)

        def post():
            gate.wait()
            gate.wait()
            return self.call(REMOVE, entry)

        with ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(post)
            gate.wait()
            try:
                before = change()
            except BaseException:
                gate.abort()
                raise
            gate.wait()
            return before, result.result()

    def end(self, entry):
        answer = self.unregister(entry['git_common_dir'], entry['worktree_path'])
        self.assertEqual(answer.code, 'unregistered')
        return answer

    def test_page_unregister_from_list_entry(self):
        op = self.registry.operation(REMOVE)
        self.assertEqual((op.principal, op.effect, op.retry, op.browser_get),
                         ('operator', 'operator_confirmed_act', 'none', 'none'))
        for missing in (False, True):
            entry = self.listed(str(missing))
            common = Path(entry['git_common_dir'])
            if missing:
                (common / 'adt-checkout-id').unlink()
            result = self.call(REMOVE, entry)
            self.assertEqual(result['answer']['code'], 'unregistered')
            row, = [row for row in self.routes() if row[0] == entry['checkout_id']]
            self.assertEqual(row[8], 'unmatched' if missing else 'matched')
            self.assertIsNotNone(row[7])
            self.assertIsNotNone(row[9])
            self.assertIsNone(self.id_file(common))
            self.assertEqual(result['text'], "Unregistered this checkout. The kit's hooks are removed.")
        self.resolve.assert_not_called()

    def test_page_unregister_stale_selection(self):
        for move in (False, True):
            entry = self.listed(str(move))
            common, path = entry['git_common_dir'], entry['worktree_path']

            def replace():
                if move:
                    Path(path).rename(self.base / 'moved')
                    self.clone(str(move))
                else:
                    self.end(entry)
                self.assertEqual(self.register(common, path).code, 'registered')
                return self.saved(entry)

            before, result = self.after_list(entry, replace)
            self.assertEqual(result['answer']['code'], 'checkout_selection_stale')
            self.assertEqual(self.saved(entry), before)

    def test_page_unregister_after_ended(self):
        entry = self.listed()

        def ended():
            self.end(entry)
            with checkout_lock.hold(entry['git_common_dir']) as held:
                self.assertEqual(hook_files.install_hooks(held.fd).kind, 'installed')

        _, result = self.after_list(entry, ended)
        self.assertEqual(result['answer']['code'], 'not_registered')
        self.assertEqual(result['answer']['hooks']['result'], 'removed')
        self.assertTrue(result['answer']['hooks']['done'])
        self.assertEqual(self.routes()[0][8], 'matched')

    def test_page_unregister_ended_elsewhere(self):
        entry = self.listed()
        common, path = entry['git_common_dir'], entry['worktree_path']

        def replace():
            self.end(entry)
            Path(path).rename(self.base / 'moved')
            self.clone()
            self.assertEqual(self.register(common, path).code, 'registered')
            self.stop()
            self.assertIn(('e', 'owed'), fixture.step_list(self.end(entry)))
            self.restart()
            # Stop B's next registration after step g. Only the earlier ended route owes work.
            ctx = self.ctx(catalogue_job=lambda fn: acts.JobResult('refused'))
            answer = self.register(common, path, ctx=ctx)
            self.assertEqual(answer.code, 'runtime_not_ready')
            self.assertEqual(answer.steps[-1].step, 'g')
            self.assertIsNotNone(self.id_file(common))
            self.assertEqual(len(self.routes()), 2)
            self.assertIsNotNone(self.routes()[-1][7])
            self.assertIsNone(self.routes()[-1][9])
            return self.saved(entry)

        before, result = self.after_list(entry, replace)
        self.assertEqual(result['answer']['code'], 'checkout_selection_stale')
        self.assertEqual(self.saved(entry), before)

    def test_page_unregister_retry_tuple(self):
        entry = self.listed()
        self.end(entry)
        self.assertEqual(self.call(REMOVE, entry)['answer']['code'], 'not_registered')
        common, path = entry['git_common_dir'], entry['worktree_path']
        Path(path).rename(self.base / 'moved')
        self.clone()
        self.assertEqual(self.call(REMOVE, entry)['answer']['code'], 'checkout_selection_stale')
        self.assertEqual(self.register(common, path).code, 'registered')
        replacement = self.selection(path)
        self.assertNotEqual(replacement['checkout_id'], entry['checkout_id'])
        before = self.saved(replacement)
        self.assertEqual(self.call(REMOVE, entry)['answer']['code'], 'checkout_selection_stale')
        self.assertEqual(self.saved(replacement), before)
        self.assertEqual(self.call(REMOVE, replacement)['answer']['code'], 'unregistered')

    def folder_reply(self, result, expected):
        self.assertEqual(result['text'], expected)
        view = checkout_cli.answer_from_mapping(result['answer'])
        self.assertEqual(checkout_cli.render(view, surface='page'), expected)

    def missing(self, entry):
        before = self.routes(), self.ledger_rows()
        shutil.rmtree(entry['git_common_dir'])
        result = self.call(REMOVE, entry)
        self.assertEqual(result['answer']['code'], 'checkout_folder_missing')
        self.folder_reply(result, f"The checkout folder {entry['git_common_dir']} is not there. "
                          "Nothing was unregistered, and no registration was changed. If this checkout is still "
                          "registered and its folder was moved, put the folder back at that path and unregister again. "
                          "Removing a registration whose folder is gone is not available yet.")
        self.assertEqual((self.routes(), self.ledger_rows()), before)

    def test_unregister_folder_missing(self):
        self.missing(self.listed())

    def test_folder_missing_after_ended(self):
        entry = self.listed()
        self.end(entry)
        self.missing(entry)

    def test_unregister_folder_unreadable(self):
        self.unreadable(self.listed())

    def unreadable(self, entry):
        before = self.saved(entry)
        outer = Path(entry['worktree_path'])
        outer.chmod(0)
        try:
            result = self.call(REMOVE, entry)
        finally:
            outer.chmod(0o700)
        self.assertEqual(result['answer']['code'], 'checkout_folder_unreadable')
        self.assertEqual(result['answer']['values']['error_name'], 'EACCES')
        self.folder_reply(result, f"The checkout folder {entry['git_common_dir']} could not be opened "
                          f"(EACCES: {os.strerror(errno.EACCES)}). Nothing was unregistered, and no registration "
                          "was changed. Fix the folder's permissions or the disk, then unregister again.")
        self.assertEqual(self.saved(entry), before)

    def test_stored_invalid_repository_name(self):
        from relay_engine import checkout_store
        common, path = self.clone()
        repository = self.seed_repository('valid-name')
        with checkout_lock.hold(common) as held:
            self.assertEqual(hook_files.install_hooks(held.fd).kind, 'installed')
            route = checkout_store.NewRoute(str(uuid.uuid4()), fixture.P, repository, common, path,
                                             held.dev, held.ino)
            job = self.ctx().catalogue_job(lambda conn: checkout_store.register_route_step(
                conn, route, ledger_order=0, now_ms=self.clock()))
            self.assertIsInstance(job.value, checkout_store.Registered)
            checkout_lock.write_checkout_id(held, route.checkout_id)

        # Inject the old spelling only in the ledger reader. Store always sees a valid row.
        real_read = self.writer.read_declared

        def legacy_read(declared, read):
            def invoke(connections):
                conn = connections[fixture.P]

                def execute(sql, params=()):
                    if sql.startswith(('SELECT name FROM repositories', 'SELECT id, name FROM repositories')):
                        sql = sql.replace('name FROM repositories',
                                          'CASE WHEN id = ? THEN ? ELSE name END FROM repositories')
                        params = (repository, 'Bad.Name', *params)
                    return conn.execute(sql, params)

                return read({**connections, fixture.P: SimpleNamespace(execute=execute)})
            return real_read(declared, invoke)

        with patch.object(self.writer, 'read_declared', legacy_read):
            entry = self.selection(path)
            self.assertEqual(self.call('checkout.list', {})['checkouts'][0]['repository'], 'Bad.Name')
            observed = self.call('checkout.route', dict(git_common_dir=common, worktree_path=path))
            self.assertEqual(observed['repository'], 'Bad.Name')
            self.assertEqual(acts._repository_name(self.ctx(), fixture.P, repository).name, 'Bad.Name')
            before = self.saved(entry)
            with patch.object(checkout_store, 'ensure_repository_step',
                              wraps=checkout_store.ensure_repository_step) as ensure, \
                    patch.object(checkout_store, 'register_route_step',
                                 wraps=checkout_store.register_route_step) as register, \
                    patch.object(checkout_lock, 'hold', wraps=checkout_lock.hold) as hold:
                self.assertEqual(self.page(path, repository='Bad.Name')['answer']['code'], 'repository_name_invalid')
                self.resolve.assert_not_called()
                for principal in (fixture.TERMINAL, PAGE):
                    with self.subTest(surface=principal.surface):
                        answer = self.register(common, path, principal=principal, repository='Bad.Name')
                        ensure.assert_not_called()
                        register.assert_not_called()
                        hold.assert_not_called()
                        self.assertEqual(answer.code, 'repository_name_invalid')
            self.assertEqual(self.saved(entry), before)
            self.assertEqual(self.call(REMOVE, entry)['answer']['code'], 'unregistered')
        self.assertEqual(self.routes()[0][8], 'matched')
        self.assertEqual(self.register(common, path).code, 'registered')

    def injected_removal(self, answer):
        with patch.object(acts, 'unregister_act', return_value=answer) as act:
            result = self.call(REMOVE, SAMPLE)
            act.assert_called_once()
        self.assertEqual(result['answer'], acts.answer_mapping(answer))
        return result['text']

    def test_page_unregister_exclusions(self):
        stale = acts.ActAnswer('refused', 'checkout_selection_stale', ())
        self.assertEqual(self.injected_removal(stale),
                         'This checkout changed after the list was shown, so nothing was unregistered. '
                         'Nothing changed. Refresh the list and try again.')

        for check in (self.unreadable, self.missing):
            for ended in (False, True):
                with self.subTest(folder=check.__name__, ended=ended):
                    entry = self.listed(f'{check.__name__}-{ended}')
                    if ended:
                        self.end(entry)
                    check(entry)

    def test_page_unregister_words(self):
        fault = dict(git_common_dir='/common', error_name='EACCES', error_message='denied')
        for code, values, expected in [
            ('checkout_busy', {}, 'Another kit command is working on this checkout. Nothing changed. '
             'Wait until it has finished.'),
            ('checkout_lock_failed', fault, 'The kit could not lock the checkout folder /common (EACCES: denied). '
             'Nothing changed. If it fails again, check the disk.'),
            ('checkout_id_file_unreadable', fault, "This checkout's id file in /common could not be read "
             "(EACCES: denied). Nothing changed. Fix the file's permissions or the disk."),
            ('runtime_not_ready', {}, "The engine cannot read this project's records right now. Nothing changed."),
        ]:
            with self.subTest(code=code):
                answer = acts.ActAnswer('refused', code, (), values=values)
                self.assertEqual(self.injected_removal(answer),
                                 expected + '\nTo try again, unregister this checkout again from this answer.')
                terminal = checkout_cli.answer_from_mapping(acts.answer_mapping(answer))
                if code == 'runtime_not_ready':
                    expected += ' Run `adt engine status`.'
                self.assertEqual(checkout_cli.render(terminal, act='unregister'), expected +
                                 '\nRun the same command again only if this folder has not been registered again '
                                 'since: it ends whatever registration this folder has when it runs.')
        late = "To finish, unregister this checkout again from this answer; the kit then tries again to remove its hooks."
        steps = (acts.StepOutcome('d', 'matched'), acts.StepOutcome('e', 'ended'))
        deletion = acts.ActAnswer('refused', 'checkout_id_file_unreadable', steps, values=fault)
        self.assertEqual(self.injected_removal(deletion),
                         "This checkout's id file in /common could not be deleted (EACCES: denied). "
                         "Fix the folder's permissions or the disk.\nSo this checkout's unregistration did not finish.\n"
                         "The registration is ended.\nThe project's records of this checkout are ended.\n" + late)
        partial = acts.ActAnswer('partial', 'unregistered', steps, hooks=fixture.HOOKS_REMOVED)
        self.assertEqual(self.injected_removal(partial),
                         "The registration is ended.\nThe project's records of this checkout are ended.\n" + late)

    def dispatch_removal(self, answer):
        # Inject only the act answer. Dispatch still validates the complete encoded response.
        with patch.object(acts, 'unregister_act', return_value=answer) as act:
            response = self.dispatch(fixture.stand_in_hooks(), operation=REMOVE, args=SAMPLE)
            act.assert_called_once()
        return response

    def test_page_unregister_long_outside_text(self):
        for size in (4096, 4097, 65537):
            with self.subTest(size=size):
                message = 'first\n' + 'x' * (size - 11) + '\nlast'
                response = self.dispatch_removal(lock_failure(message))
                self.assertIn('result', response)
                self.assertEqual(response['result']['answer']['values']['error_message'], message)
                self.assertEqual(response['result']['text'],
                                 f'The kit could not lock the checkout folder /common (EACCES: {message}). '
                                 'Nothing changed. If it fails again, check the disk.\n'
                                 'To try again, unregister this checkout again from this answer.')
        message = 'x' * 4098
        hooks = dict(fixture.HOOKS_REMOVED, result='remove_failed',
                     error=dict(call='open', name='pre-commit', errno='13', message=message),
                     remaining=[dict(name='pre-commit', state='stub')])
        response = self.dispatch_removal(acts.ActAnswer('partial', 'unregistered',
                                                       (acts.StepOutcome('d', 'matched'),), hooks=hooks))
        self.assertIn('result', response)
        self.assertEqual(response['result']['answer']['hooks']['error']['message'], message)
        self.assertIn(message, response['result']['text'])

    def test_page_unregister_over_frame(self):
        before = self.routes(), self.repositories()
        with patch.object(checkout_lock, 'hold') as hold:
            response = self.dispatch_removal(lock_failure('x' * (api_wire.MAX_API_FRAME // 2)))
            hold.assert_not_called()
        self.assertEqual((response['error']['code'], response['error']['cause']['kind']),
                         ('E_API_INTERNAL', 'handler_fault'))
        self.assertEqual((self.routes(), self.repositories()), before)


def lock_failure(message):
    return acts.ActAnswer('refused', 'checkout_lock_failed', (),
                          values=dict(git_common_dir='/common', error_name='EACCES', error_message=message))


def warning(path):
    return ('This command ends whatever registration this folder has when it runs. Use it only if this '
            'folder has not been registered again since this answer. If you are unsure, stop. '
            f'Run `adt checkout unregister --checkout {shlex.quote(path)} --store-root {shlex.quote(ROOT)}` '
            'first, then register it again.')
