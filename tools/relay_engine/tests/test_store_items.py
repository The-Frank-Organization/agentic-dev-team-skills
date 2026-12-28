"""Operator items use the caller's transaction and exact occurrence identity."""
import sqlite3
import unittest

from relay_engine import catalogue, store_steps


class TestStoreItems(unittest.TestCase):
    def test_write_raise_and_end(self):
        try:
            from relay_engine import store_items
        except ImportError as error:
            self.fail(f'operator-item API missing: {error}')

        conn = sqlite3.connect(':memory:')
        self.addCleanup(conn.close)
        conn.execute('PRAGMA foreign_keys=ON').close()
        catalogue.init_catalogue(conn)
        conn.commit()

        project = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'
        key = dict(kind='report_awaiting_confirmation', project_id=project, subject='job-a')
        row = store_items.write_raise(conn, **key, fields={'z': 'last', 'a': 'first'}, at_ms=20)
        self.assertEqual(conn.execute(
            'SELECT id, ends, at, fields FROM store_operator_items'
        ).fetchall(), [(row, None, 20, '{"a":"first","z":"last"}')])
        end = store_items.write_end(conn, raise_id=row, fields={'ok': 'yes'}, at_ms=22)
        self.assertEqual(conn.execute(
            'SELECT kind, project_id, subject, ends, at, fields FROM store_operator_items WHERE id=?',
            (end,),
        ).fetchone(), (key['kind'], project, key['subject'], row, 22, '{"ok":"yes"}'))
        self.assertEqual(store_items.find_raise(conn, **key),
                         store_items.StoreItem(row, key['kind'], project, key['subject'],
                                               {'a': 'first', 'z': 'last'}, end))
        self.assertIsNone(store_items.find_raise(conn, **dict(key, project_id=None)))
        for invalid_id in (end, end + 100):
            with self.subTest(invalid_id=invalid_id), self.assertRaises(ValueError):
                store_items.write_end(conn, raise_id=invalid_id, fields={}, at_ms=23)
        conn.rollback()
        self.assertEqual(conn.execute('SELECT id FROM store_operator_items').fetchall(), [])

        hold_key = dict(kind='project_held_new_folder', project_id=project, subject='hold-a')
        first = store_items.write_raise(conn, **hold_key, fields={'path': 'first'}, at_ms=24)
        first_end = store_items.write_end(conn, raise_id=first, fields={}, at_ms=25)
        second = store_items.write_raise(conn, **hold_key, fields={'path': 'second'}, at_ms=26)
        read_first = store_items.read_item(conn, first)
        read_second = store_items.read_item(conn, second)
        self.assertEqual((read_first.id, read_first.end_id, read_first.fields),
                         (first, first_end, {'path': 'first'}))
        self.assertEqual((read_second.id, read_second.end_id, read_second.fields),
                         (second, None, {'path': 'second'}))
        self.assertIsNone(store_items.read_item(conn, second + 100))
        with self.assertRaisesRegex(ValueError, 'duplicate'):
            store_items.find_raise(conn, **hold_key)
        with self.assertRaisesRegex(ValueError, 'duplicate'):
            store_items.ensure_raise(conn, **hold_key, fields={}, at_ms=27)

        replay_key = dict(kind='restore_command_started', project_id=None, subject='job-b')
        saved = store_items.ensure_raise(conn, **replay_key, fields={'b': '2', 'a': '1'}, at_ms=28)
        self.assertEqual(store_items.ensure_raise(
            conn, **replay_key, fields={'a': '1', 'b': '2'}, at_ms=29), saved)
        self.assertEqual(conn.execute(
            'SELECT id, at FROM store_operator_items WHERE kind=?', (replay_key['kind'],)
        ).fetchall(), [(saved, 28)])
        with self.assertRaises(store_steps.FenceBreach) as caught:
            store_items.ensure_raise(conn, **replay_key, fields={'a': 'changed'}, at_ms=30)
        self.assertIn(str(saved), str(caught.exception))
        self.assertEqual(store_items.read_item(conn, saved).fields, {'a': '1', 'b': '2'})

    def test_lowest_unended_raise_covers_both_scopes(self):
        from relay_engine import store_items

        conn = sqlite3.connect(':memory:')
        self.addCleanup(conn.close)
        catalogue.init_catalogue(conn)
        kind = 'report_awaiting_confirmation'
        project = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'

        def raise_item(subject, scope, item_kind=kind):
            return store_items.write_raise(
                conn, kind=item_kind, subject=subject, project_id=scope, fields={}, at_ms=1)

        ended = raise_item('ended', project)
        store_items.write_end(conn, raise_id=ended, fields={}, at_ms=2)
        raise_item('other project', 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb')
        raise_item('other kind', project, 'restore_command_started')
        first = raise_item('store', None)
        second = raise_item('project', project)
        read = getattr(store_items, 'lowest_unended_raise', None)
        self.assertIsNotNone(read, 'lowest_unended_raise is missing')
        self.assertEqual(read(conn, kind=kind, project_id=project), first)
        store_items.write_end(conn, raise_id=first, fields={}, at_ms=3)
        self.assertEqual(read(conn, kind=kind, project_id=project), second)
        store_items.write_end(conn, raise_id=second, fields={}, at_ms=4)
        self.assertIsNone(read(conn, kind=kind, project_id=project))


class NewFolderHoldTests(unittest.TestCase):
    def setUp(self):
        from relay_engine import store_items

        self.items = store_items
        self.conn = sqlite3.connect(':memory:')
        self.addCleanup(self.conn.close)
        self.conn.execute('PRAGMA foreign_keys=ON').close()
        catalogue.init_catalogue(self.conn)
        self.conn.commit()
        self.key = dict(kind='project_held_new_folder', project_id='project-a', subject='job-a')

    def test_held_new_folder_null_project_refused(self):
        changes = self.conn.total_changes
        for write in (self.items.write_raise, self.items.ensure_raise):
            with self.subTest(write=write.__name__):
                with self.assertRaises(ValueError):
                    write(self.conn, **dict(self.key, project_id=None), fields={}, at_ms=1)
                self.assertEqual(self.conn.total_changes, changes)

    def test_held_new_folder_null_reader_fault(self):
        self.items.write_raise(self.conn, **self.key, fields={}, at_ms=1)
        self.conn.execute(
            'INSERT INTO store_operator_items (kind, project_id, subject, at, fields) '
            'VALUES (?, NULL, ?, ?, ?)', (self.key['kind'], 'bad', 2, '{}')).close()
        report = self.items.write_raise(self.conn, kind='report_awaiting_confirmation',
                                        project_id=None, subject='restore', fields={}, at_ms=3)
        for project in ('project-a', 'project-b'):
            with self.subTest(project=project):
                self.assertEqual(self.items.lowest_unended_raise(
                    self.conn, kind='report_awaiting_confirmation', project_id=project), report)
                with self.assertRaises(ValueError):
                    self.items.lowest_unended_raise(self.conn, kind=self.key['kind'], project_id=project)

    def test_held_new_folder_equal_replay(self):
        fields = {'path': 'one'}
        first = self.items.ensure_raise(self.conn, **self.key, fields=fields, at_ms=1)
        other = self.items.ensure_raise(self.conn, **dict(self.key, project_id='project-b'),
                                        fields=fields, at_ms=2)
        self.assertNotEqual(first, other)
        changes = self.conn.total_changes
        self.assertEqual(self.items.ensure_raise(self.conn, **self.key, fields=fields, at_ms=3), first)
        with self.assertRaises(store_steps.FenceBreach):
            self.items.ensure_raise(self.conn, **self.key, fields={'path': 'two'}, at_ms=4)
        self.assertEqual(self.conn.total_changes, changes)

    def test_held_new_folder_ended_refuses(self):
        first = self.items.write_raise(self.conn, **self.key, fields={}, at_ms=1)
        end = self.items.write_end(self.conn, raise_id=first, fields={}, at_ms=2)
        changes = self.conn.total_changes
        self.assertEqual(self.items.find_raise(self.conn, **self.key).end_id, end)
        with self.assertRaises(ValueError):
            self.items.ensure_raise(self.conn, **self.key, fields={}, at_ms=3)
        self.assertEqual(self.conn.total_changes, changes)

    def test_held_new_folder_two_rows_fault(self):
        for at in (1, 2):
            self.items.write_raise(self.conn, **self.key, fields={}, at_ms=at)
        with self.assertRaisesRegex(ValueError, 'duplicate'):
            self.items.find_raise(self.conn, **self.key)


class ReservationItemTests(unittest.TestCase):
    def test_open_question_is_by_chain_and_project(self):
        from relay_engine import store_items
        conn = sqlite3.connect(':memory:')
        self.addCleanup(conn.close)
        catalogue.init_catalogue(conn)

        def add(project, chain):
            return store_items.write_raise(conn, kind='project_held_5d', project_id=project,
                                           subject=chain, fields={}, at_ms=1)

        add('other', 'chain')
        add('project', 'older')
        first = add('project', 'chain')
        self.assertEqual(store_items.open_question(conn, 'project', 'chain'), first)
        store_items.write_end(conn, raise_id=first, fields={}, at_ms=2)
        self.assertIsNone(store_items.open_question(conn, 'project', 'chain'))
        second = add('project', 'chain')
        self.assertEqual(store_items.open_question(conn, 'project', 'chain'), second)
