"""The checkout registration act against the real writer, real scratch clones and Adapter's functions."""
import base64
from contextlib import closing
from dataclasses import replace
import errno
import fcntl
import itertools
import json
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import subprocess
import sys
import textwrap
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from adapters import hook_files
from relay_engine import (api_checkout, api_terminal, api_writer, checkout_acts, checkout_lock,
                          checkout_store, jcs, store_layout, store_steps)
from relay_engine.api_principals import OperatorPrincipal
from relay_engine.api_protocol import ComponentRefusal
from relay_engine.tests import test_api_writer as writer_fixture


P = writer_fixture.P
Q = writer_fixture.Q
TERMINAL = OperatorPrincipal('terminal')
NOT_READY = ComponentRefusal('E_API_UNAVAILABLE', 'runtime_not_ready')
HANDLER_FAULT = ComponentRefusal('E_API_INTERNAL', 'handler_fault')
REGISTRATION_OUTCOMES = {
    'a': {'verified'}, 'b': {'locked'}, 'c': {'keys_read'}, 'd': {'clear'}, 'e': {'installed'},
    'f': {'kept', 'new'}, 'g': {'found', 'inserted', 'read_readonly'},
    'h': {'registered', 'already_registered'}, 'i': {'written', 'superseded', 'owed'},
    'j': {'clean', 'not_clean', 'hooks_dir_elsewhere', 'hooks_not_a_folder', 'hooks_unreadable',
          'git_too_old'},
}
REAL_HOOKS = {name: getattr(hook_files, name)
              for name in ('install_hooks', 'inspect_hooks', 'remove_hooks', 'resolve_checkout_path')}


def plain(kind, **fields):
    """A result of no Adapter class: only its kind and the named fields."""
    return SimpleNamespace(kind=kind, **fields)


def clean_state():
    return plain('hooks_state', missing=(), not_current=())


def stand_in_hooks(**overrides):
    hooks = {'install_hooks': lambda fd: plain('installed', written=(), chained=()),
             'inspect_hooks': lambda fd: clean_state(),
             'remove_hooks': lambda fd: plain('removed', done=()),
             'resolve_checkout_path': lambda path: plain('resolved', git_common_dir=path, worktree_path=path)}
    hooks.update(overrides)
    return hooks


def step_list(answer):
    return [(step.step, step.outcome) for step in answer.steps]


def open_fds():
    return sorted(int(name) for name in os.listdir('/dev/fd' if sys.platform == 'darwin' else '/proc/self/fd'))


