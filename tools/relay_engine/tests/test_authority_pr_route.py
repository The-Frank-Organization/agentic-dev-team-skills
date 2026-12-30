"""Seat-session PR claim and slip requests on a served, sealed Store ledger."""

from contextlib import closing, contextmanager
from dataclasses import replace
from functools import wraps
from itertools import count
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from relay_engine import (
    api_protocol, api_service, api_sessions, api_wire, api_writer, approval_seal, approvals, errors,
    header, merges, restore_cancel, store_create, store_layout, store_steps, submit,
)
from relay_engine.tests import records_seal
from relay_engine.tests.test_api_service import P, admitted_store_fixture, runtime_home, wait_for_served


CLAIM = 'authority.pr-claim'
REQUEST = 'authority.pr-slip-request'


def both_commands(check):
    @wraps(check)
    def run(self):
        for operation in (CLAIM, REQUEST):
            with self.subTest(operation=operation):
                if operation == REQUEST:
                    # Each fault needs a new service, ledger and seal.
                    self.doCleanups()
                    self.setUp()
                self.prepare_notice_route()
                check(self, operation, self.claimed() if operation == REQUEST else None)
    return run


class TestAuthorityPrRoute(unittest.TestCase):
    def test_pr_claim_chain_missing_refused(self):
        self.assertEqual(self.rows('SELECT chain_id FROM approval_chains'), [])
        before = self.snapshot()
        self.assert_refusal(self.claim(), 'E-AUTHORITY-STORE-REVERTED')
        self.assertEqual(self.snapshot(), before)

    @staticmethod
    def finish_chainless_fixture(turns, project):
        def project_only(conns):
            name, created = conns['catalogue'].execute(
                'SELECT name, created_at FROM project_routes WHERE project_id=?',
                (project,)).fetchone()
            conns[project].execute('INSERT INTO projects (id,name,created_at) VALUES (?, ?, ?)',
                                   (project, name, created)).close()

        turns.run(store_steps.Declared('read', {project: 'created'}), project_only)
        turns.run(store_steps.Declared('written', {}),
                  lambda conns: store_layout.activate_project(conns['catalogue'], project))

    def setUp(self):
        runtime_home(self)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name) / 'store'
        self.clock = count(1_700_000_000_000)

        def seed(root):
            with closing(store_layout.open_ledger(root, P)) as conn, conn:
                conn.executemany(
                    'INSERT INTO team_instances (id,project_id,name,level,parent_instance_id,'
                    " opened_at,opened_by) VALUES (?, ?, ?, ?, ?, 1, 'operator')",
                    (('orch', P, 'root', 'orchestrator', None),
                     ('pair', P, 'pair', 'pair', 'orch'))).close()
                for seat, team, role in (('planner', 'pair', 'planner'),
                                         ('implementer', 'pair', 'implementer'),
                                         ('issuer', 'orch', 'orchestrator-planner'),
                                         ('reviewer', 'orch', 'orchestrator-reviewer')):
                    conn.execute(
                        "INSERT INTO seats VALUES (?, ?, ?, 'occupied')", (seat, team, role)).close()
                    conn.execute(
                        'INSERT INTO seat_occupants (id,seat_id,key_id,key_verifier,issued_at)'
                        " VALUES (?, ?, ?, 'fixture', 1)",
                        ('occupant-' + seat, seat, 'key-' + seat)).close()
                    conn.execute(
                        'INSERT INTO seat_sessions (id,seat_id,occupant_id,host,host_session_id,'
                        " generation,signed_in_at,last_seen_at) VALUES (?, ?, ?, 'codex', ?, 1, 1, 1)",
                        ('session-' + seat, seat, 'occupant-' + seat, 'host-' + seat)).close()
                conn.execute("INSERT INTO repositories VALUES ('repo', ?, 'repo')", (P,)).close()
                conn.execute(
                    'INSERT INTO bundles (id,project_id,team_instance_id,name,opened_by_special)'
                    " VALUES ('bundle', ?, 'pair', 'merge-work', 'operator')", (P,)).close()
                conn.execute(
                    "INSERT INTO branch_bindings VALUES ('repo', 'work', 'implementer', 'bundle', 1)"
                ).close()
                conn.commit()
                if not chainless:
                    records_seal.bind_existing_ledger(self, conn)

        chainless = self._testMethodName == 'test_pr_claim_chain_missing_refused'
        finish = self.finish_chainless_fixture if chainless else store_create.finish_creation
        with mock.patch.object(store_create, 'finish_creation', finish):
            admission = admitted_store_fixture(self.root, P, project_name='project', seed=seed)
        self.service = api_service.ApiService(str(self.root), clock=lambda: next(self.clock),
                                              admission=admission.receipt)
        self.addCleanup(self.service.stop)
        self.service.start()
        wait_for_served(self.service, P)
        self.writer = self.service.writer

    def ledger(self):
        return closing(store_layout.open_ledger(self.root, P))

    def rows(self, sql, args=()):
        with self.ledger() as conn, closing(conn.execute(sql, args)) as cursor:
            return cursor.fetchall()

    def change(self, sql, args=()):
        with self.ledger() as conn, conn:
            conn.execute(sql, args).close()

    def call(self, op, args, seat):
        with self.ledger() as conn:
            binding = api_sessions.current_binding(conn, 'session-' + seat)
        runtime, registry, ports = self.service.runtime, self.service.registry, self.service.operation_ports
        connected = api_protocol.dispatch_api(
            api_protocol.initial_connection_state(), api_wire.ApiRequest(
                '1', 'protocol.connect', {'supported': {'min': '3.0', 'max': '3.0'}}),
            runtime, registry, ports)
        reply = api_protocol.dispatch_api(replace(connected.state, binding=binding),
                                          api_wire.ApiRequest('2', op, args),
                                          runtime, registry, ports)
        self.assertFalse(reply.close, reply.response)
        return reply.response

    def claim(self, seat='planner', **args):
        supplied = {'repository_id': 'repo', 'pr': '24', 'head': 'a' * 40,
                    'head_branch': 'work', 'target_branch': 'v3'} | args
        return self.call(CLAIM, supplied, seat)

    def claimed(self, **args):
        response = self.claim(**args)
        self.assertIn('result', response, response)
        result = response['result']
        self.assertEqual(result['outcome'], 'claimed')
        return result['claim_id']

    def request(self, claim, seat='issuer'):
        response = self.call(REQUEST, {'claim_id': claim}, seat)
        self.assertIn('result', response, response)
        return response['result']

    def counts(self):
        return tuple(self.rows(f'SELECT count(*) FROM {table}')[0][0] for table in (
            'relays', 'verification_requests', 'merge_claims', 'merge_requests',
            'merge_intents', 'slips', 'authority_events'))

    def snapshot(self):
        with self.ledger() as conn:
            return tuple(conn.iterdump())

    def assert_refusal(self, response, engine_code):
        error = response['error']
        self.assertEqual(error['code'], 'E_API_ADMISSION', response)
        self.assertEqual(error['cause'], {
            'kind': 'command', 'engine_code': engine_code,
        }, response)

    def assert_internal(self, response):
        self.assertEqual(response['error']['code'], 'E_API_INTERNAL', response)
        self.assertEqual(response['error']['cause']['kind'], 'handler_fault', response)

    def test_pr_claim_records_causes_mapped(self):
        before = self.snapshot()
        for cause, code in (
            ('authority.store-reverted', 'E-AUTHORITY-STORE-REVERTED'),
            ('authority.counter-behind', 'E-AUTHORITY-STORE-REVERTED'),
            ('authority.reservation-unresolved', 'E-AUTHORITY-RESERVATION-UNRESOLVED'),
        ):
            with self.subTest(cause=cause):
                with mock.patch.object(approvals, '_check_current',
                                       side_effect=approvals.RecordsFault(cause)):
                    self.assert_refusal(self.claim(), code)
                self.assertEqual(self.snapshot(), before)
        self.claimed()

    def test_pr_slip_request_store_reverted_refused(self):
        claim = self.claimed()
        before = self.snapshot()
        with mock.patch.object(approvals, '_check_current',
                               side_effect=approvals.RecordsFault('authority.store-reverted')):
            self.assert_refusal(self.call(REQUEST, {'claim_id': claim}, 'issuer'),
                                'E-AUTHORITY-STORE-REVERTED')
        self.assertEqual(self.snapshot(), before)

    def test_pr_claim_unmapped_cause_stays_internal(self):
        before = self.snapshot()
        with mock.patch.object(approvals, '_check_current',
                               side_effect=approvals.RecordsFault('authority.transaction-required')):
            self.assert_internal(self.claim())
        self.assertEqual(self.snapshot(), before)

    def test_pr_claim_second_job_fault_keeps_close(self):
        old = self.claimed()
        original = self.writer.submit
        starts = []

        def run(project, job):
            starts.append(self.snapshot())
            if len(starts) == 2:
                with mock.patch.object(approvals, '_check_current',
                                       side_effect=approvals.RecordsFault('authority.store-reverted')):
                    return original(project, job)
            return original(project, job)

        with mock.patch.object(self.writer, 'submit', side_effect=run):
            self.assert_refusal(self.claim(head='b' * 40), 'E-AUTHORITY-STORE-REVERTED')
        self.assertEqual(self.rows('SELECT id,state,close_reason FROM merge_claims'),
                         [(old, 'closed', 'head-moved')])
        self.assertEqual(self.snapshot(), starts[1])

    def test_pr_claim_mapped_fault_commit_unknown_keeps_internal(self):
        before = self.snapshot()
        fault = approvals.RecordsFault('authority.store-reverted')
        for reason in ('commit_unknown', 'job_ended_transaction'):
            with self.subTest(reason=reason), mock.patch.object(
                self.writer, 'submit', return_value=api_writer.JobOutcome(False, fault, True, reason),
            ):
                self.assert_internal(self.claim())
        self.assertEqual(self.snapshot(), before)

    def test_pr_claim_rollback_failed_keeps_internal(self):
        before = self.snapshot()
        denied = []

        def authorizer(action, arg, *_):
            if action == sqlite3.SQLITE_TRANSACTION and arg == 'ROLLBACK':
                denied.append(True)
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        def fail(conn, *_args, **_kwargs):
            conn.set_authorizer(authorizer)
            raise approvals.RecordsFault('authority.store-reverted')

        with mock.patch.object(merges, 'claim_step', side_effect=fail):
            self.assert_internal(self.claim())
        self.assertTrue(denied)
        self.assertEqual(self.snapshot(), before)

    def test_pr_claim_real_counter_behind_refused(self):
        seal = approval_seal._installed()
        chain = seal.current_chain(P)
        number = seal.counter_head(P, chain) + 1
        self.change("INSERT INTO authority_events VALUES (?, ?, ?, 'void', '{}', 42)",
                    (P, chain, number))
        mark = seal.folder._item(P, chain, '.broken')
        self.assertFalse(mark.exists())
        before = self.snapshot()
        self.assert_refusal(self.claim(), 'E-AUTHORITY-STORE-REVERTED')
        first_mark = mark.read_bytes()
        self.assertEqual(json.loads(first_mark)['mark']['cause'], 'counter_behind')
        self.assert_refusal(self.claim(), 'E-AUTHORITY-STORE-REVERTED')
        self.assertEqual(mark.read_bytes(), first_mark)
        self.assertEqual(self.snapshot(), before)

    def test_pr_claim_conflict_outcome_on_wire(self):
        self.change("INSERT INTO bundles (id,project_id,team_instance_id,name,opened_by_special)"
                    " VALUES ('second',?,'pair','conflict','operator')", (P,))
        self.change("INSERT INTO branch_bindings VALUES ('repo','refs/heads/work','implementer','second',2)")
        before = self.snapshot()
        response = self.claim(head_branch='refs/heads/work')
        self.assertEqual(response.get('result'), {'outcome': 'head-branch-unbound'}, response)
        self.assertEqual(self.snapshot(), before)

    def merge_repository(self):
        from relay_engine.tests.test_merges import MERGE_REPOSITORY
        self.change("INSERT INTO repositories VALUES (?, ?, 'reviewed')", (MERGE_REPOSITORY, P))
        self.change("INSERT INTO branch_bindings VALUES (?, 'work', 'implementer', 'bundle', 1)",
                    (MERGE_REPOSITORY,))
        return MERGE_REPOSITORY

    def merge_row(self, claim):
        with self.ledger() as conn:
            conn.row_factory = sqlite3.Row
            return dict(conn.execute('SELECT * FROM merge_claims WHERE id=?', (claim,)).fetchone())

    def review(self, claim, key, line=None, verdict='approve'):
        from base64 import b64encode
        from relay_engine.tests.test_submit import draft
        data = draft(kind='REVIEW', to='pair.planner', parent=claim, verdict=verdict, merge_claim=line)
        return self.call('relay.submit', {'draft_base64': b64encode(data).decode(),
                                          'submission_key': key}, 'reviewer')

    def test_merge_ruling_broad_claim_without_waiver(self):
        from relay_engine import api_submit, claims
        from relay_engine.tests.test_merges import merge_line
        repo = self.merge_repository()
        full = self.claimed(repository_id=repo)
        reply = self.review(full, 'full', merge_line(full))
        self.assertIn('result', reply, reply)
        with self.ledger() as conn:
            self.assertEqual(claims.verification_state(conn, full), 'approved')

        short = self.claimed(repository_id=repo, pr='25', head='a' * 7)
        before = self.merge_row(short)
        self.assertEqual(tuple(before[k] for k in ('repository_id', 'pr', 'head', 'target_branch')),
                         (repo, 25, 'a' * 7, 'v3'))
        for code, line in [('E-FIELD-SHAPE', merge_line(short, pr=25, head='a' * 7)),
                           ('E-MERGE-CLAIM-MISMATCH', merge_line(short, pr=25)),
                           ('E-MERGE-CLAIM-REQUIRED', None)]:
            with self.subTest(code=code), mock.patch.object(
                    api_submit, 'map_refusal', wraps=api_submit.map_refusal) as mapped:
                response = self.review(short, code, line)
                self.assertIn('error', response, response)
                self.assertEqual(response['error']['cause'], {'kind': 'integrity', 'engine_code': code})
                if code == 'E-MERGE-CLAIM-MISMATCH':
                    self.assertEqual(mapped.call_args.args[0].params, {'line': 5, 'fields': 'head'})
        objection = self.review(short, 'object', verdict='must-revise')
        self.assertIn('result', objection, objection)
        self.assertEqual(self.merge_row(short), before)
        with self.ledger() as conn:
            self.assertEqual(claims.verification_state(conn, short), 'objected')
            now = next(self.clock)
            merges.pr_closed(conn, 'issuer', short, now)
        self.assertEqual(self.merge_row(short), before | dict(state='closed', close_reason='pr-closed',
                                                             closed_at=now))

    def test_merge_ruling_broad_claim_operator_go_ahead(self):
        repo = self.merge_repository()
        claim = self.claimed(repository_id=repo, head='a' * 7, target_branch='main')
        identity = (repo, 24, 'a' * 7, 'main')
        waiting = self.request(claim)
        self.assertEqual((waiting['decision'], waiting['code']), ('held', 'authority.operator-pending'))
        with self.ledger() as conn:
            result = merges.operator_go_ahead_without_review(
                conn, claim, *identity, 'pending', (), 'fixture waiver', 'operator',
                next(self.clock), surface='page', apply_key='short-waive')
        self.assertEqual(result.status, 'applied')
        self.assertEqual(self.rows('SELECT repository_id,pr,head,target_branch FROM merge_claims'
                                   ' WHERE id=?', (claim,)), [identity])

    def test_pr_claim_operation_files_claim(self):
        cid = self.claimed()
        self.assertEqual(self.rows(
            'SELECT repository_id,pr,head,target_branch,claimer_seat_id FROM merge_claims WHERE id=?',
            (cid,)), [('repo', 24, 'a' * 40, 'v3', 'planner')])
        self.assertEqual(self.rows(
            'SELECT request_relay_id,reviewer_seat_id FROM verification_requests WHERE claim_relay_id=?',
            (cid,)), [(cid, 'reviewer')])
        self.assertEqual(self.rows("SELECT kind,needs FROM relays WHERE id=?", (cid,)),
                         [('REVIEW', 'review')])
        self.assertEqual(len(self.rows("SELECT 1 FROM authority_events WHERE kind='claim-recorded'")), 1)

    def test_pr_claim_operation_refusals(self):
        def assert_refused(outcome, **args):
            before = self.counts()
            response = self.claim(**args)
            self.assertEqual(response.get('result'), {'outcome': outcome}, response)
            self.assertEqual(self.counts(), before)

        assert_refused('not-planner', seat='implementer')
        assert_refused('repository-unknown', repository_id='missing')
        assert_refused('head-branch-unbound', head_branch='missing')
        self.change("UPDATE seats SET state='stood-down' WHERE id='issuer'")
        assert_refused('no-orchestrator')
        self.change("UPDATE seats SET state='occupied' WHERE id='issuer'")
        directory_resolve = submit.TableDirectory.resolve

        def reject_address(directory, address, sender):
            if address == 'root.orchestrator-reviewer':
                raise header.AddressRefused('fixture rejects the recorded reviewer address')
            return directory_resolve(directory, address, sender)

        with mock.patch.object(submit.TableDirectory, 'resolve', reject_address):
            assert_refused('no-reviewer')
        # The current reviewer selector cannot emit the legacy withheld refusal.
        with mock.patch.object(merges, '_review_route',
                               side_effect=merges.MergeClaimRefused('reviewer-withheld')):
            assert_refused('reviewer-withheld')

    def test_pr_claim_head_moved_two_jobs(self):
        old = self.claimed()
        original = self.writer.submit
        observed = []

        def run(project, job):
            observed.append(self.rows('SELECT id,state,close_reason FROM merge_claims'))
            return original(project, job)

        with mock.patch.object(self.writer, 'submit', side_effect=run):
            new = self.claimed(head='b' * 40, target_branch='other')
        self.assertEqual(observed, [[(old, 'open', None)], [(old, 'closed', 'head-moved')]])
        self.assertEqual(self.rows('SELECT head,target_branch FROM merge_claims WHERE id=?', (new,)),
                         [('b' * 40, 'other')])

        observed.clear()
        def stop_between(project, job):
            if observed:
                raise api_writer.WriterUnavailable('fixture_stop_between_jobs')
            outcome = original(project, job)
            self.assertTrue(outcome.commit)
            observed.append(outcome)
            return outcome

        with mock.patch.object(self.writer, 'submit', side_effect=stop_between):
            response = self.claim(head='c' * 40)
        self.assertIn('error', response, response)
        self.assertEqual(self.rows(
            "SELECT state,close_reason FROM merge_claims WHERE id=?", (new,)), [('closed', 'head-moved')])
        self.assertEqual(self.rows("SELECT head FROM merge_claims WHERE state='open'"), [])

    def test_pr_claim_same_head_cut_two_jobs(self):
        old = self.claimed(target_branch='main')
        with self.ledger() as conn:
            restore_cancel.cancel_all(conn, P, 'fixture-restore', next(self.clock))
            restore_cancel.release(conn, P, 'operator', next(self.clock), surface='page')
        self.assertEqual(self.request(old)['decision'], 'held')
        with self.ledger() as conn:
            self.assertEqual(merges.operator_go_ahead_without_review(
                conn, old, 'repo', 24, 'a' * 40, 'main', 'pending', (), 'fixture waiver', 'operator',
                next(self.clock), surface='page', apply_key='fixture-waive').status, 'applied')
        original = self.writer.submit
        checkpoints = []

        def run(project, job):
            checkpoints.append(self.rows(
                'SELECT c.state,c.close_reason,s.state FROM merge_claims c '
                'JOIN slips s ON s.issued_in=c.id WHERE c.id=?', (old,)))
            return original(project, job)

        with mock.patch.object(self.writer, 'submit', side_effect=run):
            new = self.claimed(target_branch='other')
        self.assertNotEqual(new, old)
        self.assertEqual(checkpoints, [[('open', None, 'live')], [('closed', 'withdrawn', 'revoked')]])
        self.assertEqual(self.rows('SELECT head,target_branch,state FROM merge_claims WHERE id=?',
                                   (new,)), [('a' * 40, 'other', 'open')])

    def test_pr_claim_same_head_repeat(self):
        cid = self.claimed()
        before = self.counts()
        self.assertEqual(self.claimed(), cid)
        self.assertEqual(self.counts(), before)

    def test_pr_slip_request_operation(self):
        cid = self.claimed()
        before = self.counts()
        denied = self.request(cid, 'planner')
        self.assertEqual((denied['decision'], denied['code']), ('deny', 'authority.not-issuer'))
        self.assertNotIn('slip_id', denied)
        self.assertEqual(self.request('00000000-0000-4000-8000-000000000000'),
                         {'outcome': 'unknown-claim'})
        self.assertEqual(self.counts(), before)
        issued = self.request(cid)
        self.assertEqual((issued['decision'], issued['code'], issued['remedy']),
                         ('held', 'authority.verification-pending',
                          errors.authority_remedy('authority.verification-pending')))
        self.assertEqual(self.rows('SELECT slip_id FROM merge_intents WHERE claim_id=?',
                                   (cid,)), [(issued['slip_id'],)])
        held_claim = self.claimed(pr='25', target_branch='main')
        held = self.request(held_claim)
        self.assertEqual((held['decision'], held['code']), ('held', 'authority.operator-pending'))
        self.assertNotIn('slip_id', held)

        for pr, case in (('26', 'recorded reviewer stands down before request'),
                         ('27', 'recorded reviewer team closes before request')):
            with self.subTest(case=case):
                if pr == '27':
                    # Keep the issuer's team open while closing the reviewer's team.
                    with self.ledger() as conn, conn:
                        conn.execute(
                            'INSERT INTO team_instances (id,project_id,name,level,parent_instance_id,'
                            " opened_at,opened_by) VALUES ('review-team', ?, 'review',"
                            " 'orchestrator', NULL, 1, 'operator')", (P,)).close()
                        conn.execute(
                            "UPDATE seats SET team_instance_id='review-team', state='occupied'"
                            " WHERE id='reviewer'").close()
                        conn.execute(
                            "INSERT INTO reviewer_assignments VALUES (?, 'pair', 'reviewer', 1)",
                            (P,)).close()
                waiting = self.claimed(pr=pr, target_branch='v3')
                reviewer_sql = ('SELECT reviewer_seat_id, request_relay_id FROM verification_requests '
                                'WHERE claim_relay_id=?')
                self.assertEqual(self.rows(reviewer_sql, (waiting,)), [('reviewer', waiting)])
                if pr == '26':
                    self.change("UPDATE seats SET state='stood-down' WHERE id='reviewer'")
                else:
                    self.change("UPDATE team_instances SET closed_at=2 WHERE id='review-team'")
                    self.assertEqual(self.rows("SELECT state FROM seats WHERE id='reviewer'"),
                                     [('occupied',)])
                waiting_answer = self.request(waiting)
                self.assertEqual(waiting_answer, {
                    'decision': 'held', 'code': 'authority.operator-pending',
                    'remedy': errors.authority_remedy('authority.operator-pending'),
                })
                self.assertEqual(self.rows(reviewer_sql, (waiting,)), [('reviewer', waiting)])
                self.assertEqual(self.rows('SELECT claim_id FROM merge_requests WHERE claim_id=?',
                                           (waiting,)), [(waiting,)])
                self.assertEqual(self.rows('SELECT claim_id FROM merge_intents WHERE claim_id=?',
                                           (waiting,)), [])
                self.assertEqual(self.rows('SELECT id FROM slips WHERE issued_in=?', (waiting,)), [])
                with self.ledger() as conn:
                    self.assertIn(waiting, [item.claim_id for item in merges.operator_pending(conn, P)])

    def prepare_notice_route(self):
        # The embedded fixture has no foreground epoch or renderer. Use the
        # service writer's error path and acknowledge drains unless faulted.
        epoch = SimpleNamespace(attempt=None, admission_closed=False)
        self.enterContext(mock.patch.object(self.writer, '_epoch', epoch))
        self.enterContext(mock.patch.object(approval_seal._installed(), 'drain', return_value=None))

    def pr_call(self, operation, claim):
        if operation == CLAIM:
            return self.claim(pr='25')
        return self.call(REQUEST, {'claim_id': claim}, 'issuer')

    def assert_pr_result(self, response, operation, claim):
        self.assertIn('result', response)
        result = response['result']
        if operation == CLAIM:
            self.assertEqual(result['outcome'], 'claimed')
            self.assertEqual(self.rows('SELECT id FROM merge_claims WHERE pr=25'),
                             [(result['claim_id'],)])
        else:
            self.assertEqual((result['decision'], result['code']),
                             ('held', 'authority.verification-pending'))
            self.assertEqual(self.rows('SELECT claim_id FROM merge_requests'), [(claim,)])
            self.assertEqual(self.rows('SELECT claim_id, slip_id FROM merge_intents'),
                             [(claim, result['slip_id'])])

    def fail_after_reservation(self, operation, claim):
        record = approvals.record
        reserved = []

        def fail(conn, project, kind, payload, **kwargs):
            number = record(conn, project, kind, payload, **kwargs)
            reserved.append(number)
            raise RuntimeError('after the reservation')

        before = self.snapshot()
        with mock.patch.object(approvals, 'record', side_effect=fail):
            self.assert_internal(self.pr_call(operation, claim))
        self.assertEqual(len(reserved), 1)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.rows('SELECT id FROM merge_claims WHERE pr=25'), [])
        self.assertEqual(self.rows('SELECT claim_id FROM merge_requests'), [])
        if claim is not None:
            self.assertEqual(self.rows('SELECT id FROM merge_claims'), [(claim,)])
        entry, = self.open_entries(reserved[0])
        self.assertEqual((entry.number, entry.kind),
                         (reserved[0], 'claim-recorded' if operation == CLAIM else 'merge-requested'))
        self.assertEqual(entry.runtime_instance_id, approval_seal.runtime_instance_id())
        return entry

    def open_entries(self, first):
        return approval_seal.reservations_above(P, approval_seal.current_chain(P), first - 1)

    def assert_events(self, first, *kinds):
        self.assertEqual(self.rows(
            'SELECT number, kind FROM authority_events WHERE project_id=? AND chain_id=? '
            'AND number>=? ORDER BY number', (P, approval_seal.current_chain(P), first)),
            list(enumerate(kinds, first)))

    def assert_undone(self, *entries):
        rows = self.rows(
            'SELECT o.occasion, o.chain_id, o.runtime_instance_id, o.transaction_ordinal, '
            'e.number, e.kind, e.subject FROM lifecycle_outbox o LEFT JOIN lifecycle_outbox_events e '
            'ON e.project_id=o.project_id AND e.position=o.position '
            "WHERE o.project_id=? AND o.subkind='settlement_undone' ORDER BY o.position, e.event_index",
            (P,))
        self.assertEqual(rows, [
            ('running', approval_seal.current_chain(P), entry.runtime_instance_id,
             entry.transaction, entry.number, entry.kind, entry.subject) for entry in entries])

    @contextmanager
    def writer_results(self):
        # Observe the job before the route ends its custody of the token.
        run = self.writer._run_job
        results = []

        def capture(job, **kwargs):
            result, error = run(job, **kwargs)
            if not hasattr(job, 'custody'):
                return result, error
            token = job.custody.token
            with approvals._mark_mutex:
                mark = approvals._runtime_marks().get(token.ordinal)
                results.append((token, result, error, self.writer._active_request.committing,
                                mark.outcome if mark else None))
            return result, error

        with mock.patch.object(self.writer, '_run_job', side_effect=capture):
            yield results

    @both_commands
    def test_pr_route_keeps_undone_notice(self, operation, claim):
        entry = self.fail_after_reservation(operation, claim)
        self.assert_pr_result(self.pr_call(operation, claim), operation, claim)
        self.assert_events(entry.number, 'void', entry.kind)
        self.assert_undone(entry)

    @both_commands
    def test_reviewer_verdict_keeps_undone_notice(self, operation, claim):
        if claim is None:
            claim = self.claimed()
        entry = self.fail_after_reservation(operation, claim)
        response = self.review(claim, 'object', verdict='must-revise')
        self.assertIn('result', response)
        self.assert_events(entry.number, 'void', 'verification-objected')
        self.assert_undone(entry)

    @both_commands
    def test_pr_route_uses_complete_commit(self, operation, claim):
        with self.writer_results() as results, \
                mock.patch.object(approvals, 'commit', wraps=approvals.commit) as commit, \
                mock.patch.object(approval_seal, 'committed', wraps=approval_seal.committed) as signal:
            self.assert_pr_result(self.pr_call(operation, claim), operation, claim)
        (token, result, error, _, mark), = results
        self.assertIsNotNone(token)
        commit.assert_called_once_with(mock.ANY, transaction=token)
        self.assertIsNone(error)
        self.assertTrue(result.commit)
        signal.assert_called_once_with(P, approval_seal.current_chain(P))
        self.assertEqual(mark, 'committed')

    @both_commands
    def test_pr_route_refused_commit_writes_nothing(self, operation, claim):
        entry = self.fail_after_reservation(operation, claim)
        before = self.snapshot()
        fault = RuntimeError('notice storage refused')
        with self.writer_results() as results, mock.patch.object(
                approvals.lifecycle_outbox, 'append_settlement_row', side_effect=fault) as append:
            response = self.pr_call(operation, claim)
        append.assert_called_once()
        (_, result, error, committing, _), = results
        self.assertIsNone(result)
        self.assertIsInstance(error, approvals.CommitRefused)
        self.assertIs(error.__cause__, fault)
        self.assertFalse(committing)
        self.assert_internal(response)
        self.assertEqual(self.snapshot(), before)
        first, second = self.open_entries(entry.number)
        self.assertEqual(first, entry)
        self.assertEqual((second.kind, second.number), (entry.kind, entry.number + 1))
        self.assert_pr_result(self.pr_call(operation, claim), operation, claim)
        self.assert_events(entry.number, 'void', 'void', entry.kind)
        self.assert_undone(first, second)

    @both_commands
    def test_pr_route_failed_commit_stays_unknown(self, operation, claim):
        denied = []
        permit = self.writer._permit_commit

        def authorize(action, argument, *_):
            if action == sqlite3.SQLITE_TRANSACTION and argument == 'COMMIT' and not denied:
                denied.append(argument)
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        def arm():
            allowed = permit()
            self.writer._conn.set_authorizer(authorize)
            return allowed

        before = self.snapshot()
        with self.writer_results() as results, mock.patch.object(self.writer, '_permit_commit', side_effect=arm):
            self.assert_internal(self.pr_call(operation, claim))
        self.assertEqual(denied, ['COMMIT'])
        (_, result, error, committing, mark), = results
        self.assertIsNone(error)
        self.assertEqual((result.fault, result.indeterminate, committing), ('commit_unknown', True, True))
        self.assertIsInstance(result.value, sqlite3.DatabaseError)
        self.assertEqual(self.snapshot(), before)
        self.assert_pr_result(self.pr_call(operation, claim), operation, claim)
        self.assertEqual(mark, 'commit-raised')

    @both_commands
    def test_pr_route_drain_seal_fault_keeps_success(self, operation, claim):
        entry = self.fail_after_reservation(operation, claim)
        fault = approvals.SealUnusable('fixture', approval_seal.current_chain(P))
        with mock.patch.object(approval_seal, 'drain', side_effect=fault) as drain:
            response = self.pr_call(operation, claim)
        drain.assert_called_once_with(P, approval_seal.current_chain(P), through=entry.number + 1)
        self.assert_pr_result(response, operation, claim)
        self.assert_undone(entry)

    @both_commands
    def test_pr_route_drain_other_fault_is_unknown(self, operation, claim):
        entry = self.fail_after_reservation(operation, claim)
        fault = RuntimeError('drain interrupted')
        with self.writer_results() as results, mock.patch.object(
                approval_seal, 'drain', side_effect=fault) as drain:
            response = self.pr_call(operation, claim)
        drain.assert_called_once_with(P, approval_seal.current_chain(P), through=entry.number + 1)
        self.assert_internal(response)
        (_, result, error, _, mark), = results
        self.assertIsNone(error)
        self.assertEqual((result.fault, result.indeterminate, mark), ('commit_unknown', True, 'committed'))
        self.assertIs(result.value, fault)
        self.assert_events(entry.number, 'void', entry.kind)
        self.assert_undone(entry)
        before = self.snapshot()
        self.assert_pr_result(self.pr_call(operation, claim), operation, claim)
        self.assertEqual(self.snapshot(), before)

    def test_pr_claim_two_jobs_commit_separately(self):
        self.prepare_notice_route()
        old = self.claimed()
        entry = self.fail_after_reservation(CLAIM, old)
        commit = approvals.commit
        checkpoints = []

        def observe(conn, *, transaction):
            answer = commit(conn, transaction=transaction)
            checkpoints.append((transaction, self.rows('SELECT state FROM merge_claims ORDER BY head'),
                                self.rows("SELECT count(*) FROM lifecycle_outbox WHERE subkind='settlement_undone'")))
            return answer

        with self.writer_results() as results, mock.patch.object(approvals, 'commit', side_effect=observe):
            new = self.claimed(head='b' * 40)
        self.assertNotEqual(old, new)
        first, second = [row[0] for row in results]
        self.assertNotEqual(first, second)
        self.assertEqual(checkpoints, [(first, [('closed',)], [(1,)]),
                                       (second, [('closed',), ('open',)], [(1,)])])
        self.assert_events(entry.number, 'void', 'merge-claim-closed', 'claim-recorded')
        self.assert_undone(entry)

    def test_pr_claim_first_job_drain_fault(self):
        self.prepare_notice_route()
        old = self.claimed()
        entry = self.fail_after_reservation(CLAIM, old)
        with mock.patch.object(approval_seal, 'drain', side_effect=RuntimeError('close drain')) as drain:
            response = self.claim(head='b' * 40)
        drain.assert_called_once_with(P, approval_seal.current_chain(P), through=entry.number + 1)
        self.assert_internal(response)
        self.assertEqual(self.rows('SELECT id, state, close_reason FROM merge_claims'),
                         [(old, 'closed', 'head-moved')])
        self.assert_events(entry.number, 'void', 'merge-claim-closed')
        self.assert_undone(entry)
        new = self.claimed(head='b' * 40)
        self.assertEqual(self.rows('SELECT id, state FROM merge_claims ORDER BY head'),
                         [(old, 'closed'), (new, 'open')])
        self.assert_events(entry.number, 'void', 'merge-claim-closed', 'claim-recorded')
        self.assert_undone(entry)

    def test_pr_route_in_writer_turn(self):
        new_turn = approvals._new_turn
        original_trace = approvals._Transaction.observe
        observations = []
        traced = []
        probe = 'SELECT 1 /* writer records trace probe */'

        def trace(turn, sql):
            if sql == probe:
                traced.append(turn)
            original_trace(turn, sql)

        def observe(conn, *args, **kwargs):
            turn = new_turn(conn, *args, **kwargs)
            conn.execute(probe).close()
            observations.append((conn.in_transaction, kwargs.get('custody') is not None,
                                 approvals._current_turn(conn) is turn,
                                 any(observed is turn for observed in traced)))
            return turn

        def assert_no_trace():
            self.assertFalse(any(registered for _, _, _, registered in observations),
                             'records trace callback registered on the writer connection')

        with mock.patch.object(approvals._Transaction, 'observe', trace), \
                mock.patch.object(approvals, '_new_turn', side_effect=observe):
            claim = self.claim()
            assert_no_trace()
            self.assertIn('result', claim, claim)
            self.assertEqual(claim['result']['outcome'], 'claimed')
            cid = claim['result']['claim_id']
            response = self.call(REQUEST, {'claim_id': cid}, 'issuer')
            assert_no_trace()
            self.assertIn('result', response, response)
            answer = response['result']
            self.assertEqual((answer['decision'], answer['code']),
                             ('held', 'authority.verification-pending'))
            self.assertIn('slip_id', answer)
            self.assertEqual(observations, [(True, True, False, False), (True, True, False, False)])
            self.assertTrue(self.rows('SELECT 1 FROM merge_claims WHERE id=?', (cid,)))
            self.assertTrue(self.rows('SELECT 1 FROM merge_requests WHERE claim_id=?', (cid,)))

            # Exercise the no-holder path last on the same Store writer.
            observations.clear()
            record = approvals.record

            def record_without_holder(conn, project_id, kind, payload, **kwargs):
                if kind == 'claim-recorded':
                    kwargs.pop('custody', None)
                return record(conn, project_id, kind, payload, **kwargs)

            with mock.patch.object(approvals, 'record', side_effect=record_without_holder):
                self.claim(pr='28')
            self.assertEqual(observations, [(True, False, True, True)])
