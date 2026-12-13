"""Run the store command through the Platform handlers and a joined writer."""
from contextlib import closing
from datetime import datetime
import io
import json
from pathlib import Path
import runpy
from types import SimpleNamespace
import unittest
from unittest import mock

from relay_engine import (adt_cli, api_client, api_lifecycle, api_platform, api_registry,
                          api_terminal, api_writer, approval_seal, approvals, operator_terminal,
                          store_cli, store_items, store_resolve)
from relay_engine.api_principals import OperatorPrincipal
from relay_engine.operator_queue import ingest
from relay_engine.tests import test_store_resolve as fixture
from relay_engine.tests.test_api_writer import P


MISMATCH = ("Nothing was changed: v3 found that example's store does not match its approval record, "
            "as after a store put back from a backup. example stays held. "
            "The steps that repair this come with the full release.")
STATUS = " Run adt engine status to see example's state."
NONE = 'example has no unfinished approval changes to answer.' + STATUS
DONE = "Your answer was applied: example's unfinished approval changes were discarded." + STATUS
READ = "v3 could not read example's unfinished approval changes." + STATUS
LOST = ('v3 could not confirm whether your No for example was applied. Stop and start the engine, '
        'then run adt store resolve-reservation --project example again.')
STALE = 'v3 could not apply this No for example.' + STATUS
PROMPT = 'Confirm it is you to answer No: …'
REFUSED = 'The operator check is missing. Run adt operator install-check.'


