"""Exercise the installed authority hooks with a disposable Store and account."""

import base64
from contextlib import closing, contextmanager, nullcontext
from itertools import count
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from adapters import authority_hooks, seat_record
from relay_engine import (
    api_client, api_keys, api_service, api_writer, checkout_store, store_layout, store_steps,
)
from relay_engine.tests import records_seal
from relay_engine.tests.test_api_service import P, admitted_store_fixture, wait_for_served
from relay_engine.tests.test_submit import draft


TOOLS = Path(__file__).resolve().parents[2]
HEAD = 'a' * 40
SESSION = 'fixture-landing'
STOPPED = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'
CHECKOUT_IDS = {
    P: 'cccccccc-cccc-4ccc-8ccc-cccccccccccc',
    STOPPED: 'dddddddd-dddd-4ddd-8ddd-dddddddddddd',
}
# guardrail.table()['protected_refs'] names the alpha's shipped protected ref.
PROTECTED_REF = 'refs/heads/main'
UNPROTECTED_REF = 'refs/heads/v3'
MERGE = f'gh pr merge 24 --repo fixture/project --match-head-commit {HEAD}'
MERGE_WITHOUT_SLIP = f'gh pr merge 25 --repo fixture/project --match-head-commit {HEAD}'
ROLES = (('orchestrator-planner', 'root'), ('implementer', 'pair'), ('planner', 'pair'))