class CheckoutActFixture(writer_fixture.GuardedWriterFixture):
    def setUp(self):
        super().setUp()
        self.base = self.root.parent
        home = self.base / 'home'
        home.mkdir()
        env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
        env.update(HOME=str(home), GIT_CONFIG_NOSYSTEM='1')
        self.git_env = env
        patcher = patch.dict(os.environ, {'HOME': str(home)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.tick = itertools.count(2000)
        self.clock = lambda: next(self.tick)

    # -- clones ---------------------------------------------------------------------------

    def git(self, *args, cwd=None):
        return subprocess.run(['git', *args], cwd=cwd, env=self.git_env, check=True,
                              capture_output=True, text=True).stdout

    def clone(self, name='clone'):
        path = self.base / name
        self.git('init', '-q', str(path))
        return str((path / '.git').resolve()), str(path.resolve())

    def args(self, common, worktree, *, project='example', repository='repo-a'):
        return {'project': project, 'repository': repository, 'git_common_dir': common,
                'worktree_path': worktree}

    # -- contexts and acts -----------------------------------------------------------------

    def ctx(self, hooks=None, **overrides):
        service = SimpleNamespace(port=self.writer, clock=self.clock)
        context = checkout_acts.checkout_context(service, REAL_HOOKS if hooks is None else hooks)
        return replace(context, **overrides)

    def register(self, common, worktree, *, ctx=None, principal=TERMINAL, **names):
        return checkout_acts.register_act(principal, self.args(common, worktree, **names),
                                          ctx=self.ctx() if ctx is None else ctx)

    # -- store reads -----------------------------------------------------------------------

    def routes(self):
        def read(conn):
            with closing(conn.execute('SELECT checkout_id, project_id, repository_id, worktree_path, dev, ino, '
                                      'created_at, ended_at, end_reason, ledger_synced_at '
                                      'FROM checkout_routes ORDER BY created_at')) as cursor:
                return cursor.fetchall()
        return self.writer.read_catalogue(read)

    def ledger(self, sql, args=(), project=P):
        def read(conn):
            with closing(conn.execute(sql, args)) as cursor:
                return cursor.fetchall()
        return self.writer.read_declared(store_steps.Declared(None, {project: 'read'}),
                                         lambda handles: read(handles[project]))

    def repositories(self, project=P):
        return self.ledger('SELECT id, name FROM repositories ORDER BY name', project=project)

    def ledger_rows(self, project=P):
        return self.ledger('SELECT repository_id, path, checkout_id, route_created_at, ended_at '
                           'FROM repository_checkouts ORDER BY path', project=project)

    def listing(self, folder):
        folder = Path(folder)
        if not folder.exists() and not folder.is_symlink():
            return None
        if folder.is_symlink():
            return ('link', os.readlink(folder))
        return {child.name: child.read_bytes() for child in sorted(folder.iterdir()) if child.is_file()}

    def id_file(self, common):
        path = Path(common) / 'adt-checkout-id'
        return path.read_text() if path.exists() else None

    def stop(self):
        self.assertEqual(self.writer.request_project_stop(P, 'test'), 'stopped')
        self.writer.submit_declared(api_writer.DeclaredJob(
            store_steps.Declared('written', {}), lambda _: api_writer.JobOutcome(False, None)))
        self.assertNotIn(P, self.writer.served_projects())

    def restart(self):
        self.assertEqual(self.writer.request_project_start(P, 'test'), 'started')
        self.writer.submit_declared(api_writer.DeclaredJob(
            store_steps.Declared('written', {}), lambda _: api_writer.JobOutcome(False, None)))
        self.assertIn(P, self.writer.served_projects())

    def assert_control_fails(self, check):
        with self.assertRaises(AssertionError):
            check()

    def seed_repository(self, name, project=P):
        def insert(conn):
            return api_writer.JobOutcome(True, checkout_store.ensure_repository_step(
                conn, project, name, now_ms=1).repository_id)
        path = str(store_layout.ledger_path(self.root, project).absolute())
        outcome = self.writer.submit(project, writer_fixture.Job(insert, frozenset({path})))
        self.assertTrue(outcome.commit)
        return outcome.value

    def terminal(self, hooks):
        """TerminalActs' real dispatch, with a stand-in for the signature check only."""
        context = SimpleNamespace(port=self.writer, clock=self.clock, checkout_hooks=hooks)
        acts = api_terminal.TerminalActs()
        acts.register_ports([api_checkout.CheckoutPort(self.writer, context)])
        service = api_terminal.TerminalService(context, acts, verify=lambda message, signature: TERMINAL)

        def call(purpose, args):
            challenge = service.challenge()
            reply = service.act({'challenge_id': challenge['challenge_id'], 'purpose': purpose,
                                 'args_base64': base64.b64encode(jcs.jcs_encode(args)).decode('ascii'),
                                 'signature_base64': 'AA=='})
            if isinstance(reply, ComponentRefusal):
                return reply
            return json.loads(base64.b64decode(reply['result_base64']))
        return call

    def superseded_answer(self):
        """Clone A routed at a path with its write owed; A moved; clone B registered there; A rerun."""
        common, worktree = self.clone('moving')
        base = self.ctx()
        calls = {'ledger': 0}

        def ledger_once(project, fn):
            calls['ledger'] += 1
            if calls['ledger'] == 2:
                raise RuntimeError('service died after step h')
            return base.ledger_job(project, fn)

        with self.assertRaises(RuntimeError):
            self.register(common, worktree, ctx=replace(base, ledger_job=ledger_once),
                          repository='repo-moved')
        moved = self.base / 'moved-away'
        os.rename(worktree, moved)
        c_b, w_b = self.clone('moving')
        self.assertEqual(w_b, worktree)
        self.assertEqual(self.register(c_b, w_b, repository='repo-moved').status, 'ok')
        return self.register(str((moved / '.git').resolve()), worktree, repository='repo-moved')


class RegistrationOrderTests(CheckoutActFixture):
    def test_register_order(self):
        common, worktree = self.clone()
        trace = []
        base = self.ctx()

        def traced(name, fn):
            def call(*args, **kwargs):
                trace.append(name)
                return fn(*args, **kwargs)
            return call

        write_id = checkout_lock.write_checkout_id
        with patch.object(checkout_lock, 'write_checkout_id', traced('id', write_id)):
            answer = self.register(common, worktree, ctx=replace(
                base, install_hooks=traced('install', base.install_hooks),
                ledger_job=traced('ledger', base.ledger_job),
                catalogue_job=traced('catalogue', base.catalogue_job),
                inspect_hooks=traced('inspect', base.inspect_hooks)))
        self.assertEqual(answer.status, 'ok', answer)
        # ensure, route, then the owed write and its acknowledgement, then the after-check.
        self.assertEqual(trace, ['install', 'id', 'ledger', 'catalogue', 'ledger', 'catalogue', 'inspect'])

        # A fault after each step leaves r12 section 9's row: raise at the next step's first call.
        rows = (('e', 'id', 1, {'hooks'}), ('f', 'ledger', 1, {'hooks', 'id'}),
                ('g', 'catalogue', 1, {'hooks', 'id', 'repository'}),
                ('h', 'ledger', 2, {'hooks', 'id', 'repository', 'route'}),
                ('i', 'catalogue', 2, {'hooks', 'id', 'repository', 'route', 'ledger_row'}))
        for after, kind, number, left in rows:
            with self.subTest(fault_after=after):
                c2, w2 = self.clone(f'fault-{after}')
                calls = {'ledger': 0, 'catalogue': 0, 'id': 0}

                def fail_at(name, fn):
                    def call(*args, **kwargs):
                        calls[name] += 1
                        if (name, calls[name]) == (kind, number):
                            raise RuntimeError('service died')
                        return fn(*args, **kwargs)
                    return call

                ctx = replace(base, ledger_job=fail_at('ledger', base.ledger_job),
                              catalogue_job=fail_at('catalogue', base.catalogue_job))
                with patch.object(checkout_lock, 'write_checkout_id', fail_at('id', write_id)):
                    with self.assertRaises(RuntimeError):
                        self.register(c2, w2, ctx=ctx, repository=f'repo-{after}')
                self.assertEqual(self.state_left(c2, w2, f'repo-{after}'), left)

        # Control: an order with the route before the install leaves a route with no hooks.
        c3, w3 = self.clone('control')
        info = os.stat(c3)
        route = checkout_store.NewRoute('eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee', P,
                                        self.seed_repository('repo-control'), c3, w3,
                                        info.st_dev, info.st_ino)
        base.catalogue_job(lambda conn: checkout_store.register_route_step(conn, route, ledger_order=0,
                                                                            now_ms=1))
        self.assert_control_fails(lambda: self.assertIn('hooks', self.state_left(c3, w3, 'repo-control')))

    def state_left(self, common, worktree, repository):
        left = set()
        listing = self.listing(Path(common) / 'hooks') or {}
        if set(hook_files.HOOK_NAMES) <= set(listing):
            left.add('hooks')
        if self.id_file(common) is not None:
            left.add('id')
        if repository in {name for _, name in self.repositories()}:
            left.add('repository')
        routes = [row for row in self.routes() if row[3] == worktree and row[7] is None]
        if routes:
            left.add('route')
            self.assertIsNone(routes[0][9])
        if [row for row in self.ledger_rows() if row[1] == worktree]:
            left.add('ledger_row')
        return left

    def test_register_idempotent(self):
        common, worktree = self.clone()
        first = self.register(common, worktree)
        hooks = self.listing(Path(common) / 'hooks')
        second = self.register(common, worktree)
        self.assertEqual((first.code, second.code), ('registered', 'already_registered'))
        self.assertEqual(second.status, 'ok')
        self.assertEqual(self.listing(Path(common) / 'hooks'), hooks)
        self.assertEqual(len(self.routes()), 1)
        self.assertEqual(len(self.ledger_rows()), 1)
        self.assertNotIn(('i', 'written'), step_list(second))
        # Control: a route step that ends the open route and inserts again leaves two routes.
        real_step = checkout_store.register_route_step

        def insert_again(conn, route, **keywords):
            conn.execute('UPDATE checkout_routes SET ended_at = 1, end_reason = ? WHERE dev = ? AND ino = ? '
                         'AND ended_at IS NULL', ('matched', route.dev, route.ino)).close()
            return real_step(conn, replace(route, checkout_id='eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee'), **keywords)
        with patch.object(checkout_store, 'register_route_step', insert_again):
            self.register(common, worktree)
        self.assert_control_fails(lambda: self.assertEqual(len(self.routes()), 1))

    def test_steps_closed_lists(self):
        common, worktree = self.clone()
        answers = [self.register(common, worktree), self.register(common, worktree)]
        other, other_tree = self.clone('other')
        self.admit_second()
        self.writer.open_project(Q)
        answers.append(self.register(common, worktree, project='second', repository='repo-b'))
        answers.append(self.register(other, other_tree, ctx=self.ctx(
            stand_in_hooks(install_hooks=lambda fd: plain('git_too_old', version='2.25.0')))))

        def check(answer):
            letters = [step for step, _ in step_list(answer)]
            self.assertEqual(letters, sorted(letters))
            self.assertEqual(len(letters), len(set(letters)))
            for step, outcome in step_list(answer):
                self.assertIn(outcome, REGISTRATION_OUTCOMES[step])
        for answer in answers:
            with self.subTest(code=answer.code):
                check(answer)
        self.assertEqual(step_list(answers[2]), [('a', 'verified'), ('b', 'locked'), ('c', 'keys_read')])
        self.assertEqual(step_list(answers[3])[-1], ('d', 'clear'))
        bad = replace(answers[2], steps=answers[2].steps + (checkout_acts.StepOutcome('e', 'installed'),))
        self.assertEqual(bad.code, 'checkout_registered_elsewhere')
        # Control: an answer with a step after its refusing step fails the step d shape.
        self.assert_control_fails(lambda: self.assertEqual(
            step_list(bad), [('a', 'verified'), ('b', 'locked'), ('c', 'keys_read')]))

    def test_status_by_steps(self):
        common, worktree = self.clone()
        ok = self.register(common, worktree)
        self.assertEqual(ok.status, 'ok')
        cases = {}
        c1, w1 = self.clone('owed')
        self.seed_repository('repo-owed')
        self.stop()
        cases['owed'] = self.register(c1, w1, repository='repo-owed')
        self.assertIn(('i', 'owed'), step_list(cases['owed']))
        self.restart()
        c2, w2 = self.clone('dirty')
        cases['not_clean'] = self.register(c2, w2, ctx=self.ctx(stand_in_hooks(
            inspect_hooks=lambda fd: plain('hooks_state', missing=('pre-push',), not_current=()))))
        for name, answer in cases.items():
            with self.subTest(case=name):
                self.assertEqual(answer.status, 'partial')
        superseded = self.superseded_answer()
        self.assertIn(('i', 'superseded'), step_list(superseded))
        self.assertEqual(superseded.status, 'partial')
        self.assertEqual(superseded.values['worktree_path'], str((self.base / 'moving').resolve()))

        # Control: a status that reads only step j answers ok for an owed step i.
        def status_from_j(answer):
            return 'ok' if ('j', 'clean') in step_list(answer) else 'partial'
        self.assert_control_fails(lambda: self.assertEqual(status_from_j(cases['owed']), 'partial'))


    def test_superseded_carries_route_path(self):
        answer, worktree = self.superseded_from_linked('')
        self.assertIn(('i', 'superseded'), step_list(answer))
        self.assertEqual(answer.values['worktree_path'], worktree)
        # Control: an act carrying the invocation's path names the linked worktree.
        mutant, mutant_worktree = self.superseded_from_linked('mutant-', invocation_path=True)
        self.assertIn(('i', 'superseded'), step_list(mutant))
        self.assert_control_fails(lambda: self.assertEqual(mutant.values['worktree_path'], mutant_worktree))

    def superseded_from_linked(self, prefix, *, invocation_path=False):
        common, worktree = self.clone(prefix + 'moving')
        base = self.ctx()
        calls = {'ledger': 0}

        def ledger_once(project, fn):
            calls['ledger'] += 1
            if calls['ledger'] == 2:
                raise RuntimeError('service died after step h')
            return base.ledger_job(project, fn)

        with self.assertRaises(RuntimeError):
            self.register(common, worktree, ctx=replace(base, ledger_job=ledger_once),
                          repository=prefix + 'repo-moved')
        moved = self.base / (prefix + 'moved-away')
        os.rename(worktree, moved)
        c_b, w_b = self.clone(prefix + 'moving')
        self.assertEqual(self.register(c_b, w_b, repository=prefix + 'repo-moved').status, 'ok')
        linked = self.base / (prefix + 'linked')
        self.git('worktree', 'add', '-q', str(linked), cwd=str(moved))
        invocation = str(linked.resolve())
        real = checkout_acts._owed_work

        def by_invocation(ctx, dev, ino):
            return {key: (outcome, invocation) for key, (outcome, _path) in real(ctx, dev, ino).items()}
        with patch.object(checkout_acts, '_owed_work', by_invocation if invocation_path else real):
            answer = self.register(str((moved / '.git').resolve()), invocation, repository=prefix + 'repo-moved')
        return answer, worktree


class IdentityTests(CheckoutActFixture):
    def test_copied_checkout_gets_new_id(self):
        common, worktree = self.clone('original')
        self.assertEqual(self.register(common, worktree).code, 'registered')
        original = self.id_file(common)
        copy = self.base / 'copy'
        shutil.copytree(worktree, copy, symlinks=True)
        answer = self.register(str((copy / '.git').resolve()), str(copy.resolve()))
        self.assertEqual(answer.code, 'registered')
        self.assertIn(('f', 'new'), step_list(answer))
        copied = self.id_file(str(copy / '.git'))
        self.assertNotEqual(copied, original)
        self.assertEqual([row[7] for row in self.routes()], [None, None])
        self.assertEqual({row[0] + '\n' for row in self.routes()}, {original, copied})
        # Control: a step f that keeps any well-formed id keeps the original's id in a second copy.
        second = self.base / 'copy-2'
        shutil.copytree(worktree, second, symlinks=True)
        kept = self.id_step_without_holder(str((second / '.git').resolve()), str(second.resolve()))
        self.assert_control_fails(lambda: self.assertNotEqual(kept, original))

    def id_step_without_holder(self, common, worktree):
        """Run the act with step f's holder read answering none; return the id step f chose."""
        chosen = []
        real = checkout_acts._keep_or_new_id

        def record(ctx, held):
            chosen.append(real(ctx, held))
            return chosen[-1]
        with patch.object(store_layout, 'checkout_route', return_value=None), \
                patch.object(checkout_acts, '_keep_or_new_id', record):
            try:
                self.register(common, worktree)
            except (checkout_acts.ActFault, sqlite3.IntegrityError):
                pass  # the kept id collides at step h; only step f's choice is read here
        self.assertEqual(chosen[0][1], 'kept')
        return chosen[0][0] + '\n'

    def test_ended_id_not_reused(self):
        common, worktree = self.clone()
        self.assertEqual(self.register(common, worktree).code, 'registered')
        old_id = self.id_file(common)
        info = os.stat(common)
        self.ctx().catalogue_job(lambda conn: checkout_store.unregister_route_step(
            conn, dev=info.st_dev, ino=info.st_ino, checkout_id=old_id.strip(), now_ms=9000))
        answer = self.register(common, worktree)
        self.assertEqual(answer.code, 'registered')
        self.assertIn(('f', 'new'), step_list(answer))
        self.assertNotEqual(self.id_file(common), old_id)
        ended = [row for row in self.routes() if row[0] + '\n' == old_id]
        self.assertEqual((ended[0][7], ended[0][8]), (9000, 'matched'))
        # Control: a step f that keeps an ended route's id keeps it.
        c2, w2 = self.clone('ended-2')
        self.assertEqual(self.register(c2, w2).code, 'registered')
        ended_id = self.id_file(c2)
        info = os.stat(c2)
        self.ctx().catalogue_job(lambda conn: checkout_store.unregister_route_step(
            conn, dev=info.st_dev, ino=info.st_ino, checkout_id=ended_id.strip(), now_ms=9001))
        kept = self.id_step_without_holder(c2, w2)
        self.assert_control_fails(lambda: self.assertNotEqual(kept, ended_id))

    def test_repository_id_agrees(self):
        def agrees(worktree, name):
            route = [row for row in self.routes() if row[3] == worktree][0]
            ids = {repository: identifier for identifier, repository in self.repositories()}
            self.assertEqual(route[2], ids[name])
            return route[2]

        new = self.clone('new-name')
        self.assertIn(('g', 'inserted'), step_list(self.register(*new, repository='fresh')))
        agrees(new[1], 'fresh')
        seeded = self.seed_repository('seeded')
        old = self.clone('old-name')
        self.assertIn(('g', 'found'), step_list(self.register(*old, repository='seeded')))
        self.assertEqual(agrees(old[1], 'seeded'), seeded)

        pair = [self.clone('twin-1'), self.clone('twin-2')]
        answers = []
        threads = [threading.Thread(target=lambda c=c: answers.append(self.register(*c, repository='twins')))
                   for c in pair]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertEqual(sorted(answer.code for answer in answers), ['registered', 'registered'])
        self.assertEqual(agrees(pair[0][1], 'twins'), agrees(pair[1][1], 'twins'))
        self.assertEqual([name for _, name in self.repositories()].count('twins'), 1)
        # Control: a route carrying another name's id disagrees with the ledger.
        real_ensure = checkout_acts._ensure_repository

        def wrong_id(ctx, project_id, repository):
            outcome, _repository_id, order = real_ensure(ctx, project_id, repository)
            return outcome, seeded, order
        mutant = self.clone('mutant-id')
        with patch.object(checkout_acts, '_ensure_repository', wrong_id):
            self.assertEqual(self.register(*mutant, repository='fresh-two').code, 'registered')
        self.assert_control_fails(lambda: agrees(mutant[1], 'fresh-two'))

        self.stop()
        known = self.clone('stopped-known')
        answer = self.register(*known, repository='seeded')
        self.assertIn(('g', 'read_readonly'), step_list(answer))
        self.assertEqual(agrees(known[1], 'seeded'), seeded)
        fresh = self.clone('stopped-new')
        hooks = self.listing(Path(fresh[0]) / 'hooks')
        refused = self.register(*fresh, repository='brand-new')
        self.assertEqual((refused.code, dict(refused.values)),
                         ('new_unservable', {'project': 'example', 'repository': 'brand-new'}))
        self.assertEqual(step_list(refused), [('a', 'verified'), ('b', 'locked'), ('c', 'keys_read')])
        self.assertEqual(self.listing(Path(fresh[0]) / 'hooks'), hooks)
        self.assertIsNone(self.id_file(fresh[0]))


class PrecheckTests(CheckoutActFixture):
    def test_precheck_repeated_under_lock(self):
        common, worktree = self.clone()
        self.admit_second()
        self.writer.open_project(Q)
        self.assertEqual(self.register(common, worktree, project='second', repository='repo-b').code,
                         'registered')
        hooks, routes, marker = self.listing(Path(common) / 'hooks'), self.routes(), self.id_file(common)
        answer = self.register(common, worktree, project='example', repository='repo-a')
        self.assertEqual((answer.status, answer.code), ('refused', 'checkout_registered_elsewhere'))
        self.assertEqual(dict(answer.values), {'other_project': 'second', 'other_repository': 'repo-b'})
        self.assertEqual((self.listing(Path(common) / 'hooks'), self.routes(), self.id_file(common)),
                         (hooks, routes, marker))
        self.assertEqual(self.repositories(), [])
        self.assertEqual(self.register(common, worktree, project='second', repository='repo-b').code,
                         'already_registered')

        # Control: an act relying only on step 2's read inserts A's repository before step h refuses.
        with patch.object(checkout_acts, '_register_precheck',
                          side_effect=lambda ctx, held, file_id, project, repository:
                          checkout_acts._Clear(P)):
            self.register(common, worktree, project='example', repository='repo-a')
        self.assert_control_fails(lambda: self.assertEqual(self.repositories(), []))

    def test_unmatched_route_refused(self):
        common, worktree = self.clone()
        self.assertEqual(self.register(common, worktree).code, 'registered')
        os.unlink(Path(common) / 'adt-checkout-id')
        before = self.routes()
        answer = self.register(common, worktree)
        self.assertEqual((answer.code, dict(answer.values)),
                         ('checkout_route_unmatched', {'project': 'example', 'repository': 'repo-a'}))
        self.assertEqual(self.routes(), before)

        # A reused inode under another clone: the open route names another project.
        self.admit_second()
        self.writer.open_project(Q)
        other, other_tree = self.clone('reused')
        info = os.stat(other)
        reuse = checkout_store.NewRoute('eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee', Q,
                                        self.seed_q_repository('gone-repo'), other, other_tree,
                                        info.st_dev, info.st_ino)
        self.assertEqual(self.ctx().catalogue_job(lambda conn: checkout_store.register_route_step(
            conn, reuse, ledger_order=0, now_ms=1)).state, 'committed')
        reused = self.register(other, other_tree)
        self.assertEqual(reused.code, 'checkout_registered_elsewhere')
        self.assertIsNone([row for row in self.routes() if row[0] == reuse.checkout_id][0][7])

        # After the operator's unregistration ends it as unmatched, registration completes.
        info = os.stat(common)
        ended = self.ctx().catalogue_job(lambda conn: checkout_store.unregister_route_step(
            conn, dev=info.st_dev, ino=info.st_ino, checkout_id=None, now_ms=9000))
        self.assertEqual(ended.value.end_reason, 'unmatched')
        self.assertEqual(self.register(common, worktree).code, 'registered')

        # Control: a job that ends a differing route ends a live clone's registration.
        self.ctx().catalogue_job(lambda conn: checkout_store.unregister_route_step(
            conn, dev=reuse.dev, ino=reuse.ino, checkout_id=None, now_ms=9001))
        self.assert_control_fails(lambda: self.assertIsNone(
            [row for row in self.routes() if row[0] == reuse.checkout_id][0][7]))

    def seed_q_repository(self, name):
        def insert(conn):
            return api_writer.JobOutcome(True, checkout_store.ensure_repository_step(
                conn, Q, name, now_ms=1).repository_id)
        path = str(store_layout.ledger_path(self.root, Q).absolute())
        return self.writer.submit(Q, writer_fixture.Job(insert, frozenset({path}))).value

    def test_precheck_missing_row_refused(self):
        common, worktree = self.clone()
        info = os.stat(common)
        route = checkout_store.NewRoute('cccccccc-cccc-4ccc-8ccc-cccccccccccc', P,
                                        'dddddddd-dddd-4ddd-8ddd-dddddddddddd', common, worktree,
                                        info.st_dev, info.st_ino)
        self.ctx().catalogue_job(lambda conn: checkout_store.register_route_step(
            conn, route, ledger_order=0, now_ms=1))
        jobs = []
        base = self.ctx(stand_in_hooks(install_hooks=lambda fd: jobs.append('install') or plain(
            'installed', written=(), chained=())))
        refused = checkout_acts.JobResult('refused', reason='project_not_served')
        ctx = replace(base, ledger_job=lambda *a: jobs.append('ledger') or refused,
                      catalogue_job=lambda *a: jobs.append('catalogue') or refused)
        hooks_before = self.listing(Path(common) / 'hooks')
        answer = self.register(common, worktree, ctx=ctx)
        self.assertEqual((answer.code, dict(answer.values)),
                         ('checkout_registered_elsewhere', {'project': 'example'}))
        self.assertEqual(step_list(answer), [('a', 'verified'), ('b', 'locked'), ('c', 'keys_read')])
        self.assertEqual(jobs, [])
        self.assertIsNone(self.id_file(common))
        self.assertEqual(self.listing(Path(common) / 'hooks'), hooks_before)

        # Control: a null name compared as different-but-clear proceeds past step d.
        with patch.object(checkout_acts, '_register_precheck', return_value=checkout_acts._Clear(P)):
            self.register(common, worktree, ctx=ctx)
        self.assert_control_fails(lambda: self.assertEqual(jobs, []))

    def test_step_d_variants_on_the_wire(self):
        self.admit_second()
        self.writer.open_project(Q)
        terminal = self.terminal(stand_in_hooks())
        read_name, unread, missing = self.clone('read'), self.clone('unread'), self.clone('missing')
        self.assertEqual(self.register(*read_name, project='second', repository='repo-b').code, 'registered')
        self.assertEqual(self.register(*unread, project='second', repository='repo-c').code, 'registered')
        info = os.stat(missing[0])
        orphan = checkout_store.NewRoute('cccccccc-cccc-4ccc-8ccc-cccccccccccc', Q,
                                         'dddddddd-dddd-4ddd-8ddd-dddddddddddd', missing[0], missing[1],
                                         info.st_dev, info.st_ino)
        self.ctx().catalogue_job(lambda conn: checkout_store.register_route_step(
            conn, orphan, ledger_order=0, now_ms=1))
        read_declared = self.writer.read_declared

        def refuse_q_for_unread(declared, fn):
            if Q in declared.ledgers and refuse_q_for_unread.on:
                raise api_writer.WriterUnavailable('project_not_served')
            return read_declared(declared, fn)
        refuse_q_for_unread.on = False

        expected = {
            'read': {'other_project': 'second', 'other_repository': 'repo-b'},
            'unread': {'other_project': 'second'},
            'missing': {'project': 'second'},
        }
        for label, (common, worktree) in (('read', read_name), ('unread', unread), ('missing', missing)):
            with self.subTest(case=label), patch.object(self.writer, 'read_declared',
                                                         side_effect=refuse_q_for_unread):
                refuse_q_for_unread.on = label == 'unread'
                result = terminal('checkout_register', self.args(common, worktree))
                self.assertEqual(result['code'], 'checkout_registered_elsewhere')
                self.assertEqual(result['values'], expected[label])
        # Control: an act writing both names, with an empty repository for the missing row.
        with patch.object(checkout_acts, '_elsewhere_values', lambda project_name, name: {
                'other_project': project_name, 'other_repository': name.name or ''}):
            mutant = terminal('checkout_register', self.args(*missing))
        self.assert_control_fails(lambda: self.assertEqual(mutant['values'], expected['missing']))

    def test_register_folder_gone_at_step_b(self):
        common, worktree = self.clone()
        gone = self.base / 'gone.git'
        os.rename(common, gone)
        answer = self.register(common, worktree)
        self.assertEqual((answer.status, answer.code, dict(answer.values)),
                         ('refused', 'not_a_checkout', {'path': worktree}))
        self.assertEqual(step_list(answer), [('a', 'verified')])
        self.assertEqual((self.routes(), self.repositories()), ([], []))
        locked = self.base / 'locked'
        locked.mkdir()
        inner = locked / 'clone.git'
        inner.mkdir()
        locked.chmod(0)
        self.addCleanup(locked.chmod, 0o700)
        # Control: an act answering the unregister form's checkout_folder_missing at registration.
        with patch.object(checkout_acts, '_register_step_b', lambda failure, path: failure):
            mutant = self.register(common, worktree)
        self.assert_control_fails(lambda: self.assertEqual(mutant.code, 'not_a_checkout'))

    def test_register_folder_unreadable_at_step_b(self):
        common, worktree = self.clone()
        locked = self.base / 'locked'
        locked.mkdir()
        inner = locked / 'clone.git'
        inner.mkdir()
        locked.chmod(0)
        self.addCleanup(locked.chmod, 0o700)
        answer = self.register(str(inner), worktree)
        self.assertEqual((answer.status, answer.code, step_list(answer)),
                         ('refused', 'checkout_folder_unreadable', [('a', 'verified')]))
        self.assertEqual(dict(answer.values), {'git_common_dir': str(inner), 'error_name': 'EACCES',
                                               'error_message': 'Permission denied'})
        self.assertEqual((self.routes(), self.repositories()), ([], []))
        locked.chmod(0o700)
        with checkout_lock.hold(str(inner), timeout_ns=100_000_000):
            pass
        # Control: erratum 5's withdrawn branch, a handler fault for any other open failure.
        def fault(failure, path):
            raise checkout_acts.ActFault(failure[0])
        locked.chmod(0)
        with patch.object(checkout_acts, '_register_step_b', fault):
            mutant = checkout_acts.bind_act(checkout_acts.register_act, self.ctx())(TERMINAL, self.args(str(inner), worktree))
        locked.chmod(0o700)
        self.assert_control_fails(lambda: self.assertEqual(mutant, checkout_acts.answer_mapping(answer)))

    def owed_with(self, outcome, *, job='ledger', tag=''):
        """Register with the step i job of one kind answering the writer outcome given."""
        common, worktree = self.clone(f'owed-{job}-{outcome.fault}{tag}')
        base = self.ctx(stand_in_hooks())
        calls = {'ledger': 0}

        def ledger(project, fn):
            calls['ledger'] += 1
            if job == 'ledger' and calls['ledger'] > 1:
                return checkout_acts.job_result(outcome)
            return base.ledger_job(project, fn)

        def catalogue(fn):
            if job == 'acknowledgement' and calls['ledger'] > 1:
                return checkout_acts.job_result(outcome)
            return base.catalogue_job(fn)

        answer = self.register(common, worktree, ctx=replace(base, ledger_job=ledger, catalogue_job=catalogue))
        return answer, [row for row in self.routes() if row[3] == worktree]

    def test_owed_work_stop_unwritten_is_owed(self):
        stopped = api_writer.JobOutcome(False, None, False, 'stop_unwritten')
        self.assertEqual(checkout_acts.job_result(stopped), checkout_acts.JobResult('refused', reason='stopped'))
        for job in ('ledger', 'acknowledgement'):
            with self.subTest(job=job):
                answer, (route,) = self.owed_with(stopped, job=job)
                self.assertEqual((answer.status, answer.code), ('partial', 'registered'))
                self.assertIn(('i', 'owed'), step_list(answer))
                self.assertIsNone(route[9])
        # Control: the old reading, stop_unwritten as a rollback that raises ActFault, answers no owed step.
        real = checkout_acts.job_result

        def old_reading(outcome):
            if outcome.fault == 'stop_unwritten':
                raise checkout_acts.ActFault('ledger_job_rolled_back')
            return real(outcome)
        with patch.object(checkout_acts, 'job_result', old_reading):
            self.assert_control_fails(lambda: self.assertIn(('i', 'owed'), step_list(
                self.mutant_answer(lambda: self.owed_with(stopped, tag='-mutant')[0]))))

    def mutant_answer(self, run):
        try:
            return run()
        except checkout_acts.ActFault:
            return checkout_acts.ActAnswer('refused', 'handler_fault', ())

    def test_owed_work_rolled_back_is_owed(self):
        rolled = api_writer.JobOutcome(False, None, False, None)
        for job in ('ledger', 'acknowledgement'):
            with self.subTest(job=job):
                answer, (route,) = self.owed_with(rolled, job=job)
                self.assertEqual((answer.status, answer.code), ('partial', 'registered'))
                self.assertIn(('i', 'owed'), step_list(answer))
                self.assertIsNone(route[9])
        unknown = api_writer.JobOutcome(False, None, True, None)
        with self.assertRaises(checkout_acts.ActFault):
            self.owed_with(unknown)
        # Control: an act that reads the rolled-back job as written reports i written.
        real = checkout_acts.job_result

        def as_written(outcome):
            if not outcome.commit and outcome.fault is None and outcome.value is None:
                return checkout_acts.JobResult('committed', 'written')
            return real(outcome)
        with patch.object(checkout_acts, 'job_result', as_written):
            mutant, _ = self.owed_with(rolled, tag='-mutant')
        self.assert_control_fails(lambda: self.assertIn(('i', 'owed'), step_list(mutant)))

    def test_id_file_errors(self):
        # Step c: the id file exists and cannot be read.
        common, worktree = self.clone('unreadable-id')
        id_path = Path(common) / 'adt-checkout-id'
        id_path.write_text('aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa\n')
        id_path.chmod(0)
        self.addCleanup(id_path.chmod, 0o644)
        hooks = self.listing(Path(common) / 'hooks')
        early = self.register(common, worktree)
        self.assertEqual((early.status, early.code, step_list(early)),
                         ('refused', 'checkout_id_file_unreadable',
                          [('a', 'verified'), ('b', 'locked'), ('c', 'keys_read')]))
        self.assertEqual(dict(early.values), {'git_common_dir': common, 'error_name': 'EACCES',
                                              'error_message': 'Permission denied'})
        self.assertEqual((self.listing(Path(common) / 'hooks'), self.routes()), (hooks, []))
        # Step f: the id file cannot be written, after step e installed the hooks.
        c2, w2 = self.clone('unwritable-id')
        Path(c2).chmod(0o555)
        self.addCleanup(Path(c2).chmod, 0o755)
        late = self.register(c2, w2)
        Path(c2).chmod(0o755)
        self.assertEqual((late.status, late.code), ('refused', 'checkout_id_file_unreadable'))
        self.assertEqual(step_list(late)[-2:], [('d', 'clear'), ('e', 'installed')])
        self.assertEqual(dict(late.values)['error_name'], 'EACCES')
        self.assertEqual([row for row in self.routes() if row[3] == w2], [])
        # A folder at the id path reads as no id; step f's write over it then fails, a late answer.
        c3, w3 = self.clone('folder-id')
        (Path(c3) / 'adt-checkout-id').mkdir()
        folder = self.register(c3, w3)
        self.assertEqual((folder.code, step_list(folder)[-1]), ('checkout_id_file_unreadable', ('e', 'installed')))
        # Control: an act letting the error escape answers handler_fault.
        with patch.object(checkout_acts, '_read_id', side_effect=checkout_acts.ActFault('escaped')):
            mutant = checkout_acts.bind_act(checkout_acts.register_act, self.ctx())(TERMINAL, self.args(common, worktree))
        self.assertEqual(mutant, HANDLER_FAULT)
        self.assert_control_fails(lambda: self.assertEqual(mutant, checkout_acts.answer_mapping(early)))

    def test_lock_failed(self):
        common, worktree = self.clone()
        real_flock = fcntl.flock

        raised = []

        def failing_flock(fd, operation):
            try:
                real_flock(fd, 0)  # the real call, with an operation flock refuses; the error is fcntl's own
            except OSError as error:
                raised.append(error)
                raise
        failing = SimpleNamespace(flock=failing_flock, LOCK_EX=fcntl.LOCK_EX, LOCK_NB=fcntl.LOCK_NB, LOCK_UN=fcntl.LOCK_UN)
        before = open_fds()
        with patch.object(checkout_lock, 'fcntl', failing):
            answer = self.register(common, worktree)
        self.assertEqual(open_fds(), before)
        self.assertEqual((answer.status, answer.code, step_list(answer)),
                         ('refused', 'checkout_lock_failed', [('a', 'verified')]))
        self.assertIsNone(raised[0].filename)
        self.assertEqual(dict(answer.values), {'git_common_dir': common,
                                               'error_name': errno.errorcode[raised[0].errno],
                                               'error_message': os.strerror(raised[0].errno)})
        self.assertIs(fcntl.flock, real_flock)
        # Control: the open-failure answer, as before erratum 9, names the folder unreadable.
        with patch.object(checkout_acts, '_folder_refusal', lambda error, path: (
                'checkout_folder_unreadable', checkout_acts._error_values(error, path))), \
                patch.object(checkout_lock, 'fcntl', failing):
            mutant = self.register(common, worktree)
        self.assert_control_fails(lambda: self.assertEqual(mutant.code, 'checkout_lock_failed'))

    def test_refused_catalogue_read(self):
        common, worktree = self.clone()
        base = self.ctx(stand_in_hooks())

        def refused(fn):
            raise api_writer.WriterUnavailable('catalogue_unavailable')

        answer = self.register(common, worktree, ctx=replace(base, catalogue_read=refused))
        self.assertEqual((answer.code, step_list(answer)),
                         ('runtime_not_ready', [('a', 'verified'), ('b', 'locked'), ('c', 'keys_read')]))
        reads = {'n': 0}

        def refused_after_d(fn):
            reads['n'] += 1
            if reads['n'] > 1:
                raise api_writer.WriterUnavailable('catalogue_unavailable')
            return base.catalogue_read(fn)

        late = self.register(common, worktree, ctx=replace(base, catalogue_read=refused_after_d))
        self.assertEqual((late.status, late.code), ('partial', 'registered'))
        self.assertIn(('i', 'owed'), step_list(late))
        self.assertIsNone(self.routes()[0][9])
        with self.assertRaises(api_writer.NestedWriterJob):
            self.register(common, worktree, ctx=replace(
                base, catalogue_read=lambda fn: (_ for _ in ()).throw(api_writer.NestedWriterJob())))
        # Control: an act that lets the refusal escape raises instead of answering.
        with patch.object(checkout_acts, 'is_refused_read', return_value=False):
            with self.assertRaises(api_writer.WriterUnavailable):
                self.register(common, worktree, ctx=replace(base, catalogue_read=refused))

    def test_refused_known_name_read_stops_at_g(self):
        common, worktree = self.clone()
        self.seed_repository('known-repo')
        self.stop()
        base = self.ctx()
        reads = {'n': 0}

        def read_ledger(project, fn):
            reads['n'] += 1
            if reads['n'] >= 2:
                raise api_writer.WriterUnavailable('project_not_served')
            return base.read_ledger(project, fn)

        answer = self.register(common, worktree, ctx=replace(base, read_ledger=read_ledger),
                               repository='known-repo')
        self.assertEqual((answer.status, answer.code), ('refused', 'runtime_not_ready'))
        self.assertEqual(step_list(answer)[-2:], [('e', 'installed'), ('f', 'new')])
        self.assertEqual(self.routes(), [])
        # Control: reading the refusal as a new name answers the stopped-project refusal.
        with patch.object(checkout_acts, 'is_refused_read', return_value=False):
            with self.assertRaises(api_writer.WriterUnavailable):
                self.register(common, worktree, ctx=replace(base, read_ledger=read_ledger),
                              repository='known-repo')


class TerminalDispatchTests(CheckoutActFixture):
    def test_register_through_terminal_dispatch(self):
        missing_stub = stand_in_hooks(inspect_hooks=lambda fd: plain(
            'hooks_state', missing=('pre-push',), not_current=()))
        terminal = self.terminal(stand_in_hooks())
        common, worktree = self.clone()
        success = terminal('checkout_register', self.args(common, worktree))
        self.assertEqual(success, {
            'status': 'ok', 'code': 'registered',
            'values': {'project': 'example', 'repository': 'repo-a'},
            'steps': [{'step': 'a', 'outcome': 'verified'}, {'step': 'b', 'outcome': 'locked'},
                      {'step': 'c', 'outcome': 'keys_read'}, {'step': 'd', 'outcome': 'clear'},
                      {'step': 'e', 'outcome': 'installed'}, {'step': 'f', 'outcome': 'new'},
                      {'step': 'g', 'outcome': 'inserted'}, {'step': 'h', 'outcome': 'registered'},
                      {'step': 'i', 'outcome': 'written'}, {'step': 'j', 'outcome': 'clean'}],
            'hooks': None, 'remedy': None})
        self.admit_second()
        self.writer.open_project(Q)
        refusal = terminal('checkout_register', self.args(common, worktree, project='second',
                                                           repository='repo-b'))
        self.assertEqual(refusal, {
            'status': 'refused', 'code': 'checkout_registered_elsewhere',
            'values': {'other_project': 'example', 'other_repository': 'repo-a'},
            'steps': [{'step': 'a', 'outcome': 'verified'}, {'step': 'b', 'outcome': 'locked'},
                      {'step': 'c', 'outcome': 'keys_read'}],
            'hooks': None, 'remedy': None})
        other, other_tree = self.clone('partial')
        partial = self.terminal(missing_stub)('checkout_register', self.args(other, other_tree))
        self.assertEqual(partial, {
            'status': 'partial', 'code': 'registered',
            'values': {'project': 'example', 'repository': 'repo-a'},
            'steps': [{'step': 'a', 'outcome': 'verified'}, {'step': 'b', 'outcome': 'locked'},
                      {'step': 'c', 'outcome': 'keys_read'}, {'step': 'd', 'outcome': 'clear'},
                      {'step': 'e', 'outcome': 'installed'}, {'step': 'f', 'outcome': 'new'},
                      {'step': 'g', 'outcome': 'found'}, {'step': 'h', 'outcome': 'registered'},
                      {'step': 'i', 'outcome': 'written'}, {'step': 'j', 'outcome': 'not_clean'}],
            'hooks': {'result': 'hooks_state', 'done': [], 'remaining': [], 'error': None,
                      'missing': ['pre-push'], 'not_current': []},
            'remedy': None})
        self.assertEqual(terminal('checkout_unregister', self.args(other, other_tree)),
                         ComponentRefusal('E_TERMINAL_INVALID', 'purpose_unhandled'))
        # Control: a handler registered without a bound context fails at dispatch.
        broken = checkout_acts.bind_act(checkout_acts.register_act, None)
        with self.assertRaises(AttributeError):
            broken(TERMINAL, self.args(other, other_tree))

    def test_register_repository_name(self):
        common, worktree = self.clone()
        terminal = self.terminal(stand_in_hooks())
        bad = ['Repo', 'a b', 'a.b', 'a/b', 'a@b', 'a:b', '-ab', '', 'a' * 33]
        before = (self.routes(), self.repositories(), self.id_file(common),
                  self.listing(Path(common) / 'hooks'))
        opened = []
        real_hold = checkout_lock.hold
        with patch.object(checkout_lock, 'hold', side_effect=lambda *a, **k: opened.append(a) or real_hold(*a, **k)):
            for name in bad:
                with self.subTest(name=name):
                    result = terminal('checkout_register', self.args(common, worktree, repository=name))
                    self.assertEqual((result['status'], result['code'], result['values']),
                                     ('refused', 'repository_name_invalid', {'name': name}))
                    self.assertEqual(result['steps'], [{'step': 'a', 'outcome': 'verified'}])
            self.assertEqual(opened, [])
            frank = checkout_acts.register_act(OperatorPrincipal('frank_panel'),
                                               self.args(common, worktree, repository='Repo'),
                                               ctx=self.ctx(stand_in_hooks()))
            self.assertEqual(frank, ComponentRefusal('E_API_AUTH', 'not_operator'))
            self.assertEqual(opened, [])
        self.assertEqual((self.routes(), self.repositories(), self.id_file(common),
                          self.listing(Path(common) / 'hooks')), before)
        good = terminal('checkout_register', self.args(common, worktree, repository='a' * 32))
        self.assertEqual(good['code'], 'registered')
        # Control: an act that trusts the command's check goes past step b with the bad name.
        other, other_tree = self.clone('trusting')
        with patch.object(checkout_acts.addresses, 'validate_name'):
            trusted = terminal('checkout_register', self.args(other, other_tree, repository='Repo'))
        self.assert_control_fails(lambda: self.assertEqual(trusted['steps'], [{'step': 'a', 'outcome': 'verified'}]))

    def test_results_read_by_kind(self):
        common, worktree = self.clone()
        for kind, fields, code in (
                ('hooks_dir_elsewhere', dict(git_dir='.', scope='global', value='/elsewhere'), 'hooks_dir_elsewhere'),
                ('hooks_not_a_folder', dict(what='link', target='/e'), 'hooks_not_a_folder'),
                ('local_hook_conflict', dict(name='pre-push', files=('pre-push', 'pre-push.adt-local')),
                 'local_hook_conflict'),
                ('hooks_unreadable', dict(message='fatal: bad config'), 'hooks_unreadable'),
                ('git_too_old', dict(version='2.25.0'), 'git_too_old')):
            with self.subTest(kind=kind):
                answer = self.register(common, worktree, ctx=self.ctx(stand_in_hooks(
                    install_hooks=lambda fd, kind=kind, fields=fields: plain(kind, **fields))))
                self.assertEqual((answer.status, answer.code), ('refused', code))
        handler = checkout_acts.bind_act(checkout_acts.register_act, self.ctx(stand_in_hooks(
            install_hooks=lambda fd: plain('installed_somewhere', written=(), chained=()))))
        self.assertEqual(handler(TERMINAL, self.args(common, worktree)), HANDLER_FAULT)
        handler = checkout_acts.bind_act(checkout_acts.register_act, self.ctx(stand_in_hooks(
            inspect_hooks=lambda fd: plain('hooks_fine'))))
        self.assertEqual(handler(TERMINAL, self.args(common, worktree)), HANDLER_FAULT)
        fresh, fresh_tree = self.clone('fresh')
        ok = self.register(fresh, fresh_tree, ctx=self.ctx(stand_in_hooks()))
        self.assertEqual(ok.code, 'registered')
        # Control: a branch by isinstance on Adapter's class does not see the plain objects.
        self.assert_control_fails(lambda: self.assertIsInstance(
            plain('installed', written=(), chained=()), hook_files.Installed))
        self.assertEqual(dict(checkout_acts.HANDLED_KINDS), dict(hook_files.RESULT_KINDS))


class AfterCheckTests(CheckoutActFixture):
    def test_after_check_reads_after_jobs(self):
        common, worktree = self.clone()
        base = self.ctx()
        hooks = Path(common) / 'hooks'

        def tamper_at_g(project, fn):
            if not tamper_at_g.done:
                tamper_at_g.done = True
                (hooks / 'pre-push').unlink()
                text = (hooks / 'reference-transaction').read_bytes()
                old = text.replace(b'# adt-kit-hook 1\n', b'# adt-kit-hook 0\n')
                (hooks / 'reference-transaction').write_bytes(old)
            return base.ledger_job(project, fn)
        tamper_at_g.done = False

        answer = self.register(common, worktree, ctx=replace(base, ledger_job=tamper_at_g))
        self.assertEqual((answer.status, answer.code), ('partial', 'registered'))
        self.assertEqual(step_list(answer)[-1], ('j', 'not_clean'))
        self.assertEqual((answer.hooks['missing'], answer.hooks['not_current']),
                         (['pre-push'], ['reference-transaction']))
        self.assertIsNone(self.routes()[0][7])
        # Control: an after-check reusing step e's clean result answers clean.
        c2, w2 = self.clone('reused')
        hooks = Path(c2) / 'hooks'
        tamper_at_g.done = False
        mutant = self.register(c2, w2, ctx=replace(base, ledger_job=tamper_at_g,
                                                   inspect_hooks=lambda fd: clean_state()))
        self.assert_control_fails(lambda: self.assertEqual(mutant.status, 'partial'))

    def test_after_check_reports_missing_hooks(self):
        common, worktree = self.clone()
        answer = self.register(common, worktree, ctx=self.ctx(stand_in_hooks(
            inspect_hooks=lambda fd: plain('hooks_state', missing=('pre-push', 'reference-transaction'),
                                           not_current=()))))
        self.assertEqual(answer.hooks['missing'], ['pre-push', 'reference-transaction'])
        self.assertEqual(answer.status, 'partial')
        # Control: an after-check that never reads the folder answers nothing missing.
        c2, w2 = self.clone('unread')
        mutant = self.register(c2, w2, ctx=self.ctx(stand_in_hooks()))
        self.assert_control_fails(lambda: self.assertEqual(mutant.status, 'partial'))

    def test_after_check_words_by_result(self):
        results = {
            'hooks_dir_elsewhere': plain('hooks_dir_elsewhere', git_dir='.', scope='local', value='.husky'),
            'hooks_not_a_folder': plain('hooks_not_a_folder', what='file', target=None),
            'hooks_unreadable': plain('hooks_unreadable', message='fatal'),
            'git_too_old': plain('git_too_old', version='2.25.0'),
            'not_clean': plain('hooks_state', missing=('pre-push',), not_current=()),
        }
        served = {}
        for index, (label, result) in enumerate(results.items()):
            common, worktree = self.clone(f'served-{index}')
            served[label] = self.register(common, worktree, repository='repo-a', ctx=self.ctx(
                stand_in_hooks(inspect_hooks=lambda fd, result=result: result)))
            with self.subTest(case='served', result=label):
                self.assertEqual(served[label].status, 'partial')
                self.assertEqual(step_list(served[label])[-2:], [('i', 'written'), ('j', label)])
        stopped = {}
        self.stop()
        for index, (label, result) in enumerate(results.items()):
            common, worktree = self.clone(f'stopped-{index}')
            stopped[label] = self.register(common, worktree, repository='repo-a', ctx=self.ctx(
                stand_in_hooks(inspect_hooks=lambda fd, result=result: result)))
            with self.subTest(case='stopped', result=label):
                self.assertEqual(step_list(stopped[label])[-4:],
                                 [('g', 'read_readonly'), ('h', 'registered'), ('i', 'owed'), ('j', label)])
                self.assertIsNone(self.routes()[-1][9])
        # Control: a fixed "nothing owed" step i drops the stopped case's owed ledger work.
        c, w = self.clone('stopped-mutant')
        with patch.object(checkout_acts, '_owed_work', return_value={}):
            mutant = self.register(c, w, repository='repo-a', ctx=self.ctx(
                stand_in_hooks(inspect_hooks=lambda fd: results['not_clean'])))
        self.assert_control_fails(lambda: self.assertEqual(
            step_list(mutant)[-4:], [('g', 'read_readonly'), ('h', 'registered'), ('i', 'owed'), ('j', 'not_clean')]))
        self.restart()
        superseded = self.superseded_answer()
        self.assertIn(('i', 'superseded'), step_list(superseded))
        self.assertEqual(superseded.status, 'partial')


class HookFilesTests(CheckoutActFixture):
    def test_refused_install_writes_nothing(self):
        cases = {}
        c, w = self.clone('elsewhere')
        self.git('config', 'core.hooksPath', str(self.base / 'external'), cwd=w)
        cases['hooks_dir_elsewhere'] = (c, w)
        c, w = self.clone('linked')
        target = self.base / 'link-target'
        target.mkdir()
        shutil.rmtree(Path(c) / 'hooks')
        os.symlink(target, Path(c) / 'hooks')
        cases['hooks_not_a_folder'] = (c, w)
        c, w = self.clone('conflict')
        (Path(c) / 'hooks' / 'pre-push').write_text('#!/bin/sh\necho own\n')
        (Path(c) / 'hooks' / 'pre-push.adt-local').write_text('#!/bin/sh\necho saved\n')
        cases['local_hook_conflict'] = (c, w)
        c, w = self.clone('absent')
        shutil.rmtree(Path(c) / 'hooks')
        self.git('config', 'core.hooksPath', '.husky', cwd=w)
        cases['absent'] = (c, w)
        for label, (common, worktree) in cases.items():
            with self.subTest(case=label):
                before = self.listing(Path(common) / 'hooks')
                answer = self.register(common, worktree)
                self.assertEqual(answer.status, 'refused')
                self.assertEqual(self.listing(Path(common) / 'hooks'), before)
                self.assertIsNone(self.id_file(common))
        self.assertEqual((self.routes(), self.repositories()), ([], []))
        self.assertIsNone(self.listing(Path(cases['absent'][0]) / 'hooks'))
        # Control: an install that makes the folder before it refuses leaves a folder behind.
        c, w = self.clone('absent-mutant')
        shutil.rmtree(Path(c) / 'hooks')

        def mkdir_then_refuse(fd):
            os.mkdir('hooks', dir_fd=fd)
            return plain('hooks_dir_elsewhere', git_dir='.', scope='local', value='.husky')
        self.register(c, w, ctx=self.ctx(stand_in_hooks(install_hooks=mkdir_then_refuse)))
        self.assert_control_fails(lambda: self.assertIsNone(self.listing(Path(c) / 'hooks')))

    def test_hooks_link_refused(self):
        common, worktree = self.clone()
        target = self.base / 'e'
        target.mkdir()
        (target / 'pre-push').write_text('#!/bin/sh\n# adt-kit-hook 1\n')
        (target / 'pre-push.adt-local').write_text('mine\n')
        before = self.listing(target)
        shutil.rmtree(Path(common) / 'hooks')
        os.symlink(target, Path(common) / 'hooks')
        answer = self.register(common, worktree)
        self.assertEqual((answer.code, dict(answer.values)),
                         ('hooks_not_a_folder', {'path': str(Path(common) / 'hooks'), 'target': str(target)}))
        self.assertEqual(self.listing(target), before)
        self.assertEqual(self.routes(), [])
        # Control: r9's following open writes E's stubs and registers.
        c2, w2 = self.clone('link-mutant')
        shutil.rmtree(Path(c2) / 'hooks')
        os.symlink(target, Path(c2) / 'hooks')

        def follow(fd):
            (Path(c2) / 'hooks' / 'reference-transaction').write_bytes(hook_files.stub_text('reference-transaction'))
            return plain('installed', written=(), chained=())
        self.register(c2, w2, ctx=self.ctx(stand_in_hooks(install_hooks=follow)))
        self.assert_control_fails(lambda: self.assertEqual(self.listing(target), before))

    def test_hook_writes_follow_the_descriptor(self):
        common, worktree = self.clone()
        moved = self.base / 'renamed'
        base = self.ctx()

        def rename_then_install(fd):
            os.rename(worktree, moved)
            return hook_files.install_hooks(fd)

        answer = self.register(common, worktree, ctx=replace(base, install_hooks=rename_then_install))
        self.assertEqual(answer.code, 'registered')
        stubs = set(self.listing(moved / '.git' / 'hooks'))
        self.assertTrue(set(hook_files.HOOK_NAMES) <= stubs)
        self.assertFalse(Path(worktree).exists())
        # Control: a function writing by joined path writes at the old path.
        c2, w2 = self.clone('joined')

        def by_path(fd):
            os.rename(w2, self.base / 'joined-renamed')
            Path(w2, '.git', 'hooks').mkdir(parents=True)
            Path(w2, '.git', 'hooks', 'pre-push').write_bytes(hook_files.stub_text('pre-push'))
            return plain('installed', written=(), chained=())
        self.register(c2, w2, ctx=replace(base, install_hooks=by_path))
        self.assert_control_fails(lambda: self.assertFalse(Path(w2).exists()))

    def test_replaced_clone_hooks_untouched(self):
        common, worktree = self.clone('d')
        self.assertEqual(self.register(common, worktree).code, 'registered')
        moved = self.base / 'd-moved'
        e2 = self.base / 'e2'
        base = self.ctx()
        snapshot = {}

        def swap_then_install(fd):
            os.rename(worktree, moved)
            self.git('init', '-q', worktree)
            e2.mkdir()
            (e2 / 'mine').write_text('keep\n')
            self.git('config', 'core.hooksPath', str(e2), cwd=worktree)
            snapshot.update(e2=self.listing(e2), d2=self.listing(Path(worktree, '.git', 'hooks')),
                            config=Path(worktree, '.git', 'config').read_bytes())
            return hook_files.install_hooks(fd)

        answer = self.register(common, worktree, ctx=replace(base, install_hooks=swap_then_install))
        self.assertEqual(answer.code, 'already_registered')
        self.assertTrue(set(hook_files.HOOK_NAMES) <= set(self.listing(moved / '.git' / 'hooks')))
        self.assertEqual(self.listing(e2), snapshot['e2'])
        self.assertEqual(self.listing(Path(worktree, '.git', 'hooks')), snapshot['d2'])
        self.assertEqual(Path(worktree, '.git', 'config').read_bytes(), snapshot['config'])
        # Control: a decision by `git -C <path>` selects E2 and writes there.
        c3, w3 = self.clone('d-mutant')
        self.assertEqual(self.register(c3, w3).code, 'registered')
        e3 = self.base / 'e3'

        def by_path(fd):
            os.rename(w3, self.base / 'd-mutant-moved')
            self.git('init', '-q', w3)
            e3.mkdir()
            (e3 / 'mine').write_text('keep\n')
            self.git('config', 'core.hooksPath', str(e3), cwd=w3)
            snapshot['e3'] = self.listing(e3)
            (e3 / 'pre-push').write_bytes(hook_files.stub_text('pre-push'))
            return plain('installed', written=(), chained=())
        self.register(c3, w3, ctx=replace(base, install_hooks=by_path))
        self.assert_control_fails(lambda: self.assertEqual(self.listing(e3), snapshot['e3']))

    def test_act_reads_keys_from_held_descriptor(self):
        common, worktree = self.clone()
        locked = os.stat(common)
        base = self.ctx()

        def replace_path(fd):
            os.rename(worktree, self.base / 'locked-clone')
            self.git('init', '-q', worktree)
            return hook_files.install_hooks(fd)

        answer = self.register(common, worktree, ctx=replace(base, install_hooks=replace_path))
        self.assertEqual(answer.code, 'registered')
        route = self.routes()[0]
        self.assertEqual((route[4], route[5]), (locked.st_dev, locked.st_ino))
        replaced = os.stat(common)
        self.assertNotEqual((replaced.st_dev, replaced.st_ino), (locked.st_dev, locked.st_ino))
        self.assertEqual(checkout_acts.register_act(TERMINAL, self.args(common, worktree) | {'dev': '1'},
                                                    ctx=base), ComponentRefusal('E_API_PROTOCOL', 'invalid_args'))
        # Control: keys read by os.stat of the path after the lock name the other clone.
        c2, w2 = self.clone('stat-keys')
        locked2 = os.stat(c2)
        real_step = checkout_store.register_route_step

        def by_stat(conn, route, **keywords):
            info = os.stat(route.git_common_dir)
            return real_step(conn, replace(route, dev=info.st_dev, ino=info.st_ino), **keywords)

        def swap(fd):
            os.rename(w2, self.base / 'stat-keys-locked')
            self.git('init', '-q', w2)
            return hook_files.install_hooks(fd)
        with patch.object(checkout_store, 'register_route_step', by_stat):
            self.register(c2, w2, ctx=replace(base, install_hooks=swap))
        mutant = [row for row in self.routes() if row[3] == w2][0]
        self.assert_control_fails(lambda: self.assertEqual((mutant[4], mutant[5]),
                                                           (locked2.st_dev, locked2.st_ino)))

    def test_descriptors_closed_on_every_path(self):
        cases = {
            'success': {},
            'busy': {},
            'missing': {},
            'install_refused': dict(install_hooks=lambda fd: plain('git_too_old', version='2.0')),
            'install_raises': dict(install_hooks=lambda fd: (_ for _ in ()).throw(RuntimeError('x'))),
            'inspect_raises': dict(inspect_hooks=lambda fd: (_ for _ in ()).throw(RuntimeError('x'))),
        }
        warm, warm_tree = self.clone('warm-up')
        self.register(warm, warm_tree, ctx=self.ctx(stand_in_hooks()))
        for index, (label, overrides) in enumerate(cases.items()):
            with self.subTest(case=label):
                common, worktree = self.clone(f'fd-{index}')
                if label == 'missing':
                    common = str(self.base / 'no-such-folder')
                holder = checkout_lock.hold(common) if label == 'busy' else None
                ctx = self.ctx(stand_in_hooks(**overrides), monotonic_ns=itertools.count(0, 20_000_000_000).__next__)
                before = open_fds()
                try:
                    self.register(common, worktree, ctx=ctx)
                except RuntimeError:
                    pass
                finally:
                    after = open_fds()
                    if holder is not None:
                        holder.__exit__(None, None, None)
                self.assertEqual(after, before)


class ConcurrencyTests(CheckoutActFixture):
    def test_two_acts_one_directory_serialize(self):
        common, worktree = self.clone()
        entered, release = threading.Event(), threading.Event()
        base = self.ctx()

        def paused_install(fd):
            entered.set()
            self.assertTrue(release.wait(10))
            return hook_files.install_hooks(fd)

        answers = {}
        first = threading.Thread(target=lambda: answers.setdefault('first', self.register(
            common, worktree, ctx=replace(base, install_hooks=paused_install))))
        first.start()
        self.assertTrue(entered.wait(10))
        second = threading.Thread(target=lambda: answers.setdefault('second', self.register(common, worktree)))
        second.start()
        time.sleep(0.3)
        self.assertNotIn('second', answers)
        release.set()
        first.join(20)
        second.join(20)
        self.assertEqual((answers['first'].code, answers['second'].code), ('registered', 'already_registered'))

        # Control: a lock that does not exclude (as one shared descriptor) lets the second act proceed.
        c2, w2 = self.clone('unlocked')
        entered.clear()
        release.clear()
        mutant = {}
        no_lock = SimpleNamespace(flock=lambda fd, operation: None, LOCK_EX=fcntl.LOCK_EX,
                                  LOCK_NB=fcntl.LOCK_NB, LOCK_UN=fcntl.LOCK_UN)
        with patch.object(checkout_lock, 'fcntl', no_lock):
            first = threading.Thread(target=lambda: mutant.setdefault('first', self.register(
                c2, w2, ctx=replace(base, install_hooks=paused_install))))
            first.start()
            self.assertTrue(entered.wait(10))
            second = threading.Thread(target=lambda: mutant.setdefault('second', self.register(
                c2, w2, ctx=self.ctx(stand_in_hooks()))))
            second.start()
            second.join(5)
            release.set()
            first.join(20)
        self.assert_control_fails(lambda: self.assertNotIn('second', mutant))

    def test_created_at_monotonic(self):
        first = self.clone('first')
        second = self.clone('second')
        clock = iter([5000, 5000, 5000, 5000, 5000, 5000, 5000, 4000, 4000, 4000, 4000, 4000, 4000, 4000, 4000])
        ctx = replace(self.ctx(), now_ms=lambda: next(clock, 4000))
        self.assertEqual(self.register(*first, ctx=ctx).code, 'registered')
        self.assertEqual(self.register(*second, ctx=ctx, repository='repo-b').code, 'registered')
        created = [row[6] for row in self.routes()]
        self.assertGreater(created[1], created[0])
        # Control: created_at from the clock alone orders them backwards.
        self.assert_control_fails(lambda: self.assertGreater(*self.clock_alone_orders()))

    def clock_alone_orders(self):
        real_step = checkout_store.register_route_step

        def clock_alone(conn, route, *, ledger_order, now_ms):
            result = real_step(conn, route, ledger_order=ledger_order, now_ms=now_ms)
            conn.execute('UPDATE checkout_routes SET created_at = ? WHERE checkout_id = ?',
                         (now_ms, route.checkout_id)).close()
            return result
        clock = iter([9000] * 7 + [8000] * 8)
        ctx = replace(self.ctx(), now_ms=lambda: next(clock, 8000))
        pair = [self.clone('clock-1'), self.clone('clock-2')]
        with patch.object(checkout_store, 'register_route_step', clock_alone):
            for index, (common, worktree) in enumerate(pair):
                self.register(common, worktree, ctx=ctx, repository=f'repo-clock-{index}')
        orders = {row[3]: row[6] for row in self.routes()}
        return orders[pair[1][1]], orders[pair[0][1]]

    def test_order_above_retained_ledger_after_restore(self):
        for now in (1001, 1050):
            with self.subTest(clock=now):
                common, worktree = self.clone(f'restore-{now}')
                repository_id = self.seed_repository(f'repo-{now}')
                path = str(store_layout.ledger_path(self.root, P).absolute())

                def retained(conn):
                    conn.execute('INSERT INTO repository_checkouts (repository_id, path, last_seen_at, '
                                 'checkout_id, route_created_at) VALUES (?, ?, 1, ?, 1099)',
                                 (repository_id, worktree, 'ffffffff-ffff-4fff-8fff-ffffffffffff')).close()
                    return api_writer.JobOutcome(True, None)
                self.assertTrue(self.writer.submit(P, writer_fixture.Job(retained, frozenset({path}))).commit)
                answer = self.register(common, worktree, repository=f'repo-{now}',
                                       ctx=replace(self.ctx(), now_ms=lambda now=now: now))
                self.assertIn(('i', 'written'), step_list(answer))
                order = [row[6] for row in self.routes() if row[3] == worktree][0]
                self.assertGreaterEqual(order, 1100)
        # Control: an order without the ledger's floor, from the clock alone, is below the retained row's.
        common, worktree = self.clone('restore-mutant')
        repository_id = self.seed_repository('repo-mutant')
        path = str(store_layout.ledger_path(self.root, P).absolute())

        def retained(conn):
            conn.execute('INSERT INTO repository_checkouts (repository_id, path, last_seen_at, '
                         'checkout_id, route_created_at) VALUES (?, ?, 1, ?, 99999)',
                         (repository_id, worktree, 'abababab-abab-4bab-8bab-abababababab')).close()
            return api_writer.JobOutcome(True, None)
        self.assertTrue(self.writer.submit(P, writer_fixture.Job(retained, frozenset({path}))).commit)
        real_step = checkout_store.register_route_step

        def clock_alone(conn, route, *, ledger_order, now_ms):
            result = real_step(conn, route, ledger_order=0, now_ms=now_ms)
            conn.execute('UPDATE checkout_routes SET created_at = ? WHERE checkout_id = ?',
                         (now_ms, route.checkout_id)).close()
            return result
        with patch.object(checkout_store, 'register_route_step', clock_alone):
            self.register(common, worktree, repository='repo-mutant', ctx=replace(self.ctx(), now_ms=lambda: 1001))
        mutant = [row[6] for row in self.routes() if row[3] == worktree][0]
        self.assert_control_fails(lambda: self.assertGreaterEqual(mutant, 100000))

    def test_child_holds_no_lock(self):
        common, worktree = self.clone()
        fake = self.base / 'fake-bin'
        fake.mkdir()
        started = self.base / 'child-started'
        (fake / 'git').write_text(f'#!/bin/sh\ntouch {started}\nexec sleep 30\n')
        (fake / 'git').chmod(0o755)
        tools = Path(__file__).resolve().parents[2]
        script = textwrap.dedent(f'''
            import os, sys
            sys.path[:0] = [{str(tools)!r}]
            from types import SimpleNamespace
            from unittest.mock import patch
            from adapters import hook_files
            from relay_engine import checkout_acts
            from relay_engine.api_principals import OperatorPrincipal
            ctx = checkout_acts.CheckoutContext(
                catalogue_read=lambda fn: None, catalogue_job=None, ledger_job=None, read_ledger=None,
                served_projects=frozenset, install_hooks=hook_files.install_hooks,
                inspect_hooks=hook_files.inspect_hooks, remove_hooks=hook_files.remove_hooks,
                resolve_checkout_path=hook_files.resolve_checkout_path, now_ms=lambda: 1,
                monotonic_ns=__import__('time').monotonic_ns)
            with patch.object(checkout_acts, '_register_precheck', return_value=checkout_acts._Clear('p')):
                checkout_acts.register_act(OperatorPrincipal('terminal'), dict(
                    project='example', repository='repo-a', git_common_dir={common!r},
                    worktree_path={worktree!r}), ctx=ctx)
        ''')
        env = dict(self.git_env, PATH=f'{fake}:{os.environ.get("PATH", "")}')
        service = subprocess.Popen([sys.executable, '-I', '-c', script], env=env,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            deadline = time.monotonic() + 10
            while not started.exists():
                self.assertLess(time.monotonic(), deadline, 'the anchored child never started')
                time.sleep(0.05)
            os.kill(service.pid, signal.SIGKILL)
            service.wait(10)
            with checkout_lock.hold(common, timeout_ns=1_000_000_000):
                pass
        finally:
            if service.poll() is None:
                service.kill()
                service.wait(10)
            subprocess.run(['pkill', '-f', f'touch {started}'], check=False)
        # Control: a child given the held descriptor keeps the lock after the parent's death.
        held = checkout_lock.hold(common)
        child = subprocess.Popen(['sleep', '30'], pass_fds=(held.fd,))
        try:
            held.__exit__(None, None, None)
            with self.assertRaises(checkout_lock.CheckoutBusy):
                checkout_lock.hold(common, timeout_ns=200_000_000)
        finally:
            child.kill()
            child.wait(10)


def api_service_module():
    from relay_engine import api_service
    return api_service


def dropping_keyword():
    real = api_service_module().ApiService

    def build(*args, checkout_hooks=None, **kwargs):
        return real(*args, **kwargs)
    return build


class ServiceIntakeTests(unittest.TestCase):
    """Erratum 2 H1: Adapter's functions reach the checkout port only through the service."""

    def setUp(self):
        import tempfile

        tmp = tempfile.TemporaryDirectory(prefix='ca-', dir='/tmp')
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        home, temp = base / 'home', base / 'tmp'
        home.mkdir(mode=0o700)
        temp.mkdir(mode=0o700)
        env = patch.dict(os.environ, {'HOME': str(home), 'TMPDIR': str(temp)})
        env.start()
        self.addCleanup(env.stop)
        temp_patch = patch.object(tempfile, 'tempdir', str(temp))
        temp_patch.start()
        self.addCleanup(temp_patch.stop)
        self.base = base
        self.tick = itertools.count(10000)
        self.root = base / 'store'

    def started(self, name='store', **keywords):
        from relay_engine.tests.test_api_service import admitted_store_fixture, seed_service_store

        root = self.base / name
        admitted = admitted_store_fixture(root, P, project_name='service',
                                          seed=lambda root: seed_service_store(root, {}, self.tick))
        service = api_service_module().ApiService(str(root), clock=lambda: next(self.tick),
                                                  admission=admitted.receipt, **keywords)
        self.addCleanup(service.stop)
        service.start()
        if P in service._join_tickets:
            self.assertNotEqual(service._join_tickets[P].wait(time.monotonic() + 5).state, 'pending')
        return service

    def act(self, service, purpose, args):
        terminal = service.operation_ports['operator.terminal-act']
        challenge = terminal.challenge()
        with patch.object(terminal, '_verify', return_value=TERMINAL):
            reply = terminal.act({'challenge_id': challenge['challenge_id'], 'purpose': purpose,
                                  'args_base64': base64.b64encode(jcs.jcs_encode(args)).decode('ascii'),
                                  'signature_base64': 'AA=='})
        if isinstance(reply, ComponentRefusal):
            return reply
        return json.loads(base64.b64decode(reply['result_base64']))

    def test_checkout_hooks_reach_the_port(self):
        calls = []
        hooks = stand_in_hooks(install_hooks=lambda fd: calls.append(fd) or plain('git_too_old', version='2.0'))
        service = self.started(checkout_hooks=hooks)
        folder = self.root.parent / 'clone.git'
        folder.mkdir()
        args = {'project': 'service', 'repository': 'repo-a', 'git_common_dir': str(folder),
                'worktree_path': str(self.root.parent)}
        answer = self.act(service, 'checkout_register', args)
        self.assertEqual(len(calls), 1, answer)
        self.assertEqual((answer['code'], answer['values']), ('git_too_old', {'found_version': '2.0'}))
        # Control: a service that drops the keyword leaves the act with none.
        service.stop()
        calls.clear()
        with patch.object(api_service_module(), 'ApiService', dropping_keyword()):
            dropped = self.started('store-dropped', checkout_hooks=hooks)
        self.assertEqual(calls, [])
        self.assert_control_fails = self.assertRaises(AssertionError)
        with self.assert_control_fails:
            self.assertEqual(self.act(dropped, 'checkout_register', args), answer)

    def test_checkout_acts_without_hooks(self):
        service = self.started()
        folder = self.root.parent / 'clone.git'
        folder.mkdir()
        before = sorted(os.listdir(folder))
        opened = []
        with patch.object(checkout_lock, 'hold', side_effect=lambda *a, **k: opened.append(a)):
            for purpose in ('checkout_register',):
                with self.subTest(purpose=purpose):
                    self.assertEqual(self.act(service, purpose, {
                        'project': 'service', 'repository': 'repo-a', 'git_common_dir': str(folder),
                        'worktree_path': str(self.root.parent)}), NOT_READY)
        self.assertEqual(opened, [])
        self.assertEqual(sorted(os.listdir(folder)), before)
        # Control: a handler that proceeds with no functions raises.
        with self.assertRaises(TypeError):
            checkout_acts.checkout_context(SimpleNamespace(port=None, clock=None), None)


if __name__ == '__main__':
    unittest.main()