class ResolveCommandTests(unittest.TestCase):
    def setUp(self):
        self.f = fixture.ResolveTests()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        self.build = api_platform.build_platform()
        self.confirm = runpy.run_path(str(Path(__file__).parents[2] / 'adt'))['confirm_with_service']

    def starts(self):
        with self.f.catalogue() as cat, closing(cat.execute(
                "SELECT id, project_id, subject, fields FROM store_operator_items "
                "WHERE kind='restore_command_started' AND ends IS NULL ORDER BY id")) as rows:
            return [(i, project, subject, json.loads(fields)) for i, project, subject, fields in rows]

    def command(self, code, last, checks, acts, *, decisions=(), before=None,
                name='example', lost=None, other_starts=0):
        output = io.StringIO()
        calls = []
        proofs = []
        initial = len(self.starts())
        writer = self.f.writer
        port = api_platform.PlatformPort(None, None, None, None, None, None,
                                         lifecycle=api_lifecycle.LifecycleService(writer, None))
        registry = api_terminal.TerminalActs()
        registry.register_ports([port])

        def prove(message, line):
            proofs.append(message)
            if len(proofs) <= len(decisions):
                choice = decisions[len(proofs)-1]
                if choice == 'interrupt':
                    raise KeyboardInterrupt
                if choice == 'refuse':
                    raise operator_terminal.OperatorCheckRefused('not_installed')
                if choice == 'decline':
                    raise operator_terminal.ActNotSent(None)
            return b'proof'

        def verify(message, signature):
            self.assertEqual((message, signature), (proofs[-1], b'proof'))
            return OperatorPrincipal('terminal')

        terminal = api_terminal.TerminalService(SimpleNamespace(port=writer), registry, verify=verify)

        def call(op, args):
            if op == 'operator.terminal-challenge':
                return terminal.challenge()
            if op == 'operator.terminal-act':
                calls.append(args)
                self.assertEqual(args['purpose'], 'answer_5d')
                if before:
                    before()
                answer = terminal.act(args)
                if lost:
                    raise lost
                return answer
            result = self.build.composition.handlers[op](args, None, port)
            self.assertIsInstance(api_registry.validate_operation_result(
                self.build.registry, op, result, None), api_registry.ValidatedResult)
            return result

        client = SimpleNamespace(call=call, close=lambda: None)
        group = store_cli.store_group(None, confirm_live=self.confirm, prove=prove, stdout=output)
        with mock.patch.object(store_cli, '_resolve_client', return_value=client):
            rc = adt_cli.main(['store', 'resolve-reservation', '--project', name], groups=(group,))
        lines = output.getvalue().splitlines()
        self.assertEqual(rc, code, lines)
        self.assertEqual((len(proofs), len(calls)), (checks, acts), lines)
        self.assertEqual(len(self.starts()) - initial, acts + other_starts)
        if last:
            self.assertEqual(lines[-1], last, lines)
        return lines

    def test_held_page_after_checked_no(self):
        import os
        import subprocess
        from relay_engine import store_layout
        from relay_engine.operator_queue import component, operations
        from relay_engine.tests.console_page_fixture import FixtureService

        self.f.start(mixed=True)
        snapshots = []

        def read():
            with self.f.catalogue() as cat, cat:
                ingest.ingest_store_items(cat, 10000)
                listing = component._list(cat, dict(scope='machine', state_filter=['pending'],
                    kind_filter=None, page_size=100, continuation=None))
                if not snapshots:
                    questions = [i for i in listing['items'] if i['subkind'] == 'project_held_5d']
                    self.assertEqual(len(questions), 1)
                    key = questions[0]['item_id']
                else:
                    key = snapshots[0]['detail']['item']['item_id']
                detail = component._get(cat, dict(item_id=key, history_page_size=100, history_continuation=None))
                snapshots.append(dict(listing=component.result_to_wire('queue.list', listing),
                                      detail=component.result_to_wire('queue.get', detail)))
                return detail

        def browser(snapshots, states):
            tools = os.environ.get('ADT_PAGE_TOOLCHAIN')
            if not tools:
                return
            directory = Path(__file__).parent
            service = FixtureService({}, str(directory.parent / 'console_page'))
            service.start()
            self.addCleanup(service.stop)
            root = Path(os.environ.get('ADT_TOOLCHAINS', Path.home() / '.local/share/adt-toolchains'))
            node = root / 'node-v26.13.0/bin/node'
            subprocess.run([str(node), str(directory / 'console_page_walk' / 'held.mjs')],
                           env=dict(os.environ, PLAYWRIGHT_BROWSERS_PATH=str(Path(tools) / 'browsers')),
                           input=json.dumps(dict(url=service.launch_url(), snapshots=snapshots, states=states)),
                           text=True, check=True, timeout=60)
            print('held.mjs passed:', 'pending after restart' if len(snapshots) == 1 else 'answer sequence')

        before = read()
        self.assertEqual(before['item']['state'], 'pending')
        # Simulate a chain mismatch only after the terminal check. The real
        # refused turn leaves its restore_command_started notice in the list.
        mismatch = mock.patch.object(approvals, '_current_chain', return_value=None)
        try:
            self.command(1, MISMATCH, 1, 1, before=mismatch.start)
        finally:
            mismatch.stop()
        refused = read()
        self.assertEqual(refused['item'], before['item'])
        self.assertEqual(refused['events'], before['events'])
        self.assertIn('restore_command_started', [i['subkind'] for i in snapshots[-1]['listing']['items']])
        with self.f.catalogue() as cat, cat:
            dismissed = operations.dismiss_all(cat, OperatorPrincipal('page'), 'machine', 100, 'all', 10003)
            # The joined store already includes a pending project_stopped fixture.
            self.assertEqual(dismissed['count'], 2)
        self.assertEqual(read()['item'], before['item'])
        self.assertEqual(len(snapshots[-1]['listing']['items']), 1)
        previous = self.f.writer
        hold = self.f.restart()
        self.assertIsNot(self.f.writer, previous)
        self.assertEqual(hold.cause, 'reservation_unresolved')
        restarted = read()
        self.assertEqual(restarted['item'], before['item'])
        self.assertEqual(restarted['events'], before['events'])
        self.assertEqual([(event['event_kind'], event['detail']) for event in restarted['events']],
                         [('raised', None)])
        pending = snapshots[-1]
        self.assertEqual([(i['item_id'], i['state']) for i in pending['listing']['items']],
                         [(before['item']['item_id'], 'pending')])
        with self.f.catalogue() as cat:
            projects = api_platform.service_projects(store_layout.project_routes(cat), [], set(), {P: hold})
        browser([pending], [projects])

        self.command(0, 'Number 2 was discarded without a notice, because v3 could not read it.', 1, 1)
        self.assertEqual(self.f.outcome(self.f.writer).state, 'served')
        after = read()
        self.assertEqual(after['item']['state'], 'cleared')
        self.assertEqual([json.loads(e['detail']) for e in after['events'] if e['detail']],
                         [dict(answer='no', voided=2, unread=[2])])
        self.assertFalse(any(i['subkind'] == 'project_held_5d' for i in snapshots[-1]['listing']['items']))
        with self.f.catalogue() as cat:
            routes = list(store_layout.project_routes(cat))
        states = [api_platform.service_projects(routes, stops, served, holds)
                  for stops, served, holds in [
                      ([], set(), {}), ([], {P}, {}),
                      ([], set(), {P: SimpleNamespace(kind='other', cause='approval_seal_unusable')}),
                      ([SimpleNamespace(scope='project', project_id=P, stopped_at='2026-11-11T06:22:41Z')], set(), {})]]
        self.assertEqual([next(p['state'] for p in rows if p['project_id'] == P) for rows in states],
                         ['not_served_yet', 'served', 'held', 'stopped'])
        browser(snapshots, states)

    def test_first_read_paths(self):
        self.f.start()
        self.command(0, PROMPT, 1, 0, decisions=['decline'])
        with mock.patch.object(approval_seal, 'reservations_above', side_effect=OSError):
            self.command(1, READ, 0, 0)
        with mock.patch.object(store_items, 'open_question', return_value=None):
            self.command(1, READ, 0, 0)
        self.f.seal.renderer._raise(P, self.f.chain, 1)
        self.command(1, MISMATCH, 0, 0)

    def test_failed_raise_does_not_mean_no_open_numbers(self):
        self.f.reserve()
        with mock.patch.object(store_items, 'write_raise', side_effect=OSError):
            self.assertEqual(self.f.restart().state, 'not_served')
        self.command(1, READ, 0, 0)

    def test_second_answer_start(self):
        self.f.at_420()
        self.command(0, NONE, 0, 0)

    def question(self, numbers):
        stamp = datetime.fromtimestamp(self.f.item.fields['minted_at'] / 1000).astimezone()
        return ["Have you put example's store back from a backup since its current approval record started?",
                f"v3 recorded that start as {stamp:%Y-%m-%d %H:%M %Z}. "
                "If you cannot be sure for the whole time since then, stop here.",
                f"No discards example's unfinished approval changes ({numbers}).",
                "If you put the store back, or are not sure, stop here and leave example held.", PROMPT]

    def test_command_prints_mockup_question(self):
        self.f.start(mixed=True)
        self.assertEqual(self.command(0, PROMPT, 1, 0, decisions=['decline']),
                         self.question('numbers 1 to 2'))

    def test_check_refused_and_declined(self):
        self.f.start()
        for decision in ('interrupt', 'decline', 'refuse'):
            refused = decision == 'refuse'
            lines = self.command(int(refused), REFUSED if refused else PROMPT, 1, 0, decisions=[decision])
            self.assertEqual(lines, self.question('number 1') + ([REFUSED] if refused else []))

    def test_lost_reply_after_submit(self):
        self.f.start()
        self.command(1, LOST, 1, 1, lost=KeyboardInterrupt)
        self.assertEqual(len(self.f.answers()), 1)

    def test_starting_row_each_act(self):
        self.f.start()

        def nothing(writer, project, item, *, at_ms):
            [(i, project_id, subject, fields)] = self.starts()
            self.assertEqual(project_id, P)
            self.assertTrue(subject)
            self.assertEqual(fields, dict(command='resolve-reservation', scope='project <project>',
                                          started_at=at_ms, outcome='passed', principal='terminal'))
            self.assertIs(type(at_ms), int)
            return store_resolve.ResolveOutcome('nothing_open')
        with mock.patch.object(store_resolve, 'answer_no', nothing):
            self.command(0, NONE, 1, 1)

    def test_starting_row_raises_notice(self):
        self.f.start()
        self.command(0, DONE, 1, 1)
        with self.f.catalogue() as cat, cat:
            ingest.ingest_store_items(cat, 10000)
            with closing(cat.execute("SELECT texts FROM queue_items WHERE subkind='restore_command_started'")) as rows:
                [(texts,)] = rows.fetchall()
        self.assertTrue(json.loads(texts)['sentence'].endswith(
            " It answers No to the question about <project>'s unfinished changes and grants nothing. "
            "If it completes, it discards them, with a notice for each part v3 could read; "
            "otherwise nothing changes and <project> stays held."))

    def test_two_nos_on_one_project(self):
        self.f.start()
        with mock.patch.object(approvals, 'check_current', wraps=approvals.check_current) as check:

            def change():
                check.side_effect = approval_seal.SealUnusable('pointer_unset', None)
            self.command(1, MISMATCH, 1, 1, before=change)
        self.command(0, DONE, 1, 1)
        self.assertEqual(len({row[2] for row in self.starts()}), 2)
        self.assertEqual(len(self.f.answers()), 1)

    def test_outcome_lines(self):
        self.f.start(mixed=True)
        for kind, line, code in [('completed', DONE, 0), ('refused_mismatch', MISMATCH, 1),
                                 ('nothing_open', NONE, 0), ('commit_unknown', LOST, 1)]:
            with mock.patch.object(store_resolve, 'answer_no', return_value=store_resolve.ResolveOutcome(kind)):
                self.command(code, line, 1, 1)
        with mock.patch.object(store_resolve, 'answer_no', return_value=store_resolve.ResolveOutcome(
                'completed', 1000, tuple(range(1, 1001)))):
            self.command(0, 'Numbers ' + ', '.join(map(str, range(1, 1001))) +
                         ' were discarded without a notice, because v3 could not read them.', 1, 1)
        self.assertEqual(self.command(0, 'Number 2 was discarded without a notice, because v3 could not read it.',
                                      1, 1)[-2], DONE)

    def test_completed_after_failed_close(self):
        self.f.start()
        close = self.f.writer._close_handle

        def fail(conn):
            close(conn)
            raise OSError('close')

        def inject():
            self.enterContext(mock.patch.object(self.f.writer, "_close_handle", fail))
        self.command(0, DONE, 1, 1, before=inject)
        self.assertIn(P, self.f.writer._rollback_errors)

    def test_stale_answer_reread(self):
        self.f.start()
        current = self.f.read()
        newer = store_resolve.Question(current.raise_id + 1, current.chain_id, current.minted_at_ms, ({'number': 7},))
        stale = store_resolve.ResolveOutcome('not_this_question')
        for second, code, line in (
                (api_writer.WriterUnavailable('project_not_reservation_held'), 1, READ),
                (OSError(), 1, READ), (None, 0, NONE), (store_resolve.MismatchResult(), 1, MISMATCH),
                (current, 1, STALE), (newer, 1, STALE)):
            count = 2 if second is newer else 1
            with (mock.patch.object(store_resolve, 'question', side_effect=[current, second]) as read,
                  mock.patch.object(store_resolve, 'answer_no', return_value=stale) as answer):
                lines = self.command(code, line, count, count)
                self.assertEqual(read.call_count, 2)
                self.assertEqual([c.args[2] for c in answer.call_args_list],
                                 [current.raise_id, newer.raise_id][:count])
                if count == 2:
                    self.assertEqual(lines, self.question('number 1') + self.question('number 7') + [STALE])

    def test_fresh_check_declined(self):
        self.f.start()
        current = self.f.read()
        old = store_resolve.Question(current.raise_id + 1, current.chain_id, current.minted_at_ms,
                                     ({'number': 3},))
        for choice in ('decline', 'interrupt', 'refuse'):
            with mock.patch.object(store_resolve, 'question', side_effect=[old, current]):
                refused = choice == 'refuse'
                self.command(int(refused), REFUSED if refused else PROMPT, 2, 1, decisions=['ok', choice])
        with mock.patch.object(store_resolve, 'question', side_effect=[old, current]):
            self.command(0, DONE, 2, 2)

    def test_two_terminals_one_question(self):
        self.f.start()
        # The first command finishes while the second waits at its checked submit.

        def first():
            self.command(0, DONE, 1, 1)
        self.command(1, STALE, 1, 1, before=first, other_starts=1)
        self.assertEqual(len(self.f.answers()), 1)

    def test_rerun_after_lost_committed_reply(self):
        self.f.start()
        self.command(1, LOST, 1, 1, lost=api_client.EndpointUnavailable('unknown'))
        self.assertEqual(len(self.f.answers()), 1)
        self.assertEqual(self.f.outcome(self.f.writer).state, "served")
        self.assertIn(P, self.f.writer.served_projects())
        self.command(1, READ, 0, 0)
        self.assertEqual(self.f.restart().state, 'served')
        self.command(1, READ, 0, 0)
        with mock.patch.object(approval_seal, 'current_chain', return_value=None):
            self.assertEqual(self.f.restart().cause, 'pointer_unset')
            self.command(1, READ, 0, 0)

    def unknown(self, durable):
        self.f.start()
        self.f.writer.bind_service_owner(None, SimpleNamespace(attempt=None, admission_closed=False))
        commit = approvals.commit

        def fault(conn):
            if durable:
                commit(conn)
            raise OSError('commit result unavailable')

        with mock.patch.object(approvals, 'commit', fault):
            self.command(1, LOST, 1, 1)
        self.command(1, READ, 0, 0)
        self.assertEqual(len(self.f.answers()), int(durable))

    def test_rerun_after_unknown_commit(self):
        self.unknown(True)
        self.assertEqual(self.f.restart().state, 'served')
        self.assertIsNotNone(self.f.raises()[0].end_id)
        self.command(1, READ, 0, 0)

    def test_unknown_without_durable_answer(self):
        self.unknown(False)
        self.assertEqual(self.f.restart().cause, 'reservation_unresolved')
        self.assertEqual(self.f.read().raise_id, self.f.item.id)
        self.command(0, PROMPT, 1, 0, decisions=['decline'])

    def test_unknown_project_and_stopped_engine(self):
        self.f.start()
        self.assertEqual(self.command(1, 'Projects in this store: example', 0, 0, name='absent'),
                         ['No project named absent in this store. Nothing changed.', 'Projects in this store: example'])
        output = io.StringIO()
        group = store_cli.store_group(None, confirm_live=self.confirm, stdout=output)
        with mock.patch.object(store_cli, '_resolve_client', side_effect=api_client.EndpointUnavailable('not_performed')):
            self.assertEqual(adt_cli.main(['store', 'resolve-reservation', '--project', 'example'], groups=(group,)), 1)
        self.assertEqual(output.getvalue().splitlines(), ['I could not reach the engine. Nothing changed.',
                                                         'Run adt engine status, then run this command again.'])
        self.assertEqual(self.starts(), [])

    def test_interrupt_before_submit(self):
        self.f.start()
        with mock.patch.object(api_terminal.TerminalService, 'challenge', side_effect=KeyboardInterrupt):
            self.assertEqual(self.command(0, None, 0, 0), self.question('number 1')[:-1])
