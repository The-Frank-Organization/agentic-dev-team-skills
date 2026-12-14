"""Page checkout acts over isolated catalogue and ledger files."""
import errno
import itertools
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import Mock, patch

from adapters import hook_files
from relay_engine import api_checkout, api_platform, api_wire, checkout_acts as acts
from relay_engine import checkout_cli, checkout_lock
from relay_engine import api_writer, checkout_store, store_layout, store_steps, submit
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


FORGET = 'checkout.forget'
EXPECTED_CONFIRM = (
    "Remove this registration? When you confirm, the kit checks {git_common_dir}: if a folder with this "
    "registration's recorded identity is there, nothing is removed and you are sent to Unregister "
    "instead. A different folder at that path, such as a new clone, is left as it is. No folder or file "
    "is changed. If the checkout was moved rather than deleted, its agents' commits and merges there are "
    "refused until you register it again where it is now.")
EXPECTED_FORGET = {
    'checkout_selection_stale': 'This checkout changed after the list was shown, so nothing was unregistered. '
                                'Nothing changed. Refresh the list and try again.',
    'removed': (
        "Removed the registration of {worktree_path} for {project}. The folder it was registered with is not "
        "at that path, so no folder or hook was changed."),
    'record_finished': (
        "This registration had already been removed. {project}'s record no longer lists it as open. No folder "
        "or hook was changed."),
    'already_removed': "This registration was already removed. Nothing changed.",
    'project_not_served': (
        "{project} is not running, so its record cannot be updated. Nothing was removed. Start {project}, "
        "then remove the registration again."),
    'record_unavailable': (
        "{project}'s record could not be updated just now ({reason}). Nothing was removed. Try again."),
    'record_ended_route_open': (
        "{project}'s record now shows this registration as ended, but the registration itself could not be "
        "removed just now ({reason}). Remove it again; trying again is safe. No folder or hook was changed."),
    'record_unknown': (
        "It is not known whether {project}'s record was updated ({reason}). Remove the registration again; "
        "trying again is safe. No folder or hook was changed."),
    'route_unknown': (
        "{project}'s record shows this registration as ended, but it is not known whether the registration "
        "itself was removed ({reason}). Remove it again; trying again is safe. No folder or hook was changed."),
    'marker_unknown': (
        "This registration and its entry in {project}'s record are ended. It is not known whether the last "
        "bookkeeping step finished ({reason}). Removing it again tries that step again, and so does each "
        "later start of {project}. No folder or hook was changed."),
    'record_ended_marker_owed': (
        "This registration and its entry in {project}'s record are ended, but the last bookkeeping step "
        "failed just now ({reason}). Removing it again tries that step again, and so does each later start of "
        "{project}. No folder or hook was changed."),
    'checkout_folder_present': (
        "A folder with this registration's recorded identity is at {git_common_dir}, so nothing was removed. "
        "Use Unregister for this entry; it ends the registration and removes any of the kit's hooks from that "
        "folder."),
    'checkout_folder_unreadable': (
        "The checkout folder {git_common_dir} could not be checked ({error_name}: {error_message}), so "
        "nothing was removed. Fix the folder's permissions or the disk, then try again."),
}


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
        gate = Barrier(2, timeout=60)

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
                          "To remove a registration whose folder is gone, remove it from the checkout list on the operator page.")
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
            # Linux can reuse a freed inode. Delete the folder with an open device/inode route last.
            for ended in (True, False):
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


    def forget(self, entry, principal=PAGE):
        return self.call(FORGET, {'checkout_id': entry['checkout_id']}, principal)

    def expect(self, entry, code, *, reason=None, project='example', **extra):
        text = EXPECTED_FORGET[code].format(**entry, project=project, reason=reason, **extra)
        self.assertEqual(self.forget(entry), {'answer': code, 'text': text})

    def gone(self, name='gone'):
        entry = self.listed(name)
        shutil.rmtree(entry['worktree_path'])
        return entry

    def route_for(self, entry):
        return next(row for row in self.routes() if row[0] == entry['checkout_id'])

    def row_for(self, entry):
        return next(row for row in self.ledger_rows() if row[2] == entry['checkout_id'])

    def submit_path(self):
        return self.writer.read_declared(store_steps.Declared(None, {fixture.P: 'read'}),
                                         lambda db: submit.TableDirectory(db[fixture.P], fixture.P).checkout('repo-a'))

    def unrelated_rows(self):
        def snapshot(conn, excluded):
            with closing(conn.execute("SELECT name FROM sqlite_master WHERE type='table'")) as cursor:
                tables = [row[0] for row in cursor if row[0] != excluded]
            result = {}
            for table in tables:
                name = table.replace('"', '""')
                with closing(conn.execute(f'SELECT * FROM "{name}"')) as cursor:
                    result[table] = cursor.fetchall()
            return result

        catalogue = self.writer.read_catalogue(lambda conn: snapshot(conn, 'checkout_routes'))
        ledger = self.writer.read_declared(store_steps.Declared(None, {fixture.P: 'read'}),
                                           lambda db: snapshot(db[fixture.P], 'repository_checkouts'))
        return catalogue, ledger

    def test_forget_gone_folder(self):
        entry = self.gone()
        path = Path(entry['worktree_path'])
        self.assertEqual(self.submit_path(), path)
        before = self.route_for(entry), self.row_for(entry), self.unrelated_rows()
        with patch.object(checkout_lock, 'hold', side_effect=AssertionError), patch.object(
                os, 'open', wraps=os.open) as opened:
            self.expect(entry, 'removed')
        opened.assert_any_call(entry['git_common_dir'], os.O_RDONLY | os.O_DIRECTORY)
        op = self.registry.operation(FORGET)
        self.assertEqual((op.principal, op.effect, op.retry, op.browser_get),
                         ('operator', 'operator_confirmed_act', 'none', 'none'))
        route, = self.routes()
        row, = self.ledger_rows()
        self.assertEqual((route[:7], row[:4], self.unrelated_rows()), (before[0][:7], before[1][:4], before[2]))
        self.assertEqual((route[8], route[9]), ('unmatched', route[7]))
        self.assertIsNotNone(route[7])
        self.assertIsNotNone(row[4])
        self.assertIsNone(self.submit_path())
        self.assertFalse(self.call('checkout.list', {})['checkouts'])
        self.assertFalse(path.exists())
        self.resolve.assert_not_called()

    def replacement(self, old):
        common, path = self.clone(Path(old['worktree_path']).name)
        self.assertEqual(self.register(common, path).code, 'registered')
        entry, = [row for row in self.call('checkout.list', {})['checkouts']
                  if row['worktree_path'] == path and row['checkout_id'] != old['checkout_id']]
        return {key: entry[key] for key in old}

    def test_forget_recreated_path(self):
        old = self.listed()
        # Keep the inode allocated until Git creates its replacement.
        with closing_fd(old['git_common_dir']):
            shutil.rmtree(old['worktree_path'])
            new = self.replacement(old)
        before = self.saved(new)
        self.expect(old, 'removed')
        self.assertEqual(self.route_for(old)[8], 'unmatched')
        self.assertEqual(self.route_for(new), before[0][-1])
        self.assertEqual(self.saved(new)[1:], before[1:])

    def test_forget_refuses_own_folder(self):
        entry = self.listed()
        before = self.saved(entry)
        self.expect(entry, 'checkout_folder_present')
        self.assertEqual(self.saved(entry), before)

    def test_forget_reused_inode(self):
        for own in (False, True):
            entry = self.listed(str(own))
            common = Path(entry['git_common_dir'])
            if own:
                (common / 'adt-checkout-id').unlink()
            else:
                common.rename(common.with_name('old'))
                common.mkdir()
            before = self.saved(entry)
            dev, ino = before[0][-1][4:6]
            real = os.fstat

            def reused(fd):
                st = real(fd)
                return SimpleNamespace(st_dev=dev, st_ino=ino) if os.path.samestat(st, common.stat()) else st

            with patch.object(os, 'fstat', reused):
                self.expect(entry, 'checkout_folder_present')
                self.assertEqual(self.saved(entry), before)
                self.assertEqual(self.call(REMOVE, entry)['answer']['code'], 'unregistered')
            self.assertEqual(self.route_for(entry)[8], 'unmatched')
            self.assertFalse(self.call('checkout.list', {})['checkouts'])
            if own:
                for name in hook_files.HOOK_NAMES:
                    self.assertFalse((common / 'hooks' / name).exists())
            else:
                self.assertEqual(list(common.iterdir()), [])

    def test_forget_open_errors(self):
        entry = self.gone()
        directory = Path(entry['worktree_path'])
        directory.write_text('not a directory')
        self.expect(entry, 'removed')
        self.assertEqual(directory.read_text(), 'not a directory')
        live = self.listed('live')
        before = self.saved(live)
        real = os.fstat
        failed = []

        def fail(fd):
            st = real(fd)
            if os.path.samestat(st, os.stat(live['git_common_dir'])):
                failed.append(fd)
                raise OSError(errno.EIO, 'failure')
            return st

        with patch.object(os, 'fstat', fail):
            self.expect(live, 'checkout_folder_unreadable', error_name='EIO', error_message=os.strerror(errno.EIO))
        fd, = failed
        with self.assertRaises(OSError) as error:
            real(fd)
        self.assertEqual(error.exception.errno, errno.EBADF)
        self.assertEqual(self.saved(live), before)

    def test_forget_ended_held_and_marker_already_set(self):
        entry = self.ended_owed('held')
        before = self.saved(entry)
        hold = SimpleNamespace(kind='reservation', cause='test')
        with patch.object(self.writer, 'project_view', return_value=(frozenset(), {fixture.P: hold})):
            self.expect(entry, 'project_not_served')
        self.assertEqual(self.saved(entry), before)
        acknowledge = checkout_store.acknowledge_step

        def twice(*args, **kwargs):
            self.assertTrue(acknowledge(*args, **kwargs))
            return acknowledge(*args, **kwargs)

        with patch.object(checkout_store, 'acknowledge_step', twice):
            self.expect(entry, 'record_finished')
        self.assertIsNotNone(self.route_for(entry)[9])

    def test_forget_unreadable_folder(self):
        entry = self.listed()
        before = self.saved(entry)
        path = Path(entry['worktree_path'])
        path.chmod(0)
        try:
            self.expect(entry, 'checkout_folder_unreadable', error_name='EACCES',
                        error_message=os.strerror(errno.EACCES))
        finally:
            path.chmod(0o700)
        self.assertEqual(self.saved(entry), before)

    def move(self, entry):
        moved = Path(entry['worktree_path'] + '-moved')
        Path(entry['worktree_path']).rename(moved)
        return str(moved / '.git'), str(moved)

    def test_forget_moved_clone(self):
        entry = self.listed()
        common, moved = self.move(entry)

        def contents():
            return {p.relative_to(moved): p.read_bytes() if p.is_file() else None for p in Path(moved).rglob('*')}

        before = contents()
        self.expect(entry, 'removed')
        self.assertEqual(contents(), before)
        lines = []
        client = SimpleNamespace(call=lambda op, args, **kw: self.call(op, args), close=lambda: None)
        status = checkout_cli.run_status(SimpleNamespace(checkout=moved, store_root=ROOT),
                                         resolve=hook_files.resolve_checkout_path,
                                         connect=lambda root: client, out=lines.append)
        self.assertEqual((status, lines), (0, ['This checkout is not registered.']))
        self.assertEqual(self.register(common, moved).code, 'registered')
        self.assertNotEqual(self.selection(moved)['checkout_id'], entry['checkout_id'])

    def test_forget_principal(self):
        with patch.object(self.writer, 'read_catalogue') as read, patch.object(os, 'open') as opened:
            for principal in (fixture.TERMINAL, PANEL, SEAT):
                self.assertEqual(self.forget(SAMPLE, principal), DENIED)
                self.assertEqual(acts.forget_act(principal, SAMPLE, ctx=None), DENIED)
            read.assert_not_called()
            opened.assert_not_called()

    def test_forget_already_removed_and_stale(self):
        entry = self.gone()
        self.expect(entry, 'removed')
        before = self.saved(entry)
        self.expect(entry, 'already_removed')
        self.expect(SAMPLE, 'checkout_selection_stale')
        self.assertEqual(self.saved(entry), before)

    def test_forget_words(self):
        self.assertEqual(checkout_cli.FORGET_CONFIRM.format(**SAMPLE), EXPECTED_CONFIRM.format(**SAMPLE))
        for code, template in EXPECTED_FORGET.items():
            values = dict(SAMPLE, project='example', reason='busy', error_name='EIO', error_message='disk')
            self.assertEqual(checkout_cli.forget_text(code, values), template.format(**values))
        long_path = '/' + 'x' * 10000
        with patch.object(acts, 'forget_act', return_value=acts.ActAnswer(
                'ok', 'removed', (), values=dict(project='example', worktree_path=long_path))):
            self.assertEqual(self.forget(SAMPLE)['text'],
                             EXPECTED_FORGET['removed'].format(project='example', worktree_path=long_path))

    def ended_owed(self, name):
        entry = self.listed(name)
        with patch.object(self.writer, 'submit', side_effect=api_writer.WriterUnavailable('busy')):
            self.end(entry)
        self.assertIsNone(self.route_for(entry)[9])
        return entry

    def test_forget_ended_route_owed(self):
        entry = self.ended_owed('owed')
        self.expect(entry, 'record_finished')
        self.assertIsNotNone(self.row_for(entry)[4])
        self.assertIsNotNone(self.route_for(entry)[9])

    def test_forget_unknown_from_ended_branch(self):
        entry = self.ended_owed('ended')
        with patch.object(self.writer, 'submit', return_value=api_writer.JobOutcome(False, None, True)):
            self.expect(entry, 'record_unknown', reason='indeterminate')
        self.expect(entry, 'record_finished')

    def test_forget_project_states(self):
        entry = self.gone()
        original = self.writer.read_catalogue(store_layout.project_routes)
        project = fixture.P
        held = {project: SimpleNamespace(kind='reservation', cause='test')}
        for state in ('held', 'not_served_yet', 'creating', 'absent'):
            rows = original
            if state == 'creating':
                rows = [replace(original[0], state='creating')]
            if state == 'absent':
                rows = []
            view = (frozenset(), held if state == 'held' else {})
            with self.subTest(state=state), patch.object(store_layout, 'project_routes', return_value=rows), \
                    patch.object(self.writer, 'project_view', return_value=view), \
                    patch.object(api_platform, 'service_projects', wraps=api_platform.service_projects) as states, \
                    patch.object(acts, 'os', SimpleNamespace(open=Mock(side_effect=AssertionError), O_RDONLY=0, O_DIRECTORY=os.O_DIRECTORY)):
                self.expect(entry, 'project_not_served', project=project if state == 'absent' else 'example')
                self.assertEqual(states.call_args.args[2:], view)

    def test_forget_refused_read(self):
        with patch.object(self.writer, 'read_catalogue', side_effect=api_writer.WriterUnavailable('busy')), \
                patch.object(self.writer, 'submit') as ledger, patch.object(self.writer, 'submit_declared') as cat:
            self.assertEqual(self.forget(SAMPLE), fixture.NOT_READY)
            ledger.assert_not_called()
            cat.assert_not_called()

    def test_forget_step_body_raises(self):
        entry = self.gone()
        step = checkout_store.forget_route_step

        def fail(*args, **kwargs):
            step(*args, **kwargs)
            raise RuntimeError('step')

        with patch.object(checkout_store, 'forget_route_step', fail):
            self.expect(entry, 'record_ended_route_open', reason='rolled back')
        self.assertIsNone(self.route_for(entry)[7])
        self.assertIsNotNone(self.row_for(entry)[4])
        with patch.object(self.writer, 'submit_declared', side_effect=RuntimeError('port')):
            with self.assertRaisesRegex(RuntimeError, 'port'):
                self.forget(entry)

    def test_forget_job_outcomes(self):
        for boundary, unknown in zip('efh', ('record_unknown', 'route_unknown', 'marker_unknown')):
            method = 'submit' if boundary == 'e' else 'submit_declared'
            real = getattr(self.writer, method)

            def committed(*args):
                return replace(real(*args), fault='rollback_failed')

            cases = [(committed, None),
                     (lambda *a: api_writer.JobOutcome(False, None, True, 'rollback_failed'), 'rollback_failed'),
                     (lambda *a: api_writer.JobOutcome(False, None, True, 'commit_unknown'), 'indeterminate'),
                     (api_writer.WriterUnavailable('rollback_failed'), 'rollback_failed'),
                     (api_writer.TurnIndeterminate(), 'indeterminate')]
            for index, (effect, reason) in enumerate(cases):
                with self.subTest(boundary=boundary, index=index):
                    name = boundary + str(index)
                    entry = self.ended_owed(name) if boundary == 'h' else self.gone(name)
                    success = 'record_finished' if boundary == 'h' else 'removed'
                    with patch.object(self.writer, method, side_effect=effect):
                        self.expect(entry, unknown if reason else success, reason=reason)
                    if reason:
                        self.expect(entry, success)
                    self.assertIsNotNone(self.route_for(entry)[9])
                    self.assertIsNotNone(self.row_for(entry)[4])

    def test_forget_job_refusals(self):
        for boundary, code in zip('efh', ('record_unavailable', 'record_ended_route_open', 'record_ended_marker_owed')):
            method = 'submit' if boundary == 'e' else 'submit_declared'
            entry = self.ended_owed(boundary) if boundary == 'h' else self.gone(boundary)
            before = self.saved(entry)
            with patch.object(self.writer, method, side_effect=api_writer.WriterUnavailable('busy')):
                self.expect(entry, code, reason='busy')
            if boundary == 'e':
                self.assertEqual(self.saved(entry), before)
                with patch.object(self.writer, method, side_effect=api_writer.WriterUnavailable('project_not_served')):
                    self.expect(entry, 'project_not_served')
                self.assertEqual(self.saved(entry), before)
            else:
                self.assertIsNotNone(self.row_for(entry)[4])
                if boundary == 'h':
                    self.assertIsNone(self.route_for(entry)[9])
                else:
                    self.assertEqual(self.selection(entry['worktree_path']), entry)
            self.expect(entry, 'record_finished' if boundary == 'h' else 'removed')

    def test_retry_words_promise_no_success(self):
        entry = self.ended_owed('retry')
        with patch.object(self.writer, 'submit_declared', side_effect=api_writer.WriterUnavailable('busy')):
            self.expect(entry, 'record_ended_marker_owed', reason='busy')
        with patch.object(self.writer, 'submit_declared', side_effect=api_writer.TurnIndeterminate()):
            self.expect(entry, 'marker_unknown', reason='indeterminate')
        for _ in range(2):
            self.stop()
            self.restart()
            with patch.object(self.writer, 'submit', side_effect=api_writer.WriterUnavailable('busy')):
                api_checkout.settle_owed_ends(self.writer, fixture.P, now_ms=self.clock,
                                               stopping=lambda: False, log=lambda *a: None)
            self.assertIsNone(self.route_for(entry)[9])

    def during_forget(self, entry, change):
        gate = Barrier(2, timeout=60)
        real = self.writer.submit

        def pause(*args):
            gate.wait()
            gate.wait()
            return real(*args)

        with ThreadPoolExecutor(max_workers=1) as pool:
            with patch.object(self.writer, 'submit', pause):
                result = pool.submit(self.forget, entry)
                try:
                    gate.wait()
                    change()
                    gate.wait()
                except BaseException:
                    gate.abort()
                    raise
            return result.result()

    def test_forget_project_not_served(self):
        entry = self.gone()
        before = self.saved(entry)
        self.stop()
        with patch.object(acts, 'os', SimpleNamespace(open=Mock(side_effect=AssertionError), O_RDONLY=0, O_DIRECTORY=os.O_DIRECTORY)):
            self.expect(entry, 'project_not_served')
        self.restart()
        self.assertEqual(self.saved(entry), before)
        self.expect(entry, 'removed')
        other = self.gone('race')
        before = self.saved(other)
        self.assertEqual(self.during_forget(other, self.stop)['answer'], 'project_not_served')
        self.restart()
        self.assertEqual(self.saved(other), before)

    def test_forget_settles_after_concurrent_end(self):
        self.assertIn(FORGET, api_checkout.checkout_component().handlers)
        for refuse in (False, True):
            old = self.listed(str(refuse))
            moved = self.move(old)
            new = self.replacement(old)
            before = self.route_for(new), self.row_for(new)

            def end():
                with patch.object(self.writer, 'submit', side_effect=api_writer.WriterUnavailable('busy')):
                    self.assertEqual(self.unregister(*moved).code, 'unregistered')
                self.assertIsNone(self.route_for(old)[9])

            real = self.writer.submit_declared

            def declared(job):
                if refuse and self.route_for(old)[7] is not None and self.route_for(old)[9] is None:
                    # The first submission after the concurrent end is f. Only h is refused.
                    calls.append(job)
                    if len(calls) == 2:
                        raise api_writer.WriterUnavailable('busy')
                return real(job)

            calls = []
            with patch.object(self.writer, 'submit_declared', declared):
                result = self.during_forget(old, end)
            if refuse:
                self.assertEqual(result['answer'], 'record_ended_marker_owed')
                self.assertIsNone(self.route_for(old)[9])
                self.expect(old, 'record_finished')
            else:
                self.assertEqual(result['answer'], 'record_finished')
            self.assertIsNotNone(self.route_for(old)[9])
            self.assertEqual((self.route_for(new), self.row_for(new)), before)

    @contextmanager
    def isolated(self, name):
        # A separate isolated store can be reopened after the child writer is killed.
        from relay_engine.tests.test_store_lifecycle import _materialize_incumbent_store
        root = self.base / name
        store_layout.open_catalogue(root, kind='isolated').close()
        _materialize_incumbent_store(root)
        with isolated_writer(root) as writer, patch.object(self, 'writer', writer), patch.object(self, 'root', root):
            yield root

    def kill_after_write(self, root, entry, moved=None):
        # The child alone holds the writer when it dies. The parent reopens both files.
        command = 'from relay_engine.tests.test_checkout_page import crash_worker; crash_worker()'
        data = json.dumps([str(root), entry, moved])
        env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[2]), PYTHONDONTWRITEBYTECODE='1')
        result = subprocess.run([sys.executable, '-B', '-c', command, data], env=env,
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, -signal.SIGKILL, result.stderr)
        self.assertEqual(result.stdout.strip(), 'superseded' if moved else 'ended')

    def test_forget_death_between_jobs(self):
        with self.isolated('death') as root:
            entry = self.gone()
        self.kill_after_write(root, entry)
        with isolated_writer(root) as writer, patch.object(self, 'writer', writer):
            self.assertEqual(self.selection(entry['worktree_path']), entry)
            self.assertIsNotNone(self.row_for(entry)[4])
            outcomes = []
            real = writer.submit

            def run(*args):
                outcome = real(*args)
                outcomes.append(outcome.value)
                return outcome

            with patch.object(writer, "submit", run):
                self.expect(entry, "removed")
            self.assertEqual(outcomes, ["unchanged"])

    def test_forget_races_owed_write(self):
        self.seed_repository('repo-a')
        common, path = self.clone()
        self.stop()
        self.assertEqual(self.register(common, path).code, 'registered')
        self.restart()
        entry = self.selection(path)
        self.assertIsNone(self.route_for(entry)[9])
        self.assertFalse(self.ledger_rows())
        moved = self.move(entry)

        # Give the crash run a private copy of the exact same owed state.
        root = self.base / 'crash'
        with closing(store_layout.open_catalogue(root, kind='isolated')) as target:
            self.catalogue_conn.backup(target)
        with closing(store_layout.open_ledger_readonly(self.root, fixture.P)) as ledger, \
                closing(store_layout.open_ledger(root, fixture.P, create=True)) as target:
            ledger.backup(target)

        def check():
            self.assertIsNotNone(self.row_for(entry)[4])
            self.assertIsNotNone(self.route_for(entry)[9])
            self.assertIsNone(self.submit_path())

        race_write(self.writer, entry, moved, self.clock, False)
        check()
        self.kill_after_write(root, entry, moved)
        with isolated_writer(root) as writer, patch.object(self, 'writer', writer):
            check()