class InstalledActTests(unittest.TestCase):
    def setUp(self):
        self.scratch = Path(self.enterContext(tempfile.TemporaryDirectory(
            prefix='ae-', dir='/tmp'))).resolve()
        self.home = self.scratch / 'home'
        self.checkouts = {P: self.scratch / 'served', STOPPED: self.scratch / 'stopped'}
        self.checkout = self.checkouts[P]
        self.store = self.scratch / 'store'
        scratch_bin = self.scratch / 'bin'
        scratch_tmp = self.scratch / 'tmp'
        for path in (self.home, *self.checkouts.values(), scratch_bin, scratch_tmp):
            path.mkdir(mode=0o700)

        self.env = {
            'HOME': str(self.home),
            'PATH': os.pathsep.join((str(scratch_bin), str(Path(sys.executable).parent), os.defpath)),
            'TMPDIR': str(scratch_tmp),
            'PYTHONPATH': str(TOOLS),
            # Keep the children's bytecode in the fixture. Hook installation
            # populates it before the bounded probes start.
            'PYTHONPYCACHEPREFIX': str(self.scratch / 'pycache'),
            'GIT_CONFIG_NOSYSTEM': '1',
            'GIT_CONFIG_GLOBAL': os.devnull,
        }
        gh = scratch_bin / 'gh'
        gh.write_text(
            '#!/bin/sh\n'
            '[ "$#" = 7 ] && [ "$1 $2 $4 $5 $6 $7" = '
            '"pr view --repo fixture/project --json baseRefName" ] || exit 1\n'
            'case "$3" in 24|25) ;; *) exit 1 ;; esac\n'
            'printf \'%s\\n\' \'{"baseRefName":"v3"}\'\n',
            encoding='ascii',
        )
        gh.chmod(0o700)
        wrapper = self.scratch / 'adt.py'
        self.act_trace = self.scratch / 'act-trace'
        self.act_answers = self.scratch / 'act-answers'
        self.seat_replies = self.scratch / 'seat-replies'
        self.probe_budgets = self.scratch / 'probe-budgets'
        budget_setup = self.scratch / 'probe-budget.py'
        # Give only fixture hook entries the longer act window. Keep the
        # installed hooks, act child, Store service, and decision code intact.
        budget_setup.write_text(
            'from adapters import authority_hooks\n'
            'authority_hooks.PROBE_MAX_S = authority_hooks.ACT_MAX_S\n'
            f'with open({str(self.probe_budgets)!r}, "a", encoding="ascii") as stream:\n'
            '    stream.write(str(authority_hooks.PROBE_MAX_S) + "\\n")\n',
            encoding='utf-8',
        )
        self.host_wrapper = self.scratch / 'host-hook.py'
        self.host_wrapper.write_text(
            'import runpy, sys\n'
            f'runpy.run_path({str(budget_setup)!r})\n'
            'sys.argv.pop(0)\n'
            'runpy.run_path(sys.argv[0], run_name="__main__")\n',
            encoding='utf-8',
        )
        # Redirect account discovery to the fixture Store.
        wrapper.write_text(
            'from pathlib import Path\n'
            'import runpy, sys\n'
            'from relay_engine import store_layout\n'
            f'store_layout.production_root = lambda: Path({str(self.store)!r})\n'
            f'sys.argv[0] = {str(TOOLS / "adt")!r}\n'
            'if sys.argv[1:2] == ["hook"]:\n'
            f'    runpy.run_path({str(budget_setup)!r})\n'
            'if sys.argv[1:2] == ["act"]:\n'
            '    import json\n'
            f'    with open({str(self.act_trace)!r}, "a") as stream:\n'
            '        stream.write(json.dumps(sys.argv[1:]) + "\\n")\n'
            '    from relay_engine import act_cli, api_client\n'
            '    original_call = api_client.ApiClient.call\n'
            '    def record_seat_reply(client, operation, args, **kwargs):\n'
            '        reply = original_call(client, operation, args, **kwargs)\n'
            '        if operation == "seat.find" and isinstance(reply, dict):\n'
            f'            with open({str(self.seat_replies)!r}, "a") as stream:\n'
            '                row = [args["record_seat_id"], reply["kind"], reply.get("seat_address")]\n'
            '                stream.write(json.dumps(row) + "\\n")\n'
            '        return reply\n'
            '    api_client.ApiClient.call = record_seat_reply\n'
            '    original_write = act_cli._write_result\n'
            '    def record_answer(out, answer):\n'
            f'        with open({str(self.act_answers)!r}, "a") as stream:\n'
            '            stream.write(json.dumps([answer["outcome"], answer["code"]]) + "\\n")\n'
            '        return original_write(out, answer)\n'
            '    act_cli._write_result = record_answer\n'
            'runpy.run_path(sys.argv[0], run_name="__main__")\n',
            encoding='utf-8',
        )
        self.launcher = self.home / '.adt/bin/adt'
        (self.home / '.adt').mkdir(mode=0o700)
        self.launcher.parent.mkdir(mode=0o700)
        self.launcher.write_text('#!/bin/sh\nexec ' + shlex.join(
            (sys.executable, str(wrapper))) + ' "$@"\n', encoding='utf-8')
        self.launcher.chmod(0o700)
        for project, checkout in self.checkouts.items():
            self.run_child('git', 'init', '-q', '--template=', '-b', 'work', cwd=checkout)
            self.run_child(
                'git', '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                'commit', '-qm', 'base', '--allow-empty', cwd=checkout)
            (checkout / '.git/adt-checkout-id').write_text(
                CHECKOUT_IDS[project] + '\n', encoding='ascii')
            self.run_child(str(self.launcher), 'hooks', 'install', '--checkout', str(checkout))

        # The in-process service can publish fixture-local delivery hints.
        parent_env = dict(os.environ, HOME=str(self.home), TMPDIR=str(scratch_tmp),
                          XDG_RUNTIME_DIR=str(scratch_tmp))
        self.enterContext(patch.dict(os.environ, parent_env, clear=True))
        self.enterContext(patch.object(tempfile, 'tempdir', str(scratch_tmp)))
        self.keys = {}
        admission = admitted_store_fixture(self.store, P, project_name='served', seed=self.seed)
        ticks = count(1_700_000_000_000)
        self.service = api_service.ApiService(str(self.store), clock=lambda: next(ticks),
                                              admission=admission.receipt)
        self.addCleanup(self.service.stop)
        with patch.object(tempfile, 'tempdir', str(scratch_tmp)):
            self.service.start()
        for project in self.checkouts:
            wait_for_served(self.service, project)
        self.server = threading.Thread(target=self.service.serve_forever, daemon=True)
        self.server.start()
        self.addCleanup(self.stop_service)
        self.clients = {}
        self.session_ids = {}
        ready = api_client.read_ready_file(self.service.ready_path)
        for project in self.checkouts:
            for role, _ in ROLES:
                session = self.session(project, role)
                client = self.enterContext(closing(api_client.ApiClient.open(ready)))
                identity = client.sign_in(self.keys[project, role], 'codex', session, session)
                self.assertNotIsInstance(identity, api_client.ApiErrorValue)
                self.assertEqual((identity['seat_id'], identity['project_id']), (role, project))
                self.clients[project, role] = client
                self.session_ids[project, role] = identity['session_id']
        writer = self.service.writer
        self.assertEqual(writer.request_project_stop(STOPPED, 'operator'), 'stopped')
        writer.submit_declared(api_writer.DeclaredJob(
            store_steps.Declared('written', {}), lambda _: api_writer.JobOutcome(False, None)))
        self.assertNotIn(STOPPED, writer.served_projects())
        ledger = store_layout.ledger_path(self.store, STOPPED)
        self.assertEqual([Path(str(ledger) + suffix).exists() for suffix in ('-wal', '-shm')],
                         [False, False])

    def stop_service(self):
        self.service.stop()
        self.server.join(60)
        self.assertFalse(self.server.is_alive())

    def seed(self, root):
        for project, checkout in self.checkouts.items():
            with closing(store_layout.open_ledger(root, project, create=project == STOPPED)) as conn, conn:
                if project == STOPPED:
                    conn.execute("INSERT INTO projects (id,name,created_at) VALUES (?, 'stopped', 1)",
                                 (project,)).close()
                conn.execute(
                    "INSERT INTO team_instances (id,project_id,name,level,opened_at,opened_by)"
                    " VALUES ('root',?,'fixture','orchestrator',1,'operator')", (project,)).close()
                conn.execute(
                    "INSERT INTO team_instances (id,project_id,name,level,parent_instance_id,opened_at,opened_by)"
                    " VALUES ('pair',?,'pair','pair','root',1,'operator')", (project,)).close()
                for role, team in ROLES:
                    conn.execute("INSERT INTO seats VALUES (?, ?, ?, 'vacant')",
                                 (role, team, role)).close()
                    key_id, secret = api_keys.issue_occupant_key(conn, role, 2)
                    self.keys[project, role] = api_client.SeatKey(key_id, secret)
                conn.execute("INSERT INTO repositories VALUES ('repo', ?, 'fixture-repo')",
                             (project,)).close()
                if project == P:
                    self.seed_landing_slip(conn, project)
                conn.commit()
                records_seal.bind_existing_ledger(self, conn)
            store_layout.ledger_path(root, project).chmod(0o600)
            common = checkout / '.git'
            identity = common.stat()
            with closing(store_layout.open_catalogue(root)) as conn, conn:
                if project == STOPPED:
                    store_layout.reserve_project(conn, project, 'stopped', 1)
                    store_layout.activate_project(conn, project)
                for role, _ in ROLES:
                    store_layout.add_key_route(conn, self.keys[project, role].key_id, project, 2)
                conn.execute(
                    'INSERT INTO checkout_routes VALUES (?, ?, ?, ?, ?, ?, ?, 1, NULL, NULL, NULL)',
                    (CHECKOUT_IDS[project], project, 'repo', str(common), str(checkout),
                     identity.st_dev, identity.st_ino)).close()

    @staticmethod
    def seed_landing_slip(conn, project):
        # Seed a completed fixture approval, not a second test of slip issuance.
        conn.execute(
            "INSERT INTO bundles (id,project_id,team_instance_id,name,opened_by_special)"
            " VALUES ('bundle',?,'pair','fixture-merge','operator')", (project,)).close()
        conn.execute(
            "INSERT INTO relays (id,handle,project_id,team_instance_id,bundle_id,kind,needs,"
            " subject,sender_special,created_at,body_sha256,meta_sha256,body_bytes,header_bytes)"
            " VALUES ('00000000-0003-7000-8000-000000000001',1,?,'pair','bundle','REVIEW','review','fixture claim',"
            " 'system',3,?,?,0,0)", (project, '0' * 64, '0' * 64)).close()
        conn.execute(
            "INSERT INTO merge_claims (id,project_id,bundle_id,repository_id,pr,head,head_branch,"
            " target_branch,claimer_seat_id,measured_by,state,created_at)"
            " VALUES ('00000000-0003-7000-8000-000000000001',?,'bundle','repo',24,?,'work','v3','planner',"
            " 'seat-supplied','open',3)", (project, HEAD)).close()
        conn.execute(
            "INSERT INTO slips (id,handle,project_id,kind,seat_id,issuer_special,bundle_id,"
            " repository_id,issued_in,binds,state,issued_at,revision)"
            " VALUES ('landing',1,?,'merge','orchestrator-planner','operator','bundle',"
            " 'repo','00000000-0003-7000-8000-000000000001','{}','live',4,1)", (project,)).close()
        conn.execute(
            "INSERT INTO merge_intents VALUES ('00000000-0003-7000-8000-000000000001','operator','page',1,'landing',4)").close()

    @staticmethod
    def session(project, role):
        if project == P and role == 'orchestrator-planner':
            return SESSION
        return f'{project[:1]}-{role}'

    def run_child(self, *argv, data=None, check=True, cwd=None, session=None):
        env = dict(self.env)
        if session is not None:
            env['CODEX_SESSION_ID'] = session
        result = subprocess.run(argv, input=data, cwd=cwd or self.checkout, env=env,
                                capture_output=True, text=True, timeout=60)
        if check:
            self.assertEqual(result.returncode, 0, (argv, result.stdout, result.stderr))
        return result

    def host_hook(self, command, project, session):
        config = json.loads((TOOLS / 'adapters/plugin-hooks.json').read_text(encoding='utf-8'))
        entry = config['hooks']['PreToolUse'][0]['hooks'][0]['command']
        # The host wrapper supplies the Python process and fixture account.
        # Command tests cover the shell selector itself.
        argv = [word.replace('${CLAUDE_PLUGIN_ROOT}', str(TOOLS.parent)) for word in shlex.split(entry)]
        self.assertTrue(argv[0].startswith('ADT_KIT_PYTHON_NAME='))
        self.assertEqual(argv[1:3], ['sh', str(TOOLS / 'adapters/kit-python')])
        checkout = self.checkouts[project]
        payload = {'session_id': session, 'turn_id': 'turn', 'cwd': str(checkout),
                   'tool_name': 'Bash', 'tool_input': {'command': command}}
        return self.run_child(sys.executable, str(self.host_wrapper), *argv[3:],
                              data=json.dumps(payload), check=False, cwd=checkout)

    def commit(self, project, session):
        return self.run_child('git', '-c', 'user.name=Fixture', '-c',
                              'user.email=fixture@example.invalid', 'commit',
                              '--allow-empty', '-m', 'fixture commit',
                              cwd=self.checkouts[project], session=session, check=False)

    def push_hook(self, project, session, ref=PROTECTED_REF):
        checkout = self.checkouts[project]
        update = f'refs/heads/work {HEAD} {ref} {"0" * 40}\n'
        return self.run_child(str(checkout / '.git/hooks/pre-push'), 'origin',
                              str(self.scratch / 'not-a-remote'), data=update,
                              cwd=checkout, session=session, check=False)

    def installed_hooks(self, checkout):
        return tuple((checkout / '.git/hooks' / name).is_file()
                     for name in ('reference-transaction', 'pre-push'))

    @contextmanager
    def probe_budget_witness(self):
        # Discard earlier hook entries so each assertion measures only its call.
        self.probe_budgets.write_text('', encoding='ascii')
        yield
        observed = self.probe_budgets.read_text(encoding='ascii').splitlines()
        self.assertTrue(observed, 'fixture hook did not record a probe window')
        expected = str(authority_hooks.ACT_MAX_S)
        self.assertEqual(observed, [expected] * len(observed),
                         'fixture hooks must use the act window for probes')

    @contextmanager
    def act_diagnostics(self, result):
        try:
            replies = self.act_answers.read_text()
        except FileNotFoundError:
            replies = 'no act reply'
        except (OSError, UnicodeError) as error:
            replies = f'{type(error).__name__}: {error}'
        message = f'hook stderr:\n{result.stderr}\nact replies:\n{replies}'
        try:
            yield message, replies
        except (OSError, ValueError, IndexError, TypeError) as error:
            self.fail(f'{type(error).__name__}: {error}\n{message}')

    def test_stopped_project_refused_through_installed_hooks(self):
        seat_record.write('codex', SESSION, 'orchestrator-planner',
                          'fixture.orchestrator-planner', P, home=self.home)
        with self.subTest(case='served landing with its pinned slip'):
            result = self.host_hook(MERGE, P, SESSION)
            self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
            with self.act_diagnostics(result) as (message, replies):
                argv = json.loads(self.act_trace.read_text())
                self.assertEqual(argv[argv.index('--effect') + 1], 'pr-merge', msg=message)
                self.assertEqual(argv[argv.index('--target') + 1], 'v3', msg=message)
                self.assertEqual(json.loads(replies), ['allow', None], msg=message)
        for project, outcome, code in ((STOPPED, 'held', 'authority.project-stopped'),
                                       (P, 'deny', 'authority.slip-missing')):
            checkout = self.checkouts[project]
            for role in ('planner', 'implementer'):
                with self.subTest(project=checkout.name, role=role, effect='commit'):
                    session = self.session(project, role)
                    # The fixture client signs in on the wire, without the adapter's
                    # local record write. Keep that omission for the stopped Planner.
                    if (project, role) != (STOPPED, 'planner'):
                        seat_record.write('codex', session, role, 'pair.' + role, project, home=self.home)
                    self.act_answers.unlink(missing_ok=True)
                    self.seat_replies.unlink(missing_ok=True)
                    witness = (self.probe_budget_witness() if (project, role) == (STOPPED, 'planner')
                               else nullcontext())
                    with witness:
                        result = self.commit(project, session)
                    if project == P and role == 'planner':
                        self.assertEqual(result.returncode, 0, result.stderr)
                    else:
                        with self.act_diagnostics(result) as (message, replies):
                            self.assertNotEqual(result.returncode, 0, msg=message)
                            self.assertIn(f'({code})', result.stderr)
                            self.assertEqual(json.loads(replies), [outcome, code], msg=message)
                            if (project, role) == (STOPPED, 'planner'):
                                self.assertEqual(json.loads(self.seat_replies.read_text()),
                                                 [None, 'seat', 'pair.planner'], msg=message)
        payload = {'draft_base64': base64.b64encode(draft(
            to='pair.implementer', bundle='submit-fixture')).decode('ascii'),
            'submission_key': 'task7-submit'}
        writer = self.service.writer
        refused = []
        submit_callee = writer.submit_callee

        def capture_unserved(project, job):
            try:
                return submit_callee(project, job)
            except api_writer.WriterUnavailable as failure:
                refused.append(failure.reason)
                raise

        with patch.object(writer, 'submit_callee', side_effect=capture_unserved):
            result = self.clients[STOPPED, 'planner'].call('relay.submit', payload)
        self.assertIsInstance(result, api_client.ApiErrorValue)
        self.assertEqual(result.code, 'E_API_UNAVAILABLE')
        self.assertEqual(result.cause, {'kind': 'runtime_not_ready'})
        self.assertEqual(refused, ['project_not_served'])
        result = self.clients[P, 'planner'].call('relay.submit', payload)
        self.assertIsInstance(result, dict, result)
        self.assertTrue(result['relay_id'], result)
        self.assertEqual(writer.read(P, lambda conn: conn.execute(
            'SELECT id FROM relays WHERE submission_key = ?', ('task7-submit',)).fetchall()),
            [(result['relay_id'],)])

        stopped_lander = self.session(STOPPED, 'orchestrator-planner')
        seat_record.write('codex', stopped_lander, 'orchestrator-planner',
                          'fixture.orchestrator-planner', STOPPED, home=self.home)
        result = self.host_hook(MERGE, STOPPED, stopped_lander)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('(authority.project-stopped)', result.stderr)

        for session in (self.session(P, 'implementer'), SESSION):
            seat_record.record_path('codex', session, home=self.home).unlink()
        probe = self.run_child(str(self.launcher), 'act', '--effect', 'lookup', '--checkout',
                               str(self.checkout), '--ref', PROTECTED_REF, '--no-record',
                               '--host', 'codex', '--host-session', self.session(P, 'implementer'),
                               check=False)
        self.assertEqual(probe.returncode, 6, (probe.stdout, probe.stderr))
        self.act_trace.unlink(missing_ok=True)
        self.act_answers.unlink(missing_ok=True)
        with self.probe_budget_witness():
            result = self.push_hook(P, self.session(P, 'implementer'))
        with self.act_diagnostics(result) as (message, replies):
            self.assertNotEqual(result.returncode, 0, msg=message)
            self.assertEqual(json.loads(replies), ['seat', None], msg=message)
            self.assertIn('(authority.protected-ref-push)', result.stderr)
            self.act_trace.unlink()
        result = self.push_hook(P, self.session(P, 'implementer'), UNPROTECTED_REF)
        self.assertEqual(result.returncode, 0, result.stderr)
        with self.act_diagnostics(result) as (message, _):
            self.assertFalse(self.act_trace.exists(), f'unprotected v3 push asked act\n{message}')

        self.act_trace.unlink(missing_ok=True)
        self.act_answers.unlink(missing_ok=True)
        with self.probe_budget_witness():
            result = self.host_hook(MERGE_WITHOUT_SLIP, P, SESSION)
        with self.act_diagnostics(result) as (message, _):
            self.assertEqual(result.returncode, 2, msg=message)
            self.assertIn('(authority.slip-missing)', result.stderr, msg=message)

        stopped_checkout = self.checkouts[STOPPED]
        for seat_session in ('no-seat', stopped_lander):
            result = self.host_hook('git config core.hooksPath /tmp/x', STOPPED, seat_session)
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn('(authority.hook-disable)', result.stderr)
            result = self.run_child(str(self.launcher), 'hooks', 'remove', '--checkout',
                                    str(stopped_checkout), session=seat_session, check=False)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn('this checkout is registered, so its hooks stay', result.stderr)
            self.assertEqual(self.installed_hooks(stopped_checkout), (True, True))

        key = self.keys[P, 'planner']
        ended = self.clients[P, 'planner'].call('session.end', {
            'key_id': key.key_id, 'key_secret': key.key_secret,
            'session_id': self.session_ids[P, 'planner'], 'operation_key': 'end-fixture',
        })
        self.assertIsInstance(ended, dict, ended)
        result = self.commit(P, self.session(P, 'planner'))
        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertIn('(authority.session-not-current)', result.stderr)

        # A fixture ends the route and removes its identity, leaving the stubs
        # in place so the fallback cleanup command can prove its own behavior.
        unregistered = self.checkouts[P]
        def end_route(conns):
            identity = (unregistered / '.git').stat()
            result = checkout_store.unregister_route_step(
                conns['catalogue'], dev=identity.st_dev, ino=identity.st_ino,
                checkout_id=CHECKOUT_IDS[P], now_ms=2)
            return api_writer.JobOutcome(True, result)
        writer = self.service.writer
        self.assertTrue(writer.submit_declared(api_writer.DeclaredJob(
            store_steps.Declared('written', {}), end_route)).commit)
        (unregistered / '.git/adt-checkout-id').unlink()
        self.assertEqual(self.installed_hooks(unregistered), (True, True))
        self.run_child(str(self.launcher), 'hooks', 'remove', '--checkout', str(unregistered))
        self.assertEqual(self.installed_hooks(unregistered), (False, False))

        for running in (True, False):
            if not running:
                self.stop_service()
            cases = (
                ('commit', lambda: self.commit(STOPPED, 'no-seat')),
                ('push', lambda: self.push_hook(STOPPED, 'no-seat')),
                ('merge', lambda: self.host_hook(MERGE, STOPPED, 'no-seat')),
            )
            for effect, run in cases:
                with self.subTest(case='no seat', engine_running=running, effect=effect):
                    self.act_trace.unlink(missing_ok=True)
                    self.act_answers.unlink(missing_ok=True)
                    with self.probe_budget_witness():
                        result = run()
                    self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
                    with self.act_diagnostics(result) as (message, replies):
                        trace = self.act_trace.read_text().splitlines()
                        argv, = (json.loads(line) for line in trace)
                        self.assertIn('--no-record', argv, msg=message)
                        self.assertEqual(argv[argv.index('--effect') + 1],
                                         {'commit': 'commit', 'push': 'lookup', 'merge': 'pr-merge'}[effect],
                                         msg=message)
                        answers = [json.loads(line) for line in replies.splitlines()]
                        self.assertEqual(answers, [['no-seat', None] if running else
                                                   ['unavailable', 'no-service']], msg=message)
        self.act_trace.unlink(missing_ok=True)
        result = self.commit(STOPPED, None)
        self.assertEqual(result.returncode, 0)
        with self.act_diagnostics(result) as (message, _):
            self.assertFalse(self.act_trace.exists(), f'unmarked commit asked act\n{message}')


class HookClaimTests(unittest.TestCase):
    """Use the installed-hook fixture with an implement slip instead of a landing slip."""

    def setUp(self):
        # Restore the cached directory after the fixture removes its private TMPDIR.
        self.enterContext(patch.object(tempfile, 'tempdir', None))
        fixture = self.fixture = InstalledActTests()
        self.addCleanup(fixture.doCleanups)
        fixture.seed_landing_slip = self.seed_implementation
        roles = ROLES + (('orchestrator-reviewer', 'root'),)
        with patch.object(sys.modules[__name__], 'ROLES', roles):
            fixture.setUp()

    def seed_implementation(self, conn, project):
        from relay_engine import slips
        relay = '00000000-0003-7000-8000-000000000002'
        if self._testMethodName == 'test_root_opened_bundle_reaches_claim':
            from relay_engine import submit
            conn.commit()
            sender = submit.SeatRef('orchestrator-planner', 'fixture.orchestrator-planner',
                                    'orchestrator-planner', 'root', project)
            ctx = submit.SubmitContext(sender, None, lambda: 2, submit.TableDirectory(conn, project),
                                       submission_key='open-work')
            opening = submit.submit(conn, ctx, draft(to='pair.implementer', bundle='root-work'))
            self.root_bundle, = conn.execute('SELECT bundle_id FROM relays WHERE id=?',
                                             (opening.relay_id,)).fetchone()
            bundle, handle = self.root_bundle, 2
        else:
            conn.execute(
                "INSERT INTO bundles (id,project_id,team_instance_id,name,opened_by_special)"
                " VALUES ('work-bundle',?,'pair','fixture-work','operator')", (project,)).close()
            bundle, handle = 'work-bundle', 1
        conn.execute(
            "INSERT INTO relays (id,handle,project_id,bundle_id,kind,needs,subject,sender_special,"
            " created_at,body_sha256,meta_sha256,body_bytes,header_bytes,repository_id)"
            " VALUES (?,?,?,?,'IMPL','act','fixture work','operator',3,?,?,0,0,'repo')",
            (relay, handle, project, bundle, '0' * 64, '0' * 64)).close()
        conn.execute("INSERT INTO recipients (relay_id,seat_id,role) VALUES (?,'implementer','to')",
                     (relay,)).close()
        failure, binds, _ = slips._evidence(conn, relay, 'operator', 'implementer')
        self.assertIsNone(failure)
        conn.execute(
            "INSERT INTO slips (id,handle,project_id,kind,seat_id,issuer_special,bundle_id,"
            " repository_id,issued_in,binds,state,issued_at,revision)"
            " VALUES ('work-slip',1,?,'implement','implementer','operator',?,"
            " 'repo',?,?,'live',4,1)", (project, bundle, relay, json.dumps(binds))).close()

    def rows(self, sql, args=()):
        with closing(store_layout.open_ledger(self.fixture.store, P)) as conn:
            with closing(conn.execute(sql, args)) as cursor:
                return cursor.fetchall()

    def pr(self, role, *args):
        fixture = self.fixture
        key = fixture.keys[P, role]
        file = fixture.scratch / (role + '.key')
        with file.open('x', encoding='ascii') as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(f'adt-seat-key-v1 {key.key_id} {key.key_secret}\n')
        with patch.dict(fixture.env, ADT_KEY_FILE=str(file), ADT_SESSION_ID=fixture.session_ids[P, role],
                        ADT_READY_FILE=str(fixture.service.ready_path)):
            return fixture.run_child(str(fixture.launcher), 'pr', *args, check=False)

    def test_root_opened_bundle_reaches_claim(self):
        fixture = self.fixture
        self.assertEqual(fixture.installed_hooks(fixture.checkout), (True, True))
        self.assertEqual(self.rows("SELECT team_instance_id,opened_by_seat_id FROM bundles WHERE id=?",
                                   (self.root_bundle,)), [('root', 'orchestrator-planner')])
        self.assertEqual(self.rows('SELECT branch FROM branch_bindings'), [])
        session = fixture.session(P, 'implementer')
        seat_record.write('codex', session, 'implementer', 'pair.implementer', P, home=fixture.home)
        commit = fixture.commit(P, session)
        self.assertEqual(commit.returncode, 0, commit.stderr)
        self.assertEqual(self.rows('SELECT repository_id,branch,seat_id,bundle_id FROM branch_bindings'),
                         [('repo', 'refs/heads/work', 'implementer', self.root_bundle)])
        oid = fixture.run_child('git', 'rev-parse', 'HEAD').stdout.strip()
        reply = dict(headRefName='work', headRefOid=oid, baseRefName='v3', isCrossRepository=False)
        gh = fixture.scratch / 'bin' / 'gh'
        gh.write_text('#!/bin/sh\n[ "$1 $2 $3 $4" = "pr view 26 --json" ] || exit 1\n'
                      'echo ' + shlex.quote(json.dumps(reply)) + '\n', encoding='ascii')
        claim = self.pr('planner', 'claim', '--repository', 'repo', '--pr', '26', '--head', oid)
        with self.subTest(opener='root'):
            self.assertEqual(claim.returncode, 0, (claim.stdout, claim.stderr))
            self.assertEqual(json.loads(claim.stdout)['outcome'], 'claimed')
            self.assertEqual(self.rows('SELECT bundle_id,claimer_seat_id,head FROM merge_claims'),
                             [(self.root_bundle, 'planner', oid)])

    def test_hook_binding_reaches_claim_review_and_slip(self):
        fixture = self.fixture
        self.assertEqual(fixture.installed_hooks(fixture.checkout), (True, True))
        binding = 'SELECT repository_id,branch,seat_id,bundle_id FROM branch_bindings'
        self.assertEqual(self.rows(binding), [])
        session = fixture.session(P, 'implementer')
        seat_record.write('codex', session, 'implementer', 'pair.implementer', P, home=fixture.home)
        commit = fixture.commit(P, session)
        self.assertEqual(commit.returncode, 0, commit.stderr)
        self.assertEqual(self.rows(binding), [('repo', 'refs/heads/work', 'implementer', 'work-bundle')])
        oid = fixture.run_child('git', 'rev-parse', 'HEAD').stdout.strip()
        reply = dict(headRefName='work', headRefOid=oid, baseRefName='v3', isCrossRepository=False)
        gh = fixture.scratch / 'bin' / 'gh'
        gh.write_text('#!/bin/sh\n[ "$1 $2 $3 $4" = "pr view 26 --json" ] || exit 1\n'
                      'echo ' + shlex.quote(json.dumps(reply)) + '\n', encoding='ascii')
        claim = self.pr('planner', 'claim', '--repository', 'repo', '--pr', '26', '--head', oid)
        if claim.returncode:
            self.assertEqual(self.rows('SELECT id FROM merge_claims'), [])
        self.assertEqual(claim.returncode, 0, (claim.stdout, claim.stderr))
        result = json.loads(claim.stdout)
        self.assertEqual(result['outcome'], 'claimed')
        cid = result['claim_id']
        self.assertEqual(self.rows(
            'SELECT id,bundle_id,head,head_branch,repository_id,pr,target_branch FROM merge_claims'),
            [(cid, 'work-bundle', oid, 'refs/heads/work', 'repo', 26, 'v3')])
        self.assertEqual(self.rows(
            "SELECT request_relay_id,reviewer_seat_id FROM verification_requests"
            " WHERE claim_relay_id=? AND kind='merge'", (cid,)), [(cid, 'orchestrator-reviewer')])
        request = self.pr('orchestrator-planner', 'request-slip', '--claim', cid)
        self.assertEqual(request.returncode, 0, (request.stdout, request.stderr))
        answer = json.loads(request.stdout)
        self.assertEqual((answer['decision'], answer['code']), ('held', 'authority.verification-pending'))
        self.assertEqual(self.rows(
            "SELECT i.slip_id,s.issued_in,s.bundle_id FROM merge_intents i JOIN slips s ON s.id=i.slip_id"
            " WHERE i.claim_id=? AND s.kind='merge' AND s.state='live'", (cid,)),
            [(answer['slip_id'], cid, 'work-bundle')])
