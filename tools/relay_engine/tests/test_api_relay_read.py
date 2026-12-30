"""Signed relay reads over the API on disposable stores."""
import base64
from contextlib import closing
from dataclasses import fields
import itertools
from pathlib import Path
import sqlite3
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from relay_engine import api_keys, api_protocol, api_relay_reads, api_relay_reads_service
from relay_engine import api_sessions, api_submit, store_steps
from relay_engine import api_client, api_platform, api_registry, api_service, api_wire
from relay_engine import jcs, queries, store_layout
from relay_engine.api_relay_reads_service import RelayReadsService
from relay_engine.tests import relay_reads_fixtures as f
from relay_engine.tests.test_api_service import admitted_store_fixture, runtime_home, seed_service_store, wait_for_served
from relay_engine.tests.test_api_sessions import replace_on_connection
from relay_engine.tests.test_submit import draft

PROJECT = f.PROJECT
TEST_PROGRESS_S = 60
MAX_REQUEST = '18446744073709551615'
ENVELOPE_KEYS = ('handle', 'kind', 'sender', 'to', 'cc', 'subject', 'parent', 'parent_id',
                 'verdict', 'needs', 'created_at', 'imported')


class RelayReadTests(unittest.TestCase):
    def setUp(self):
        runtime_home(self)
        tmp = tempfile.TemporaryDirectory(prefix='relay-read-', dir='/tmp')
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.root = self.base / 'store'
        self.clock = itertools.count(1_700_000_010_000)
        self.keys = {}

    def start(self, *, seed=None, receipt=None, project='project'):
        def prepare(root):
            seed_service_store(root, self.keys, self.clock)
            if seed:
                with closing(store_layout.open_ledger(root, PROJECT)) as conn, conn:
                    conn.execute('BEGIN IMMEDIATE').close()
                    seed(conn)
        if receipt is None:
            receipt = admitted_store_fixture(self.root, PROJECT, project_name=project,
                                              seed=prepare).receipt
        self.service = api_service.ApiService(str(self.root),
                                              clock=lambda: next(self.clock), admission=receipt)
        self.addCleanup(self.service.stop)
        self.ready = api_client.read_ready_file(self.service.start())
        wait_for_served(self.service, PROJECT)
        acceptor = threading.Thread(target=self.service.serve_forever, name='relay-read-fixture')
        acceptor.start()

        service = self.service

        def stop_service():
            service.stop()
            acceptor.join(TEST_PROGRESS_S)
            self.assertFalse(acceptor.is_alive())

        self.addCleanup(stop_service)

    def client(self):
        client = api_client.ApiClient.open(self.ready)
        self.addCleanup(client.close)
        return client

    def sign_in(self, role, *, suffix='original'):
        client = self.client()
        key = api_client.SeatKey(**self.keys[role])
        self.success(client.sign_in(key, 'codex', f'test-{role}-{suffix}', f'sign-{suffix}'))
        return client

    def pinned(self, builder):
        item = builder(str(self.root))
        receipt = store_layout._decode_idle_receipt(
            self.root.with_name(self.root.name + '.idle-receipt').read_bytes())
        self.start(receipt=receipt)
        client = self.client()
        key = api_client.read_key_file(item.reader_key)
        self.success(client.call('session.resume', {
            'key_id': key.key_id, 'key_secret': key.key_secret,
            'session_id': item.reader_session_id,
        }))
        return client, item.relay_ids[0]

    def success(self, response):
        self.assertNotIsInstance(response, api_client.ApiErrorValue, response)
        return response

    def refuse(self, response, code, cause):
        self.assertIsInstance(response, api_client.ApiErrorValue)
        self.assertEqual((response.code, dict(response.cause)), (code, {'kind': cause}))

    def read(self, client, relay):
        return client.call('relay.read', {'relay_id': relay})

    def submit(self, client, content, key):
        return self.success(client.call('relay.submit', {
            'draft_base64': base64.b64encode(content).decode('ascii'),
            'submission_key': key,
        }))

    def write(self, fn):
        writer = self.service.writer
        return writer.submit_callee(PROJECT, SimpleNamespace(
            files=frozenset({writer.ledger_file(PROJECT)}), run=fn))

    def observe(self, fn):
        return self.service.writer.read(PROJECT, fn)

    def markers(self, relay, seat='implementer'):
        def state(conn):
            with (closing(conn.execute('SELECT opened_at FROM recipients WHERE relay_id=? AND seat_id=?',
                                       (relay, seat))) as opened,
                  closing(conn.execute('SELECT last_request_at FROM seat_activity WHERE seat_id=?',
                                       (seat,))) as activity):
                return opened.fetchone(), activity.fetchone()
        return self.observe(state)

    def clear_fixture_import_open(self, relay, seat):
        # Import archives recipients with a historical open. Start the refusal
        # witness with no open so an erroneous call to the opener is visible.
        def clear(conn):
            with closing(conn.execute(
                'UPDATE recipients SET opened_at=NULL WHERE relay_id=? AND seat_id=?',
                (relay, seat),
            )) as cursor:
                self.assertEqual(cursor.rowcount, 1)
        self.write(clear)

    def simple(self, body='sample café\n'):
        writer = self.sign_in('planner')
        reader = self.sign_in('implementer')
        relay = self.submit(writer, draft(to='platform.implementer', cc='operator',
                                         subject='ordinary', body=body), 'root')
        return reader, relay

    def add_team(self, conn, name):
        conn.execute("INSERT INTO team_instances (id,project_id,name,level,opened_at,opened_by)"
                     " VALUES (?,?,?,'pair',1,'operator')", (name, PROJECT, name)).close()
        conn.execute("INSERT INTO seats (id,team_instance_id,role,state)"
                     " VALUES (?,?,'planner','vacant')", (name + '-planner', name)).close()

    def require_findings(self):
        # On the baseline each new test must identify the missing operation.
        self.assertIn('relay.findings', [op.name for op in api_relay_reads.reads_definitions().operations])

    def finding_state(self):
        # Include every ledger table, even empty tables and delivery state.
        def snapshot(conn):
            tables = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            return {name: sorted(conn.execute('SELECT * FROM "' + name + '"').fetchall(), key=repr)
                    for name, in tables}
        return self.observe(snapshot)

    def findings(self, client, rid):
        before = self.finding_state()
        result = client.call('relay.findings', {'relay_id': rid})
        self.assertTrue(self.finding_state() == before, 'relay.findings changed the ledger')
        return result

    def finding_pair(self):
        pair = self.review_pair()
        reply = self.reply(pair)
        return pair['planner'], reply

    def expected_findings(self, reply):
        sender = 'platform.implementer@project'
        rid, handle = reply['relay_id'], reply['handle']
        bundle, = self.observe(lambda conn: conn.execute(
            'SELECT bundle_id FROM relays WHERE id=?', (rid,)).fetchone())
        raised = dict(raised_in=rid, raised_handle=handle, raiser=sender, last_transition='raised',
                      last_in=rid, last_handle=handle, last_seat=sender, status='open',
                      commit=None, reason=None)
        return dict(bundle_id=bundle, bundle_name='b1', through_handle=handle,
                    through_at=reply['created_at'], total='2', holding='1', rows=[
                        dict(raised, handle='1', severity='blocking', holds='true', summary='a', check='2'),
                        dict(raised, handle='2', severity='advisory', holds='false', summary='b', check=None)])

    def test_findings_reader_not_recipient(self):
        self.require_findings()

        seed = seed_service_store

        def provision(root, keys, tick):
            seed(root, keys, tick)
            with (closing(store_layout.open_ledger(root, PROJECT)) as conn, conn,
                  closing(store_layout.open_catalogue(root)) as catalogue, catalogue):
                conn.execute('BEGIN IMMEDIATE').close()
                for team in ('observer', 'copy'):
                    self.add_team(conn, team)
                    conn.execute("INSERT INTO seats (id,team_instance_id,role,state)"
                                 " VALUES (?,?,'reviewer','vacant')", (team, team)).close()
                    kid, secret = api_keys.issue_occupant_key(conn, team, next(tick))
                    keys[team] = dict(key_id=kid, key_secret=secret)
                    store_layout.add_key_route(catalogue, kid, PROJECT, next(tick))

        with patch(__name__ + '.seed_service_store', side_effect=provision):
            pair = self.review_pair()
        readers = [self.sign_in(team) for team in ('observer', 'copy')]
        reply = self.submit(pair['implementer'], draft(kind='REVIEW', to='platform.planner',
            cc='copy.reviewer', parent='#' + pair['request']['handle'], verdict='must-revise',
            refs=pair['refs'], findings=('blocking 2 a', 'advisory b')), 'reply')
        rid = reply['relay_id']
        self.write(lambda conn: conn.execute(
            "UPDATE team_instances SET closed_at=? WHERE id='team'", (next(self.clock),)).close())
        self.assertEqual(self.observe(lambda conn: conn.execute(
            "SELECT seat_id, role FROM recipients WHERE seat_id IN ('observer','copy')"
        ).fetchall()), [('copy', 'cc')])
        self.assertIsNotNone(self.observe(lambda conn: conn.execute(
            "SELECT closed_at FROM team_instances WHERE id='team'").fetchone()[0]))
        expected = self.expected_findings(reply)
        for reader in readers:
            self.assertEqual(self.findings(reader, rid), expected)

    def test_findings_change_nothing(self):
        self.require_findings()
        reader, reply = self.finding_pair()
        rid = reply['relay_id']
        self.assertEqual(self.markers(rid, 'planner')[0], (None,))
        self.clock = itertools.count(1_800_000_000_000)
        self.assertEqual(self.findings(reader, rid), self.expected_findings(reply))
        self.assertEqual(self.markers(rid, 'planner')[0], (None,))
        self.refuse(self.findings(reader, 'absent'), 'E_API_NOT_FOUND', 'relay_unknown')
        self.refuse(self.findings(self.client(), rid), 'E_API_AUTH', 'not_signed_in')
        self.write(lambda conn: conn.execute(
            'DELETE FROM finding_events WHERE finding_id=(SELECT id FROM findings WHERE handle=1)').close())
        self.refuse(self.findings(reader, rid), 'E_API_INTERNAL', 'handler_fault')
        self.assertEqual(self.markers(rid, 'planner')[0], (None,))

    def test_findings_empty_is_complete(self):
        self.require_findings()
        self.start()
        reader, relay = self.simple()
        rid = relay['relay_id']
        bundle, = self.observe(lambda conn: conn.execute(
            'SELECT bundle_id FROM relays WHERE id=?', (rid,)).fetchone())
        self.assertIsNotNone(bundle)
        self.assertEqual(self.findings(reader, rid), dict(
            bundle_id=bundle, bundle_name='b1', through_handle=relay['handle'],
            through_at=relay['created_at'], total='0', holding='0', rows=[]))

    def test_findings_refusals(self):
        self.require_findings()
        reader, reply = self.finding_pair()
        rid = reply['relay_id']
        self.refuse(self.findings(reader, 'absent'), 'E_API_NOT_FOUND', 'relay_unknown')
        self.refuse(self.findings(self.client(), rid), 'E_API_AUTH', 'not_signed_in')
        empty, = self.observe(lambda conn: conn.execute(
            'SELECT id FROM relays ORDER BY handle LIMIT 1').fetchone())
        self.write(lambda conn: conn.execute(
            'UPDATE relays SET bundle_id=NULL WHERE id=?', (empty,)).close())
        self.assertEqual(self.findings(reader, empty), api_client.ApiErrorValue(
            'E_API_ADMISSION', 'admission', dict(kind='command', engine_code='E-AUTHORITY-NO-BUNDLE'),
            'check_command'))
        self.write(lambda conn: conn.execute(
            "UPDATE finding_events SET reason='invalid' WHERE transition='raised'").close())
        self.refuse(self.findings(reader, rid), 'E_API_INTERNAL', 'handler_fault')
        for cause in ('session_not_current', 'key_replaced', 'seat_stood_down'):
            with self.subTest(cause=cause):
                self.root = self.base / cause
                self.start()
                client, relay = self.simple()
                if cause == 'session_not_current':
                    self.sign_in('implementer', suffix='newer')
                elif cause == 'key_replaced':
                    def replace(conn):
                        with conn:
                            conn.execute('BEGIN IMMEDIATE').close()
                            replace_on_connection(conn, 'implementer', next(self.clock))
                    self.write(replace)
                else:
                    self.write(lambda conn: conn.execute(
                        "UPDATE seats SET state='stood-down' WHERE id='implementer'").close())
                with patch.object(queries, 'bundle_findings', wraps=queries.bundle_findings) as query:
                    self.refuse(self.findings(client, relay['relay_id']), 'E_API_AUTH', cause)
                    query.assert_not_called()

    def test_findings_stopped_after_resume(self):
        self.require_findings()
        self.start()
        _, relay = self.simple()
        sid, = self.observe(lambda conn: conn.execute(
            "SELECT id FROM seat_sessions WHERE seat_id='implementer' AND ended_at IS NULL").fetchone())
        resumed = self.client()
        self.success(resumed.call('session.resume', dict(self.keys['implementer'], session_id=sid)))
        binding = self.observe(lambda conn: api_sessions.current_binding(conn, sid))
        writer = self.service.writer
        self.assertEqual(writer.request_project_stop(PROJECT, 'operator'), 'stopped')
        with writer._changed:
            self.assertTrue(writer._changed.wait_for(
                lambda: PROJECT not in writer._served and PROJECT not in writer._pending_project_stop
                and PROJECT not in writer._closing_projects, TEST_PROGRESS_S))
        entered = []
        read = writer.read_declared

        def trace(declared, callback):
            def record(conns):
                conn = conns[PROJECT]
                entered.append((declared, conn.in_transaction, api_sessions.current_binding(conn, sid)))
                return callback(conns)
            return read(declared, record)

        with (patch.object(writer, 'read_declared', side_effect=trace),
              patch.object(queries, 'bundle_findings', wraps=queries.bundle_findings) as query):
            result = resumed.call('relay.findings', {'relay_id': relay['relay_id']})
        self.assertEqual(entered, [(store_steps.Declared(None, {PROJECT: 'read'}), True, binding)])
        self.refuse(result, 'E_API_UNAVAILABLE', 'runtime_not_ready')
        query.assert_not_called()

    def too_large(self, refusal):
        self.assertEqual(refusal, api_client.ApiErrorValue(
            'E_API_UNAVAILABLE', 'unavailable', {'kind': 'findings_too_large'}, 'ask_top_seat'))

    def test_findings_row_limit(self):
        self.require_findings()
        pair = self.review_pair()
        reader, reply = pair['planner'], self.reply(pair)
        rid = reply['relay_id']
        change = self.submit(pair['implementer'], draft(
            to='platform.planner', parent=rid, resolves=('F1 withdrawn obsolete',)), 'withdraw')
        # Exercise both 200-character fields at four UTF-8 bytes per character.
        large = '\U0001f34e' * 200

        def fill(conn, count, text):
            with conn:
                conn.execute('BEGIN IMMEDIATE').close()
                conn.execute('DELETE FROM finding_events').close()
                conn.execute('DELETE FROM findings').close()
                conn.executemany(
                    'INSERT INTO findings (id,handle,project_id,bundle_id,raised_in,raiser_seat_id,'
                    'severity,check_edge_id,summary,status,reason,resolved_in)'
                    " SELECT ?,?,project_id,bundle_id,id,sender_seat_id,'blocking',"
                    " (SELECT id FROM edges WHERE from_relay_id=relays.id AND kind='ref' AND ordinal=2),"
                    " ?,'withdrawn',?,? FROM relays WHERE id=?",
                    [(str(n), n, text, text, change['relay_id'], rid) for n in range(1, count + 1)]).close()
                conn.execute("INSERT INTO finding_events (finding_id,relay_id,transition,from_status,"
                             "to_status,at) SELECT id,raised_in,'raised','open','open',? FROM findings",
                             (int(reply['created_at']),)).close()
                conn.execute("INSERT INTO finding_events (finding_id,relay_id,transition,from_status,"
                             "to_status,reason,at) SELECT id,resolved_in,'withdrawn','open','withdrawn',"
                             "reason,? FROM findings", (int(change['created_at']),)).close()

        self.write(lambda conn: fill(conn, 2048, large))
        complete = self.success(self.findings(reader, rid))
        self.assertEqual((complete['total'], complete['holding']), ('2048', '0'))
        self.assertEqual([r['handle'] for r in complete['rows']], [str(i) for i in range(1, 2049)])
        self.assertTrue(all((r['summary'], r['reason'], r['check'], r['holds']) ==
                            (large, large, '2', 'false') for r in complete['rows']))
        self.write(lambda conn: fill(conn, 2049, 'x'))
        # Observe the service answer before the transport validates or encodes it.
        sid, = self.observe(lambda conn: conn.execute(
            "SELECT id FROM seat_sessions WHERE seat_id='planner' AND ended_at IS NULL").fetchone())
        binding = self.observe(lambda conn: api_sessions.current_binding(conn, sid))
        service = RelayReadsService(api_submit.ServiceContext(
            self.service.writer, lambda: next(self.clock), str(self.root)))
        statements = []
        query = queries.bundle_findings

        def observe_sql(conn, project, relay):
            conn.set_trace_callback(statements.append)
            try:
                return query(conn, project, relay)
            finally:
                conn.set_trace_callback(None)

        before = self.finding_state()
        with patch.object(queries, 'bundle_findings', side_effect=observe_sql):
            result = service.findings({'relay_id': rid}, binding)
        self.assertTrue(self.finding_state() == before)
        self.assertEqual(result, api_protocol.ComponentRefusal('E_API_UNAVAILABLE', 'findings_too_large'))
        self.assertTrue(any('count(' in s.lower() for s in statements))
        self.assertFalse(any('finding_events' in s.lower() for s in statements))
        self.too_large(self.findings(reader, rid))

    def test_findings_frame_limit(self):
        self.require_findings()
        reader, reply = self.finding_pair()
        rid = reply['relay_id']
        expected = self.expected_findings(reply)
        envelope = {'request_id': MAX_REQUEST, 'result': expected}
        registry = api_platform.build_platform().registry
        frame = api_wire.encode_api_response(envelope, registry, 'relay.findings', None)
        size = len(jcs.jcs_encode(envelope))
        self.assertEqual(len(frame), size + 4)
        self.assertLess(size, api_wire.MAX_API_FRAME)
        with patch.object(api_relay_reads_service, 'MAX_API_FRAME', size):
            self.assertEqual(self.findings(reader, rid), expected)
        with patch.object(api_relay_reads_service, 'MAX_API_FRAME', size - 1):
            self.too_large(self.findings(reader, rid))

    def test_read_to_reader_opens_once(self):
        self.start()
        client, relay = self.simple()
        rid = relay['relay_id']
        self.assertEqual(self.markers(rid), ((None,), None))
        first = self.success(self.read(client, rid))
        self.assertEqual(base64.b64decode(first['body_base64']), 'sample café\n'.encode())
        self.assertEqual(set(first), {'relay_id', 'envelope', 'body_base64', 'unopened', 'refs', 'findings'})
        self.assertEqual(set(first['envelope']), set(ENVELOPE_KEYS))
        self.assertEqual(first['envelope'], {
            'handle': relay['handle'], 'kind': 'SITREP', 'sender': 'platform.planner@project',
            'to': ['platform.implementer@project'], 'cc': ['operator'], 'subject': 'ordinary',
            'parent': None, 'parent_id': None, 'verdict': None, 'needs': 'none',
            'created_at': relay['created_at'], 'imported': 'false',
        })
        opened, _ = self.markers(rid)
        self.assertIsNotNone(opened[0])
        self.success(self.read(client, rid))
        self.assertEqual(self.markers(rid)[0], opened)

    def test_read_self_selection_keeps_local_wire_answer_and_skips_transfer(self):
        self.start()
        self.assertIsInstance(self.service.operation_ports['relay.read'].reads, RelayReadsService)
        reader, relay = self.simple()
        rid = relay['relay_id']
        previous = self.success(self.read(reader, rid))
        with patch.object(self.service.writer, 'submit_transfer') as transfer:
            selected = self.success(reader.call(
                'relay.read', {'relay_id': rid, 'source_project': 'project'}))
        self.assertEqual(jcs.jcs_encode(selected), jcs.jcs_encode(previous))
        transfer.assert_not_called()

    def test_read_review_pointers_readable(self):
        self.start()
        writer, reader = self.sign_in('planner'), self.sign_in('implementer')
        ids = []
        for index in range(3):
            ancestor = self.submit(writer, draft(to='platform.implementer',
                parent='#' + ids[-1]['handle'] if ids else None), f'ancestor-{index}')
            ids.append(ancestor)
        request = self.submit(writer, draft(kind='REVIEW', to='platform.implementer',
            needs='review', parent='#' + ids[-1]['handle']), 'request')
        result = self.success(self.read(reader, request['relay_id']))
        self.assertEqual(result['unopened'], [
            {'relay_id': row['relay_id'], 'handle': row['handle']} for row in ids])
        for pointer in result['unopened']:
            self.assertEqual(self.success(self.read(reader, pointer['relay_id']))['relay_id'],
                             pointer['relay_id'])

    def test_read_unknown_relay(self):
        self.start()
        client, relay = self.simple()
        snapshot = self.write(lambda conn: conn.total_changes)
        self.refuse(self.read(client, 'missing'), 'E_API_NOT_FOUND', 'relay_unknown')
        self.assertEqual(self.write(lambda conn: conn.total_changes), snapshot)
        self.assertEqual(self.markers(relay['relay_id']), ((None,), None))

    def test_read_unsigned_not_signed_in(self):
        self.start()
        _, relay = self.simple()
        rid = relay['relay_id']
        self.refuse(self.read(self.client(), rid), 'E_API_AUTH', 'not_signed_in')
        self.assertEqual(self.markers(rid), ((None,), None))

    def test_read_stale_binding_refused(self):
        for cause in ('key_replaced', 'seat_stood_down', 'session_not_current', 'current'):
            with self.subTest(cause=cause):
                self.root = self.base / cause
                self.start()
                client, relay = self.simple()
                rid = relay['relay_id']
                if cause == 'key_replaced':
                    def replace(conn):
                        with conn:
                            conn.execute('BEGIN IMMEDIATE').close()
                            replace_on_connection(conn, 'implementer', next(self.clock))
                    self.write(replace)
                elif cause == 'seat_stood_down':
                    def stand_down(conn):
                        conn.execute("UPDATE seats SET state='stood-down' WHERE id='implementer'").close()
                    self.write(stand_down)
                elif cause == 'session_not_current':
                    self.sign_in('implementer', suffix='newer')
                if cause == 'current':
                    self.success(self.read(client, rid))
                    self.assertIsNotNone(self.markers(rid)[0][0])
                else:
                    refused = self.read(client, rid)
                    self.assertEqual(self.markers(rid), ((None,), None))
                    self.refuse(refused, 'E_API_AUTH', cause)
                    self.refuse(self.read(client, rid), 'E_API_AUTH', 'not_signed_in')

    def test_read_again_same_answer(self):
        self.start()
        reader, relay = self.simple()
        rid = relay['relay_id']
        first = self.success(self.read(reader, rid))
        first_open, first_activity = self.markers(rid)
        self.assertEqual(first_open, first_activity)
        second = self.success(self.read(reader, rid))
        second_open, second_activity = self.markers(rid)
        self.assertEqual(first, second)
        self.assertEqual(first_open, second_open)
        self.assertGreater(second_activity[0], first_activity[0])

    def test_read_imported_metadata_over_bound(self):
        ids = []

        def seed(conn):
            for index in range(2048):
                self.add_team(conn, f'group-{index:04d}')
            base = ('implementer',)
            others = tuple(f'group-{index:04d}-planner' for index in range(2048))
            for subject, parties in (('s' * 16385, base), ('s', base + others),
                                     ('s' * 16384, base), ('s', base + others[:-1])):
                ids.append(f._import(conn, next(self.clock), subject, parties))
        self.start(seed=seed)
        client = self.sign_in('implementer')
        for rid in ids[:2]:
            self.clear_fixture_import_open(rid, 'implementer')
            self.refuse(self.read(client, rid), 'E_API_INTERNAL', 'handler_fault')
            self.assertEqual(self.markers(rid), ((None,), None))
        self.assertEqual(len(self.success(self.read(client, ids[2]))['envelope']['subject']), 16384)
        self.assertEqual(len(self.success(self.read(client, ids[3]))['envelope']['to']), 2048)
        writer = self.sign_in('planner')
        to = ', '.join(['platform.implementer'] + [f'group-{i:04d}.planner' for i in range(64)])
        live = self.submit(writer, draft(to=to), 'many')
        self.assertEqual(len(self.success(self.read(client, live['relay_id']))['envelope']['to']), 65)

    def test_read_live_request_at_caps(self):
        client, rid = self.pinned(f.live_request_store)
        result = self.success(self.read(client, rid))
        self.assertEqual(len(result['unopened']), 255)
        self.assertEqual(len(base64.b64decode(result['body_base64'])), f.BODY_BYTES)
        self.assertGreater(len(result['refs']), 0)
        self.assertEqual(result['findings'], [])

    def test_read_live_reply_at_caps(self):
        client, rid = self.pinned(f.live_reply_store)
        result = self.success(self.read(client, rid))
        self.assertEqual(len(base64.b64decode(result['body_base64'])), f.BODY_BYTES)
        self.assertGreater(len(result['refs']), 0)
        self.assertEqual(len(result['findings']), 200)
        self.assertEqual(result['unopened'], [])

    def test_read_import_at_value_bounds(self):
        client, rid = self.pinned(f.import_bound_store)
        result = self.success(self.read(client, rid))
        self.assertEqual(len(base64.b64decode(result['body_base64'])), f.IMPORT_BYTES)
        envelope = result['envelope']
        self.assertEqual(envelope['subject'], f.IMPORT_SUBJECT)
        self.assertEqual(envelope['sender'], 'operator')
        for role, field in (('planner', 'to'), ('implementer', 'cc')):
            self.assertEqual(envelope[field], [f'{f._team(i)}.{role}@{f.PROJECT_NAME}'
                                               for i in range(2048)])

    def test_read_body_over_bound_refused(self):
        client, rid = self.pinned(f.import_over_body_store)
        self.clear_fixture_import_open(rid, f._seat(0, 'planner'))
        self.refuse(self.read(client, rid), 'E_API_INTERNAL', 'handler_fault')
        self.assertEqual(self.markers(rid, f._seat(0, 'planner')), ((None,), None))

    def boundary_candidate(self, relay_id, extra=0):
        targets = ['x'] * 4096
        result = {'relay_id': relay_id, 'envelope': {
            'handle': '1', 'kind': 'SITREP', 'sender': 'operator',
            'to': targets[:2048], 'cc': targets[2048:], 'subject': '',
            'parent': None, 'parent_id': None, 'verdict': None, 'needs': 'none',
            'created_at': '1', 'imported': 'true',
        }, 'body_base64': '', 'unopened': [], 'refs': [], 'findings': []}
        body_width = 4 * ((f.IMPORT_BYTES + 2) // 3)
        delta = (api_wire.MAX_API_FRAME + extra - body_width -
                 len(jcs.jcs_encode({'request_id': MAX_REQUEST, 'result': result})))
        for index in range(len(targets)):
            if not delta:
                break
            count = min(255, delta // 6)
            if count:
                targets[index] += chr(1) * count
                delta -= count * 6
            else:
                targets[index] += 'x' * delta
                delta = 0
        self.assertEqual(delta, 0)
        result['envelope']['to'] = targets[:2048]
        result['envelope']['cc'] = targets[2048:]
        return result

    def test_answer_size_matches_jcs_at_frame(self):
        from relay_engine.api_relay_reads_service import answer_size
        registry = api_platform.build_platform().registry
        body = base64.b64encode(b'b' * f.IMPORT_BYTES).decode('ascii')
        for extra in (0, 1):
            with self.subTest(extra=extra):
                candidate = self.boundary_candidate('relay', extra)
                answer = {'request_id': MAX_REQUEST, 'result': candidate | {'body_base64': body}}
                valid = api_registry.validate_operation_result(registry, 'relay.read', answer['result'], None)
                self.assertIsInstance(valid, api_registry.ValidatedResult)
                measured = len(jcs.jcs_encode(answer))
                self.assertEqual(measured, api_wire.MAX_API_FRAME + extra)
                self.assertEqual(answer_size(candidate, f.IMPORT_BYTES), measured)
                if extra:
                    with self.assertRaises(api_wire.ApiFrameError):
                        api_wire.encode_api_response(answer, registry, 'relay.read', None)
                else:
                    self.assertEqual(len(api_wire.encode_api_response(answer, registry, 'relay.read', None)),
                                     measured + 4)

    def test_over_frame_values_never_open(self):
        from relay_engine import api_relay_reads_service as service
        self.start()
        client, relay = self.simple()
        rid = relay['relay_id']
        oversized = self.boundary_candidate(rid, 1)
        opener = Mock(wraps=queries.read)
        job = service.RelayReadJob

        def inject(*args, **kwargs):
            return job(*args, **kwargs, values=lambda *_: service.ReadCandidate(oversized, f.IMPORT_BYTES),
                       opener=opener)
        with patch.object(service, 'RelayReadJob', side_effect=inject):
            refused = self.read(client, rid)
        opener.assert_not_called()
        self.refuse(refused, 'E_API_INTERNAL', 'handler_fault')
        self.assertEqual(self.markers(rid), ((None,), None))

    def review_pair(self):
        self.start(seed=lambda conn: self.add_team(conn, 'closed'))
        planner, implementer = self.sign_in('planner'), self.sign_in('implementer')
        oldest = self.submit(planner, draft(to='platform.implementer'), 'oldest')
        ancestor = self.submit(planner, draft(to='platform.implementer',
            parent='#' + oldest['handle']), 'ancestor')
        evidence = self.base / 'check'
        evidence.write_text('FAILED\n')
        refs = ('#' + oldest['handle'], 'file:' + str(evidence))
        request = self.submit(planner, draft(kind='REVIEW', needs='review',
            to='platform.implementer', cc='closed.planner, operator',
            parent='#' + ancestor['handle'], refs=refs), 'request')
        opened = {
            'planner': planner, 'implementer': implementer, 'oldest': oldest,
            'ancestor': ancestor, 'request': request, 'refs': refs,
        }
        return opened

    def reply(self, pair):
        return self.submit(pair['implementer'], draft(kind='REVIEW', to='platform.planner',
            cc='closed.planner, operator', parent='#' + pair['request']['handle'],
            verdict='must-revise', refs=pair['refs'], findings=('blocking 2 a', 'advisory b')), 'reply')

    def close_team(self):
        def close(conn):
            conn.execute("UPDATE team_instances SET closed_at=? WHERE id='closed'",
                         (next(self.clock),)).close()
        self.write(close)

    def test_read_refs_and_findings(self):
        pair = self.review_pair()
        reply = self.reply(pair)
        rid = reply['relay_id']
        self.submit(pair['planner'], draft(kind='REVIEW-FOLD', to='platform.implementer',
                    parent='#' + reply['handle'], fixes=('F1 ' + 'c' * 40,)), 'fold')
        engine = self.write(lambda conn: queries.read(conn, rid, 'planner', next(self.clock)))
        self.assertEqual(engine.refs, (queries.RefLine(1, pair['refs'][0]),
                                       queries.RefLine(2, pair['refs'][1])))
        self.assertEqual(engine.findings, (queries.RaisedFinding(1, 'blocking', 'fixed', 'a', 2),
                                           queries.RaisedFinding(2, 'advisory', 'open', 'b', None)))
        answer = self.success(self.read(pair['planner'], rid))
        self.assertEqual(answer['refs'], [{'ordinal': str(line.ordinal), 'spelling': line.spelling}
                                          for line in engine.refs])
        self.assertEqual(answer['findings'], [
            {'handle': str(item.handle), 'severity': item.severity, 'status': item.status,
             'summary': item.summary, 'check': None if item.check is None else str(item.check)}
            for item in engine.findings])

    def compare_answered(self, relay, seat, reader):
        from relay_engine.api_relay_reads_service import read_candidate
        rid = relay['relay_id']
        self.close_team()
        candidate = self.observe(lambda conn: read_candidate(conn, rid, seat))
        answer = self.success(self.read(reader, rid))
        self.assertEqual(tuple(candidate.result['envelope']), ENVELOPE_KEYS)
        self.assertEqual(candidate.result, answer | {'body_base64': ''})
        self.assertEqual(candidate.body_bytes, len(base64.b64decode(answer['body_base64'])))
        self.assertEqual(answer['envelope']['cc'], ['closed.planner@project', 'operator'])
        return answer

    def test_checked_values_equal_answered_request(self):
        pair = self.review_pair()
        answer = self.compare_answered(pair['request'], 'implementer', pair['implementer'])
        self.assertEqual(answer['envelope']['to'], ['platform.implementer@project'])
        self.assertEqual(answer['unopened'], [
            {key: pair[which][key] for key in ('relay_id', 'handle')}
            for which in ('oldest', 'ancestor')])
        self.assertEqual([ref['spelling'] for ref in answer['refs']], list(pair['refs']))
        self.assertEqual(answer['findings'], [])

    def test_checked_values_equal_answered_reply(self):
        pair = self.review_pair()
        answer = self.compare_answered(self.reply(pair), 'planner', pair['planner'])
        self.assertEqual(answer['envelope']['to'], ['platform.planner@project'])
        self.assertEqual(answer['unopened'], [])
        self.assertEqual([ref['spelling'] for ref in answer['refs']], list(pair['refs']))
        self.assertEqual([item['summary'] for item in answer['findings']], ['a', 'b'])

    def test_read_metadata(self):
        registry = api_platform.build_platform().registry
        op = registry.operation('relay.read')
        self.assertIsNotNone(op, 'missing relay.read')
        self.assertEqual((op.principal, op.effect, op.retry, op.browser_get),
                         ('seat_session', 'relay_open', 'read_repeat', 'none'))
        self.assertEqual((op.request_ref.name, op.result_ref.name, op.error_ref.name),
                         ('RelayReadArgs', 'RelayReadResult', 'ApiError'))

    def test_read_empty_body(self):
        self.start()
        reader, relay = self.simple(body='')
        self.assertEqual(self.success(self.read(reader, relay['relay_id']))['body_base64'], '')

    def test_fixture_ledgers_hold_one_project(self):
        builders = (f.live_request_store, f.live_reply_store, f.import_bound_store,
                    f.import_over_body_store, f.frame_page_store)
        for builder in builders:
            with self.subTest(builder=builder.__name__):
                root = self.base / builder.__name__
                builder(str(root))
                path = f.scratch_copy_path(root)
                with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as conn:
                    self.assertEqual(conn.execute('SELECT id FROM projects').fetchall(), [(PROJECT,)])
                    seats = {row[0] for row in conn.execute(
                        'SELECT s.id FROM seats s JOIN team_instances t ON t.id=s.team_instance_id'
                        ' WHERE t.project_id=?', (PROJECT,))}
                    parties = conn.execute('SELECT sender_seat_id, sender_special FROM relays'
                                           ' UNION SELECT seat_id, special FROM recipients')
                    self.assertTrue(all((special == 'operator' and seat is None) or
                                        (special is None and seat in seats)
                                        for seat, special in parties))

    def test_read_result_fields_known(self):
        self.assertEqual([field.name for field in fields(queries.ReadResult)],
                         ['body', 'envelope', 'meta', 'unopened', 'refs', 'findings', 'repository'])

    def test_read_projection_drops_non_null_repository(self):
        from dataclasses import replace
        from relay_engine import api_relay_reads_service as service
        self.start()
        client, relay = self.simple()
        repository = 'private-repository-for-projection-test'
        job = service.RelayReadJob

        def open_with_repository(*args):
            return replace(queries.read(*args), repository=repository)

        opener = Mock(side_effect=open_with_repository)

        def inject(*args):
            return job(*args, opener=opener)

        with patch.object(service, 'RelayReadJob', side_effect=inject):
            result = self.success(self.read(client, relay['relay_id']))
        opener.assert_called_once()
        self.assertEqual(set(result), {'relay_id', 'envelope', 'body_base64',
                                       'unopened', 'refs', 'findings'})
        self.assertEqual(set(result['envelope']), set(ENVELOPE_KEYS))
        self.assertNotIn(repository, result.values())
        self.assertNotIn(repository, result['envelope'].values())