@contextmanager
def closing_fd(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        yield
    finally:
        os.close(fd)


@contextmanager
def isolated_writer(root):
    with closing(api_writer.StoreWriter(root, runtime_instance_id='forget-test')) as writer:
        writer.start()
        writer.open_project(fixture.P)
        yield writer


def crash_worker():
    root, entry, moved = json.loads(sys.argv[1])
    with isolated_writer(Path(root)) as writer:
        clock = itertools.count(3000).__next__
        if moved:
            race_write(writer, entry, moved, clock, True)
        else:
            submit_job = writer.submit

            def last(*args):
                result = submit_job(*args)
                if result.commit:
                    die(result.value)
                raise AssertionError(result)

            with patch.object(writer, 'submit', last):
                post_forget(writer, entry, clock)


def die(result):
    print(result, flush=True)
    os.kill(os.getpid(), signal.SIGKILL)


def post_forget(writer, entry, clock):
    component = api_checkout.checkout_component()
    context = SimpleNamespace(port=writer, clock=clock, store_root=ROOT)
    return component.handlers[FORGET]({'checkout_id': entry['checkout_id']}, PAGE, component.port_factory(context))


def race_write(writer, entry, moved, clock, kill):
    gate = Barrier(2, timeout=60)
    ctx = acts.checkout_context(SimpleNamespace(port=writer, clock=clock), fixture.REAL_HOOKS)
    writes = []
    acknowledgements = []

    def ledger(project, fn):
        if not writes:
            result = ctx.ledger_job(project, fn)  # ensure repository
        else:
            gate.wait()  # register has selected the owed write
            gate.wait()
            result = ctx.ledger_job(project, fn)
            if kill:
                die(result.value)
        writes.append(result.value)
        return result

    def catalogue(fn):
        result = ctx.catalogue_job(fn)
        acknowledgements.append(result.value)
        return result

    args = dict(project='example', repository='repo-a', git_common_dir=moved[0], worktree_path=moved[1])
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(acts.register_act, fixture.TERMINAL, args,
                             ctx=replace(ctx, ledger_job=ledger, catalogue_job=catalogue))
        try:
            gate.wait()
            result = post_forget(writer, entry, clock)
            if result['answer'] != 'removed':
                raise AssertionError(result)
            gate.wait()
        except BaseException:
            gate.abort()
            raise
        future.result()
    if writes[-1] != 'superseded' or acknowledgements[-1] is not False:
        raise AssertionError((writes, acknowledgements))


def lock_failure(message):
    return acts.ActAnswer('refused', 'checkout_lock_failed', (),
                          values=dict(git_common_dir='/common', error_name='EACCES', error_message=message))


def warning(path):
    return ('This command ends whatever registration this folder has when it runs. Use it only if this '
            'folder has not been registered again since this answer. If you are unsure, stop. '
            f'Run `adt checkout unregister --checkout {shlex.quote(path)} --store-root {shlex.quote(ROOT)}` '
            'first, then register it again.')
