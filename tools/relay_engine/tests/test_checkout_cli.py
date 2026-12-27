"""`adt checkout register` and `unregister`: the commands and their words.

Wire literals exercise the command independently of the acts.
RealWireTests also exercises the acts’ answer mapping.
"""
import argparse
from contextlib import redirect_stdout
import io
from dataclasses import replace
import errno
import itertools
import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from adapters import hook_files
from relay_engine import adt_cli, api_checkout, api_writer
from relay_engine.tests import test_checkout_settle as settle
from relay_engine import api_client, checkout_acts as acts, checkout_cli, checkout_lock, operator_terminal
from relay_engine import guardrail as g
from relay_engine.tests import test_checkout_acts as act_tests


PROJECT = 'alpha'
REPOSITORY = 'web'
COMMON = '/work/web/.git'
TOP = '/work/web'


def route(**changes):
    answer = {'registered': 'false', 'open_on_inode': 'false', 'project': None, 'repository': None,
              'repository_id': None, 'pending': 'false', 'repository_name_unread': 'false',
              'repository_state': 'new', 'routes': [], 'path_holder_unread': 'false', 'path_holder': None}
    answer.update(changes)
    return answer


def answer(status, code, values=None, steps=(), hooks=None, remedy=None):
    return {'status': status, 'code': code, 'values': dict(values or {}),
            'steps': [{'step': step, 'outcome': outcome} for step, outcome in steps],
            'hooks': hooks, 'remedy': remedy}


def hooks(result, done=(), remaining=(), error=None, missing=(), not_current=()):
    return {'result': result,
            'done': [{'name': name, 'action': action} for name, action in done],
            'remaining': [{'name': name, 'state': state} for name, state in remaining],
            'error': error, 'missing': list(missing), 'not_current': list(not_current)}


REGISTERED = answer('ok', 'registered', {'project': PROJECT, 'repository': REPOSITORY},
                    [('a', 'verified'), ('b', 'locked'), ('c', 'keys_read'), ('d', 'clear'),
                     ('e', 'installed'), ('f', 'new'), ('g', 'inserted'), ('h', 'registered'),
                     ('i', 'written'), ('j', 'clean')],
                    hooks('hooks_state'))
UNREGISTERED = answer('ok', 'unregistered', {},
                      [('a', 'verified'), ('b', 'locked'), ('c', 'keys_read'), ('d', 'matched'),
                       ('e', 'ended'), ('f', 'deleted'), ('g', 'removed')],
                      hooks('removed', done=(('reference-transaction', 'deleted'), ('pre-push', 'deleted'))))


class FakeClient:
    def __init__(self, answers):
        self.answers = list(answers)
        self.calls = []
        self.closed = 0

    def call(self, operation, args, *, deadline=None):
        self.calls.append((operation, dict(args)))
        reply = self.answers.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return reply

    def close(self):
        self.closed += 1


class Harness:
    """One command run with every collaborator a recording stand-in."""

    def __init__(self, *, route_answer=None, act_answer=None, resolved=None, decision=None,
                 service=True, confirm_raises=None):
        self.out = []
        self.resolve_calls = []
        self.decide_calls = []
        self.confirm_calls = []
        self.connect_calls = []
        self.client = FakeClient([route() if route_answer is None else route_answer])
        self.act_answer = REGISTERED if act_answer is None else act_answer
        self.resolved = resolved or SimpleNamespace(kind='resolved', git_common_dir=COMMON, worktree_path=TOP)
        self.decision = decision or SimpleNamespace(kind='hooks_state', missing=(), not_current=())
        self.service = service
        self.confirm_raises = confirm_raises

    def resolve(self, path):
        self.resolve_calls.append(path)
        return self.resolved

    def decide_by_path(self, common):
        self.decide_calls.append(common)
        return self.decision

    def connect(self, store_root):
        self.connect_calls.append(store_root)
        return self.client if self.service else None

    def confirm(self, client, purpose, args, *, act_line):
        self.confirm_calls.append((purpose, dict(args), act_line))
        if self.confirm_raises is not None:
            raise self.confirm_raises
        return self.act_answer

    def register(self, project=PROJECT, repository=REPOSITORY, checkout=TOP, store_root=None):
        args = argparse.Namespace(project=project, repository=repository, checkout=checkout,
                                  store_root=store_root)
        return checkout_cli.run_register(args, resolve=self.resolve, decide_by_path=self.decide_by_path,
                                         connect=self.connect, confirm=self.confirm, out=self.out.append)

    def unregister(self, checkout=TOP, store_root=None):
        args = argparse.Namespace(checkout=checkout, store_root=store_root)
        return checkout_cli.run_unregister(args, resolve=self.resolve, connect=self.connect,
                                           confirm=self.confirm, out=self.out.append)

    @property
    def text(self):
        return '\n'.join(self.out)


def rendered(mapping, surface='terminal'):
    return checkout_cli.render(checkout_cli.answer_from_mapping(mapping), surface=surface, checkout=TOP)


class WordsTests(unittest.TestCase):
    def test_checkout_list_truncated_words(self):
        from relay_engine import store_layout
        from relay_engine.tests.test_checkout_route import list_line

        for root in (str(store_layout.production_root()), '/nondefault store'):
            for count in (500, 7, 0):
                answer = {'checkouts': [{}] * count, 'truncated': 'true'}
                self.assertEqual(checkout_cli.truncated_line(answer, store_root=root), list_line(count, root))
                answer['truncated'] = 'false'
                self.assertIsNone(checkout_cli.truncated_line(answer, store_root=root))
                for invalid in ('yes', True, False, 1, None):
                    with self.assertRaises(ValueError):
                        checkout_cli.truncated_line(dict(answer, truncated=invalid), store_root=root)

    def test_words_whole(self):
        cases = [
            (answer('ok', 'already_registered', {'project': PROJECT, 'repository': REPOSITORY}),
             "This checkout is already registered with alpha as web. The kit's hooks are installed and checked."),
            (REGISTERED, 'Registered this checkout with alpha as web. The kit\'s hooks are installed and checked.'),
            (answer('refused', 'checkout_registered_elsewhere', {'other_project': 'beta', 'other_repository': 'api'}),
             'This checkout is registered with beta as api. Nothing changed. '
             'Run `adt checkout unregister --checkout /work/web` first, then register it again.'),
            (answer('refused', 'checkout_route_unmatched', {'project': PROJECT, 'repository': REPOSITORY}),
             'This checkout has an open registration for alpha as web, but its id file is missing or names '
             'another registration. Nothing changed. Run `adt checkout unregister --checkout /work/web` first, then register it again.'),
            (answer('refused', 'project_not_found', {'project': PROJECT}),
             'There is no project named alpha. Nothing changed. Check the name, then run this again.'),
            (answer('refused', 'project_not_active', {'project': PROJECT}),
             'The project alpha is not active. Nothing changed.'),
            (answer('refused', 'not_a_checkout', {'path': TOP}),
             '/work/web is not a Git checkout with a working tree. Nothing changed.'),
            (answer('refused', 'hooks_dir_elsewhere',
                    {'scope': 'global', 'value': '/home/u/hooks', 'own_hooks': '/work/web/.git/hooks'}),
             "This checkout's Git runs hooks from /home/u/hooks, set in your global Git settings. "
             "The kit only installs its hooks into the checkout's own hooks folder. Nothing changed. "
             "Set `core.hooksPath` in this checkout to /work/web/.git/hooks; your other repositories keep "
             "theirs. Then run this again."),
            (answer('refused', 'hooks_dir_elsewhere',
                    {'scope': 'local', 'value': '/srv/hooks', 'own_hooks': '/work/web/.git/hooks'}),
             "This checkout's Git runs hooks from /srv/hooks, set in local. The kit only installs its hooks "
             "into the checkout's own hooks folder. Nothing changed. Move these hooks into /work/web/.git/hooks "
             "and remove the setting, then run this again."),
            (answer('refused', 'hooks_dir_elsewhere',
                    {'scope': 'local', 'value': '.husky', 'own_hooks': '/work/web/.git/hooks'}),
             "This checkout's Git runs hooks from .husky, a folder of the project's own tracked files. "
             "The kit only installs its hooks into the checkout's own hooks folder and does not write into "
             "the project's files. Nothing changed. Move these hooks into /work/web/.git/hooks and remove "
             "the setting, then run this again."),
            (answer('refused', 'hooks_not_a_folder', {'path': '/work/web/.git/hooks', 'target': '/elsewhere'}),
             "The checkout's hooks folder /work/web/.git/hooks is a link to /elsewhere, not a folder. "
             "Nothing changed. Replace it with a folder, then run this again."),
            (answer('refused', 'hooks_not_a_folder', {'path': '/work/web/.git/hooks', 'target': None}),
             "The checkout's hooks folder /work/web/.git/hooks is a file, not a folder. "
             "Nothing changed. Replace it with a folder, then run this again."),
            (answer('refused', 'local_hook_conflict', {'name': 'pre-push'}),
             'pre-push and pre-push.adt-local both hold hooks of this project. Nothing changed. '
             'Keep the one you want at pre-push and delete the other, then run this again.'),
            (answer('refused', 'hooks_unreadable', {'git_message': 'fatal: bad config line 3'}),
             _HOOK_FAILURE.replace('disk', 'fatal: bad config line 3')),
            (answer('refused', 'git_too_old', {'found_version': '2.25.1'}),
             'This needs Git 2.47 or later; found 2.25.1. Nothing changed.'),
            (answer('refused', 'checkout_busy'),
             'Another kit command is working on this checkout. Nothing changed. '
             'Run this again when it has finished.'),
            (answer('ok', 'not_registered'), 'This checkout had no open registration.'),
            (UNREGISTERED, "Unregistered this checkout. The kit's hooks are removed."),
            (answer('refused', 'runtime_not_ready', steps=[('a', 'verified'), ('b', 'locked'), ('c', 'keys_read')]),
             "The engine cannot read this project's records right now. Nothing changed. "
             "Run `adt engine status`, then run the same command again."),
            (answer('refused', 'checkout_registered_elsewhere', {'other_project': 'beta'}),
             "This checkout is registered with beta; its repository's name cannot be read right now. "
             "Nothing changed. Run `adt checkout unregister --checkout /work/web` first, then register it again."),
            (answer('refused', 'checkout_registered_elsewhere', {'project': 'beta'}),
             "This checkout is registered with beta, but that project's records do not name its repository. "
             "Nothing changed. Run `adt checkout unregister --checkout /work/web` first, then register it again."),
            (answer('refused', 'project_unknown', {'project': PROJECT}),
             'There is no project named alpha. Nothing changed. Check the name, then run this again.'),
        ]
        for mapping, expected in cases:
            with self.subTest(code=mapping['code'], values=mapping['values']):
                self.assertEqual(rendered(mapping), expected)

    def test_words_name_no_time(self):
        for key, words in {**checkout_cli.WORDS, **checkout_cli.STEP_WORDS}.items():
            with self.subTest(key=key):
                for unit in (' second', ' minute', ' hour', ' ago'):
                    self.assertNotIn(unit, words.replace('within 10 seconds', ''))

    def test_refusal_words(self):
        cases = [
            (answer('refused', 'path_not_absolute'),
             'Give the checkout\'s full path, starting with /. Nothing changed.'),
            (answer('refused', 'not_a_checkout', {'path': TOP}),
             '/work/web is not inside a Git working copy. Nothing changed. Give the path of a folder in a Git '
             'checkout that has its files checked out.'),
            (answer('refused', 'git_no_answer', {'path': TOP, 'git_message': 'fatal: x'}),
             'Git did not answer for /work/web: fatal: x. Nothing changed; try again.'),
            (answer('refused', 'git_no_answer', {'path': TOP}),
             "Git did not answer for /work/web: no answer within 10 seconds. Nothing changed; try again."),
            (answer('refused', 'checkout_folder_missing', {'git_common_dir': COMMON}),
             'The checkout folder /work/web/.git is not there. Nothing was unregistered, and no registration '
             'was changed. If this checkout is still registered and its folder was moved, put the folder back '
             'at that path and unregister again. To remove a registration whose folder is gone, remove it from the checkout list on the operator page.'),
            (answer('refused', 'checkout_folder_unreadable',
                    {'git_common_dir': COMMON, 'error_name': 'EACCES', 'error_message': 'Permission denied'}),
             'The checkout folder /work/web/.git could not be opened (EACCES: Permission denied). Nothing was '
             'unregistered, and no registration was changed. Fix the folder\'s permissions or the disk, then unregister again.'),
            (answer('refused', 'checkout_selection_stale'),
             'This checkout changed after the list was shown, so nothing was unregistered. Nothing changed. '
             'Refresh the list and try again.'),
            (answer('refused', 'repository_name_invalid', {'name': 'a\nb'}),
             '"a\\nb" is not a repository name the kit accepts. Use 1 to 32 characters of lowercase letters, '
             'digits and hyphens, starting with a letter or digit. Nothing changed.'),
        ]
        for mapping, expected in cases:
            with self.subTest(code=mapping['code'], values=mapping['values']):
                self.assertEqual(rendered(mapping, 'page'), expected)
                self.assertNotIn('\n', rendered(mapping, 'page'))
        self.assertEqual(rendered(answer('refused', 'not_a_checkout', {'path': TOP}), 'terminal'),
                         '/work/web is not a Git checkout with a working tree. Nothing changed.')
        self.assertEqual(set(checkout_cli.PAGE_WORDS), {
            ('unregister', 'checkout_folder_missing'),
            ('unregister', 'checkout_folder_unreadable'),
            ('unregister', 'checkout_busy'),
            ('unregister', 'checkout_lock_failed'),
            ('unregister', 'checkout_id_file_unreadable'),
            ('unregister', 'runtime_not_ready'),
            ('register', 'not_a_checkout'),
            ('register', 'project_not_found'),
            ('register', 'stopped, new repository'),
            ('register', 'hooks_dir_elsewhere, global or system scope'),
            ('register', 'hooks_dir_elsewhere, local, worktree or included'),
            ('register', 'hooks_dir_elsewhere, relative in the tracked tree'),
            ('register', 'hooks_not_a_folder'),
            ('register', 'local_hook_conflict'),
            ('register', 'hooks_unreadable'),
            ('register', 'checkout_busy'),
            ('register', 'checkout_folder_unreadable.register'),
            ('register', 'checkout_id_file_unreadable'),
            ('register', 'checkout_lock_failed'),
            ('register', 'runtime_not_ready'),
            ('register', 'runtime_not_ready.late'),
            ('register', 'runtime_not_ready.incomplete'),
            ('register', 'new_unservable.late'),
            ('register', 'new_unservable.incomplete'),
        })

    def test_step_lines_whole(self):
        registration = {
            ('e', 'installed'): "The kit's hooks are installed.",
            ('f', 'kept'): "This checkout's id file was kept.",
            ('f', 'new'): "This checkout's id file was written.",
            ('g', 'found'): "The project's records already name web.",
            ('g', 'inserted'): "The project's records now name web.",
            ('g', 'read_readonly'): 'The project alpha is stopped, and its records already name web.',
            ('h', 'registered'): 'This checkout is now registered with alpha as web.',
            ('h', 'already_registered'): 'This checkout was already registered with alpha as web.',
            ('i', 'written'): "The project's records of this checkout are updated.",
            ('i', 'superseded'): "The project's records were not updated for /work/web: they hold a newer "
                                 "entry there, or this registration's entry there is already ended.",
            ('i', 'owed'): "A project's record of this checkout may not be updated yet. Make sure each "
                           'project this checkout has been registered to is running.',
        }
        unregistration = {
            ('d', 'matched'): 'The registration is ended.',
            ('d', 'unmatched'): 'The registration is ended. Its id file was missing or named another registration.',
            ('d', 'not_registered'): 'This checkout had no open registration.',
            ('e', 'ended'): "The project's records of this checkout are ended.",
            ('e', 'unchanged'): "The project's records had no open entry for this registration at this path, "
                                "so they were left as they are.",
            ('e', 'owed'): "A project's record of this checkout may not be updated yet. Make sure each "
                           'project this checkout has been registered to is running.',
            ('f', 'deleted'): "This checkout's id file was deleted.",
            ('f', 'absent'): 'This checkout had no id file.',
        }
        values = {'project': PROJECT, 'repository': REPOSITORY, 'worktree_path': TOP}
        for code, table, quiet in (('registered', registration, ('a', 'b', 'c', 'd', 'j', 'k')),
                                   ('unregistered', unregistration, ('a', 'b', 'c', 'g', 'h'))):
            family = 'register' if code == 'registered' else 'unregister'
            for (step, outcome), line in table.items():
                with self.subTest(code=code, step=step, outcome=outcome):
                    view = checkout_cli.answer_from_mapping(
                        answer('partial', code, values, [(step, outcome)], None, None))
                    tail = [_LATE] if family == 'unregister' else ([_REPEAT] if outcome == 'owed' else [])
                    self.assertEqual(checkout_cli.render(view).splitlines(), [line, *tail])
            steps = [(step, {'d': 'clear', 'j': 'clean', 'g': 'removed'}.get(step, 'x')) for step in quiet]
            with self.subTest(code=code, quiet=quiet):
                view = checkout_cli.answer_from_mapping(answer('partial', code, values, steps, None, None))
                self.assertEqual(checkout_cli.render(view).splitlines(), [_LATE] if family == 'unregister' else [])
        ordered = answer('partial', 'registered', values,
                         [('a', 'verified'), ('b', 'locked'), ('c', 'keys_read'), ('d', 'clear'),
                          ('e', 'installed'), ('f', 'kept'), ('g', 'found'), ('h', 'already_registered'),
                          ('i', 'owed'), ('j', 'clean')], hooks('hooks_state'), None)
        self.assertEqual(rendered(ordered).splitlines(), [
            registration[('e', 'installed')], registration[('f', 'kept')], registration[('g', 'found')],
            registration[('h', 'already_registered')], registration[('i', 'owed')], _REPEAT])

    def test_ledger_owed_words(self):
        """Each act reduces five different ledger cases to the same operator message."""
        from relay_engine import api_writer

        owed = ("A project's record of this checkout may not be updated yet. Make sure each project this "
                "checkout has been registered to is running.")
        values = {'project': PROJECT, 'repository': REPOSITORY}

        def outcomes(cause, registering):
            own = SimpleNamespace(project_id=PROJECT, checkout_id='own', worktree_path=TOP,
                                  ended_at=None if registering else 10)
            other = SimpleNamespace(project_id='second', checkout_id='other', worktree_path=TOP, ended_at=9)

            def read(_query):
                if cause == 'unread':
                    raise api_writer.WriterUnavailable('project_not_served')
                return (other, own) if cause == 'other project' else (own,)

            def write(project, _job):
                if project == 'second' or cause == 'refused':
                    return SimpleNamespace(state='refused')
                if cause == 'rolled back':
                    return SimpleNamespace(state='rolled_back')
                return SimpleNamespace(state='committed', value='written' if registering else 'ended')

            ack = 'refused' if cause == 'unacknowledged' else 'committed'
            ctx = SimpleNamespace(catalogue_read=read, ledger_job=write, now_ms=lambda: 10,
                                  catalogue_job=lambda job: SimpleNamespace(state=ack))
            return acts._owed_work(ctx, 1, 2)

        for cause in ('refused', 'rolled back', 'unread', 'unacknowledged', 'other project'):
            for code in ('registered', 'already_registered', 'unregistered', 'not_registered'):
                with self.subTest(cause=cause, code=code):
                    registering = code in ('registered', 'already_registered')
                    rows = outcomes(cause, registering)
                    if cause == 'other project':
                        self.assertEqual(rows['other'][0], 'owed')
                        self.assertNotEqual(rows['own'][0], 'owed')
                    if registering:
                        result, path = acts._register_step_i(rows, 'own')
                        self.assertIsNone(path)
                        steps = [('h', code), ('i', result), ('j', 'clean')]
                        hook = hooks('hooks_state')
                    else:
                        matched = code == 'unregistered'
                        result = acts._unregister_step_e(rows, 'own' if matched else None)
                        steps = [('d', 'matched' if matched else 'not_registered'), ('e', result),
                                 ('f', 'deleted' if matched else 'absent'), ('g', 'removed')]
                        hook = hooks('removed')
                    self.assertEqual(result, 'owed')
                    self.assertIn(owed, rendered(answer('partial', code, values, steps, hook)).splitlines())

    def test_superseded_line_claims_no_holder(self):
        mapping = answer('partial', 'already_registered',
                         {'project': PROJECT, 'repository': REPOSITORY, 'worktree_path': TOP},
                         [('h', 'already_registered'), ('i', 'superseded'), ('j', 'clean')], hooks('hooks_state'))
        lines = rendered(mapping).splitlines()
        self.assertEqual(lines[1], "The project's records were not updated for /work/web: they hold a newer entry "
                                   "there, or this registration's entry there is already ended.")
        self.assertNotIn('another checkout', rendered(mapping))
        self.assertNotIn('ledger superseded', checkout_cli.WORDS)
        without = dict(mapping, values={'project': PROJECT, 'repository': REPOSITORY, 'path': TOP})
        with self.assertRaises(checkout_cli.AnswerFault):
            rendered(without)

    def test_new_unservable_late_names_effects(self):
        for outcome, line in (('new', "This checkout's id file was written."),
                              ('kept', "This checkout's id file was kept.")):
            with self.subTest(outcome=outcome):
                mapping = answer('refused', 'new_unservable', {'project': PROJECT, 'repository': REPOSITORY},
                                 [('a', 'verified'), ('b', 'locked'), ('c', 'keys_read'), ('d', 'clear'),
                                  ('e', 'installed'), ('f', outcome)])
                text = rendered(mapping)
                self.assertEqual(text.splitlines(), [
                    'The project alpha is stopped, and web is a new repository name for it, so this registration '
                    'attempt did not finish.', "The kit's hooks are installed.", line,
                    'Start the project, then run the same command again; it is safe and never ends a registration.'])
                self.assertNotIn('Nothing changed', text)
        for steps in ([('e', 'installed')], [('f', 'new')], [('e', 'other'), ('f', 'new')]):
            with self.subTest(steps=steps):
                mapping = answer('refused', 'new_unservable', {'project': PROJECT, 'repository': REPOSITORY}, steps)
                self.assertEqual(rendered(mapping).splitlines(), [
                    'The project alpha is stopped, and web is a new repository name for it, so this registration '
                    'attempt did not finish.',
                    'What the command did to this checkout before stopping could not be read.',
                    'Start the project, then run the same command again; it is safe and never ends a registration.'])

    def test_removal_words(self):
        error = {'call': 'rename', 'name': 'pre-push', 'errno': '13', 'message': 'Permission denied'}
        partial = answer('partial', 'unregistered', {'path': '/work/web/.git/hooks'},
                         [('d', 'matched'), ('e', 'ended'), ('f', 'deleted'), ('g', 'remove_failed')],
                         hooks('remove_failed', done=(('reference-transaction', 'deleted'),),
                               remaining=(('pre-push', 'stub'),), error=error),
                         'run `adt checkout unregister` here again')
        self.assertEqual(rendered(partial).splitlines(), [
            'The registration is ended.', "The project's records of this checkout are ended.",
            "This checkout's id file was deleted.",
            "The kit's hook pre-push was not removed and still checks.",
            'The kit could not restore your saved hook pre-push (Permission denied).', _LATE])
        absent = dict(partial, hooks=hooks('remove_failed', remaining=(('pre-push', 'absent'),), error=error),
                      remedy=None)
        absent_text = rendered(absent)
        self.assertIn('Your own hook, saved as pre-push.adt-local, was not put back as pre-push.', absent_text)
        conflict = dict(partial, hooks=hooks('remove_failed', remaining=(('pre-push', 'conflict'),),
                                             error={'conflict': ['/h/pre-push', '/h/pre-push.adt-local']}),
                        remedy=None)
        conflict_text = rendered(conflict)
        self.assertIn("pre-push holds a hook that is not the kit's and pre-push.adt-local "
                      "holds your saved one. Keep the one you want at pre-push and delete the other.", conflict_text)
        for text in (absent_text, conflict_text):
            self.assertNotIn('still runs', text)
            self.assertNotIn('still checks', text)
        link = dict(partial, values={'path': '/work/web/.git/hooks', 'target': '/elsewhere'},
                    steps=[{'step': 'g', 'outcome': 'hooks_not_a_folder'}],
                    hooks=hooks('hooks_not_a_folder'), remedy=None)
        self.assertEqual(rendered(link).splitlines(), [
            'The hooks were not removed: /work/web/.git/hooks is a link to /elsewhere, not a folder. Fix that path.',
            _LATE])

    def test_after_check_words(self):
        values = {'project': PROJECT, 'repository': REPOSITORY}
        mapping = answer('partial', 'registered', values,
                         [('e', 'installed'), ('f', 'new'), ('g', 'inserted'), ('h', 'registered'),
                          ('i', 'written'), ('j', 'not_clean')],
                         hooks('hooks_state', missing=('pre-push',), not_current=('reference-transaction',)),
                         None)
        lines = rendered(mapping).splitlines()
        self.assertEqual(lines[-2:], [_AFTER, _REPEAT])
        self.assertEqual(lines[:5], [
            "The kit's hooks are installed.", "This checkout's id file was written.",
            "The project's records now name web.", 'This checkout is now registered with alpha as web.',
            "The project's records of this checkout are updated."])


class LateRefusalTests(unittest.TestCase):
    """Design erratum 9 X1 to X3: a refusal after the act changed something says so."""

    REGISTER_LATE = [('a', 'verified'), ('b', 'locked'), ('c', 'keys_read'), ('d', 'clear'),
                     ('e', 'installed'), ('f', 'new'), ('g', 'inserted')]
    ERROR = {'git_common_dir': COMMON, 'error_name': 'EACCES', 'error_message': 'Permission denied'}

    def run_act(self, mapping, command='register'):
        run = Harness(act_answer=mapping)
        self.assertEqual(getattr(run, command)(), 1)
        return run.out

    def test_late_refusal_names_changes(self):
        for values, first in (({'other_project': 'beta', 'other_repository': 'api'},
                               'This checkout is registered with beta as api.'),
                              ({'project': 'beta'}, "This checkout is registered with beta, but that project's "
                                                    'records do not name its repository.')):
            with self.subTest(values=values):
                out = self.run_act(answer('refused', 'checkout_registered_elsewhere', values, self.REGISTER_LATE))
                self.assertEqual(out, [
                    first, 'So this registration attempt did not finish.',
                    "The kit's hooks are installed.", "This checkout's id file was written.",
                    "The project's records now name web.",
                    'Run `adt checkout unregister --checkout /work/web` first, then register it again.'])
                self.assertNotIn('Nothing changed', '\n'.join(out))
        out = self.run_act(answer('refused', 'checkout_registered_elsewhere', {'project': 'beta'},
                                  self.REGISTER_LATE[:6] + [('g', 'read_readonly')]))
        self.assertEqual(out[4], 'The project alpha is stopped, and its records already name web.')

    def test_late_refusal_names_changes_with_names(self):
        mapping = answer('refused', 'checkout_route_unmatched', {'project': PROJECT, 'repository': REPOSITORY},
                         self.REGISTER_LATE)
        self.assertEqual(self.run_act(mapping), [
            'This checkout has an open registration for alpha as web, but its id file is missing or names another '
            'registration.', 'So this registration attempt did not finish.',
            "The kit's hooks are installed.", "This checkout's id file was written.",
            "The project's records now name web.",
            'Run `adt checkout unregister --checkout /work/web` first, then register it again.'])
        mapping = answer('refused', 'project_not_active', {'project': PROJECT, 'repository': REPOSITORY},
                         self.REGISTER_LATE[:6])
        self.assertEqual(self.run_act(mapping), [
            'The project alpha is not active.', 'So this registration attempt did not finish.',
            "The kit's hooks are installed.", "This checkout's id file was written."])

    def test_early_refusal_keeps_row(self):
        mapping = answer('refused', 'checkout_registered_elsewhere', {'other_project': 'beta', 'other_repository': 'api'},
                         self.REGISTER_LATE[:3])
        self.assertEqual(self.run_act(mapping), [
            'This checkout is registered with beta as api. Nothing changed. '
            'Run `adt checkout unregister --checkout /work/web` first, then register it again.'])

    def test_late_refusal_unreadable_progress(self):
        mapping = answer('refused', 'checkout_route_unmatched', {'project': PROJECT, 'repository': REPOSITORY},
                         [('a', 'verified'), ('f', 'new'), ('g', 'inserted')])
        self.assertEqual(self.run_act(mapping), [
            'This checkout has an open registration for alpha as web, but its id file is missing or names another '
            'registration.', 'What the command did to this checkout before stopping could not be read.',
            'Run `adt checkout unregister --checkout /work/web` first, then register it again.'])

    def test_id_file_errors(self):
        read = answer('refused', 'checkout_id_file_unreadable', self.ERROR, [('a', 'verified'), ('b', 'locked')])
        self.assertEqual(self.run_act(read), [
            "This checkout's id file in /work/web/.git could not be read (EACCES: Permission denied). Nothing "
            "changed. Fix the file's permissions or the disk, then run this again."])
        write = answer('refused', 'checkout_id_file_unreadable', self.ERROR, self.REGISTER_LATE[:5])
        self.assertEqual(self.run_act(write), [
            "This checkout's id file in /work/web/.git could not be read or written (EACCES: Permission denied). It may have changed.",
            'So this registration attempt did not finish.', "The kit's hooks are installed.",
            "Fix the folder's permissions or the disk, then run the same command again; it is safe and never ends a registration."])
        delete = answer('refused', 'checkout_id_file_unreadable', self.ERROR,
                        [('a', 'verified'), ('b', 'locked'), ('c', 'keys_read'), ('d', 'matched'), ('e', 'ended')])
        self.assertEqual(self.run_act(delete, 'unregister'), [
            "This checkout's id file in /work/web/.git could not be deleted (EACCES: Permission denied). Fix the folder's permissions or the disk.",
            "So this checkout's unregistration did not finish.", 'The registration is ended.',
            _E['ended'], _LATE])

    def test_id_file_error_before_the_password(self):
        fault = api_client.ApiErrorValue('E_API_INTERNAL', 'internal', {'kind': 'handler_fault'}, '')
        run = Harness(route_answer=fault)
        self.assertEqual(run.register(), 1)
        self.assertEqual(run.out, [_PRE + 'Run the same command again.'])
        self.assertNotIn(_FAULT + _SAFE, run.out)
        self.assertEqual(run.confirm_calls, [])

    def test_lock_failed(self):
        mapping = answer('refused', 'checkout_lock_failed', self.ERROR, [('a', 'verified')])
        for command in ('register', 'unregister'):
            with self.subTest(command=command):
                if command == 'unregister':
                    self.assertEqual(self.run_act(mapping, command), [
                        'The kit could not lock the checkout folder /work/web/.git (EACCES: Permission denied). '
                        'Nothing changed. If it fails again, check the disk.', _RETRY])
                    continue
                self.assertEqual(self.run_act(mapping, command), [
                    'The kit could not lock the checkout folder /work/web/.git (EACCES: Permission denied). Nothing '
                    'changed. Run this again; if it fails again, check the disk.'])


class WireTests(unittest.TestCase):
    def test_render_from_wire(self):
        self.assertEqual(rendered(REGISTERED),
                         "Registered this checkout with alpha as web. The kit's hooks are installed and checked.")
        self.assertEqual(rendered(UNREGISTERED), "Unregistered this checkout. The kit's hooks are removed.")
        refusal = answer('refused', 'checkout_registered_elsewhere', {'other_project': 'beta', 'other_repository': 'api'},
                         [('a', 'verified'), ('b', 'locked'), ('c', 'keys_read')])
        self.assertEqual(rendered(refusal),
                         'This checkout is registered with beta as api. Nothing changed. '
                         'Run `adt checkout unregister --checkout /work/web` first, then register it again.')

    def test_render_from_wire_faults(self):
        good = answer('partial', 'unregistered', {'path': '/h'},
                      [('d', 'matched'), ('g', 'remove_failed')],
                      hooks('remove_failed', remaining=(('pre-push', 'stub'),),
                            error={'call': 'rename', 'name': 'pre-push', 'errno': '13', 'message': 'denied'}))
        checkout_cli.answer_from_mapping(good)
        bad = []
        bad.append(dict(good, extra='x'))
        bad.append({key: value for key, value in good.items() if key != 'remedy'})
        bad.append(dict(good, values={'path': 7}))
        bad.append(dict(good, values={'path': True}))
        bad.append(dict(good, code=1))
        bad.append(dict(good, steps=[{'step': 'd', 'outcome': 'matched', 'extra': 'x'}]))
        bad.append(dict(good, steps=[{'step': 'd'}]))
        bad.append(dict(good, steps=[{'step': 'd', 'outcome': False}]))
        bad.append(dict(good, hooks=dict(good['hooks'], extra=[])))
        bad.append(dict(good, hooks={key: value for key, value in good['hooks'].items() if key != 'missing'}))
        bad.append(dict(good, hooks=dict(good['hooks'], missing=[3])))
        for errno_value in (13, '-1', '1.5', ' 13', '', 'EACCES', True):
            bad.append(dict(good, hooks=dict(good['hooks'], error=dict(good['hooks']['error'], errno=errno_value))))
        bad.append(dict(good, hooks=dict(good['hooks'], error={'conflict': ['/a']})))
        bad.append(dict(good, status='done'))
        bad.append(dict(good, remedy=5))
        bad.append(['not', 'a', 'mapping'])
        for mapping in bad:
            with self.subTest(mapping=mapping):
                with self.assertRaises(checkout_cli.AnswerFault):
                    checkout_cli.answer_from_mapping(mapping)

    def test_render_key_selection(self):
        cases = [
            (answer('refused', 'checkout_registered_elsewhere', {'other_project': 'b', 'other_repository': 'r'}),
             'checkout_registered_elsewhere'),
            (answer('refused', 'checkout_registered_elsewhere', {'other_project': 'b'}),
             'checkout_registered_elsewhere.name_unread'),
            (answer('refused', 'checkout_registered_elsewhere', {'project': 'b'}),
             'checkout_registered_elsewhere.record_missing'),
            (answer('refused', 'runtime_not_ready', steps=[('a', 'verified'), ('b', 'locked'), ('c', 'keys_read')]),
             'runtime_not_ready'),
            (answer('refused', 'runtime_not_ready', {'project': PROJECT, 'repository': REPOSITORY},
                    [('e', 'installed'), ('f', 'new')]), 'runtime_not_ready.late'),
            (answer('refused', 'runtime_not_ready', {'project': PROJECT, 'repository': REPOSITORY},
                    [('e', 'installed')]), 'runtime_not_ready.late'),
            (answer('refused', 'project_unknown', {'project': PROJECT}), 'project_unknown'),
        ]
        for mapping, key in cases:
            with self.subTest(key=key):
                self.assertEqual(checkout_cli.render_key(checkout_cli.answer_from_mapping(mapping)), key)
        with self.assertRaises(checkout_cli.AnswerFault):
            rendered(answer('refused', 'checkout_registered_elsewhere', {'other_repository': 'r'}))

    def test_late_refusal_names_effects(self):
        for outcome, line in (('new', "This checkout's id file was written."),
                              ('kept', "This checkout's id file was kept.")):
            with self.subTest(outcome=outcome):
                mapping = answer('refused', 'runtime_not_ready', {'project': PROJECT, 'repository': REPOSITORY},
                                 [('a', 'verified'), ('b', 'locked'), ('c', 'keys_read'), ('d', 'clear'),
                                  ('e', 'installed'), ('f', outcome)])
                self.assertEqual(rendered(mapping).splitlines(), [
                    "The engine cannot read this project's records right now, so this registration attempt did not finish.",
                    "The kit's hooks are installed.", line,
                    'Run `adt engine status`, then run the same command again; it is safe and never ends a registration.'])
                self.assertNotIn('Nothing changed', rendered(mapping))

    def test_step_d_not_ready_is_not_late(self):
        mapping = answer('refused', 'runtime_not_ready', {},
                         [('a', 'verified'), ('b', 'locked'), ('c', 'keys_read')])
        self.assertEqual(rendered(mapping), "The engine cannot read this project's records right now. "
                                            "Nothing changed. Run `adt engine status`, then run the same command again.")

    def test_late_refusal_incomplete_progress(self):
        for steps in ([('e', 'other'), ('f', 'new')], [('f', 'new')]):
            with self.subTest(steps=steps):
                mapping = answer('refused', 'runtime_not_ready', {}, steps)
                self.assertEqual(rendered(mapping).splitlines(), [
                    "The engine cannot read this project's records right now, so this registration attempt did not finish.",
                    'What the command did to this checkout before stopping could not be read.',
                    'Run `adt engine status`, then run the same command again; it is safe and never ends a registration.'])
        with self.assertRaises(checkout_cli.AnswerFault):
            checkout_cli.answer_from_mapping(answer('refused', 'runtime_not_ready', {}, [('e', 3)]))


class StepOneTests(unittest.TestCase):
    def test_register_repository_name(self):
        for name in ('Repo', 'a b', 'a.b', 'a/b', 'a@b', 'a:b', '-ab', '', 'a' * 33):
            with self.subTest(name=name):
                run = Harness()
                self.assertEqual(run.register(repository=name), 1)
                self.assertEqual(run.text, f'{json.dumps(name, ensure_ascii=False)} is not a repository name '
                                           'the kit accepts. Use 1 to 32 characters of lowercase letters, digits '
                                           'and hyphens, starting with a letter or digit. Nothing changed.')
                self.assertEqual((run.resolve_calls, run.connect_calls, run.confirm_calls), ([], [], []))
        run = Harness()
        self.assertEqual(run.register(repository='a' * 32), 0)
        self.assertEqual(run.resolve_calls, [TOP])

    def test_terminal_step1_uses_resolver(self):
        for command in ('register', 'unregister'):
            with self.subTest(command=command):
                run = Harness(act_answer=UNREGISTERED if command == 'unregister' else REGISTERED)
                self.assertEqual(getattr(run, command)(), 0)
                self.assertEqual(run.resolve_calls, [TOP])
                run = Harness(resolved=SimpleNamespace(kind='not_a_checkout', git_message=None))
                self.assertEqual(getattr(run, command)(), 1)
                self.assertEqual(run.text, '/work/web is not a Git checkout with a working tree. Nothing changed.')
                suffix = '; try again.' if command == 'register' else '.\n' + _RETRY
                run = Harness(resolved=SimpleNamespace(kind='git_no_answer', git_message='fatal: one\nfatal: two'))
                self.assertEqual(getattr(run, command)(), 1)
                self.assertEqual(run.text, 'Git did not answer for /work/web: fatal: one\nfatal: two. '
                                           'Nothing changed' + suffix)
                run = Harness(resolved=SimpleNamespace(kind='git_no_answer', git_message=None))
                self.assertEqual(getattr(run, command)(), 1)
                self.assertEqual(run.text, 'Git did not answer for /work/web: no answer within 10 seconds. '
                                           'Nothing changed' + suffix)
                self.assertEqual(run.confirm_calls, [])
                run = Harness()
                with tempfile.TemporaryDirectory() as folder:
                    cwd = os.getcwd()
                    os.chdir(folder)
                    try:
                        inside = os.getcwd()
                        getattr(run, command)(checkout='sub')
                    finally:
                        os.chdir(cwd)
                    self.assertEqual(run.resolve_calls, [os.path.join(inside, 'sub')])

    def test_register_args_and_act_line(self):
        run = Harness()
        self.assertEqual(run.register(), 0)
        self.assertEqual(run.client.calls, [('checkout.route', {'git_common_dir': COMMON, 'project': PROJECT,
                                                                'repository': REPOSITORY})])
        purpose, args, act_line = run.confirm_calls[0]
        self.assertEqual(purpose, 'checkout_register')
        self.assertEqual(args, {'project': PROJECT, 'repository': REPOSITORY, 'git_common_dir': COMMON,
                                'worktree_path': TOP})
        self.assertEqual(act_line, 'Register the checkout /work/web with alpha as web.')
        run = Harness(act_answer=UNREGISTERED)
        self.assertEqual(run.unregister(), 0)
        purpose, args, act_line = run.confirm_calls[0]
        self.assertEqual((purpose, args), ('checkout_unregister', {'git_common_dir': COMMON, 'worktree_path': TOP}))
        self.assertEqual(act_line, 'Unregister the checkout /work/web.')

    def test_step1_decision_by_path(self):
        own = os.path.join(COMMON, 'hooks')
        for decision, expected in (
            (SimpleNamespace(kind='hooks_dir_elsewhere', git_dir='.', scope='local', value='/srv/hooks'),
             "This checkout's Git runs hooks from /srv/hooks, set in local. The kit only installs its hooks "
             f"into the checkout's own hooks folder. Nothing changed. Move these hooks into {own} and remove "
             "the setting, then run this again."),
            (SimpleNamespace(kind='hooks_not_a_folder', what='file', target=None),
             f"The checkout's hooks folder {own} is a file, not a folder. Nothing changed. "
             "Replace it with a folder, then run this again."),
        ):
            with self.subTest(kind=decision.kind):
                run = Harness(decision=decision)
                self.assertEqual(run.register(), 1)
                self.assertEqual(run.text, expected)
                self.assertEqual((run.decide_calls, run.connect_calls, run.confirm_calls), ([COMMON], [], []))
        for kind in ('hooks_state', 'hooks_unreadable', 'git_too_old', 'a_kind_not_known'):
            with self.subTest(kind=kind):
                run = Harness(decision=SimpleNamespace(kind=kind))
                self.assertEqual(run.register(), 0)
                self.assertEqual(len(run.confirm_calls), 1)
        run = Harness()
        run.decide_by_path = lambda common: (_ for _ in ()).throw(OSError(13, 'denied'))
        self.assertEqual(run.register(), 0)
        run = Harness(act_answer=UNREGISTERED,
                      decision=SimpleNamespace(kind='hooks_dir_elsewhere', git_dir='.', scope='local', value='/x'))
        self.assertEqual(run.unregister(), 0)
        self.assertEqual(run.decide_calls, [])

    def test_step1_decision_on_a_real_clone(self):
        """Platform 173910: a local core.hooksPath refuses at step 1 with no challenge."""

        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {
                'HOME': os.path.realpath(folder), 'XDG_CONFIG_HOME': os.path.join(os.path.realpath(folder), 'xdg')}):
            clone = os.path.join(os.path.realpath(folder), 'clone')
            env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
            subprocess.run(['git', 'init', '-q', clone], check=True, env=env)
            subprocess.run(['git', '-C', clone, 'config', 'core.hooksPath', os.path.join(folder, 'other')],
                           check=True, env=env)

            def decide(common):
                fd = os.open(common, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    return hook_files.inspect_hooks(fd)
                finally:
                    os.close(fd)

            run = Harness()
            run.resolve = hook_files.resolve_checkout_path
            run.decide_by_path = decide
            self.assertEqual(run.register(checkout=clone), 1)
            self.assertIn('set in local', run.text)
            self.assertEqual((run.connect_calls, run.confirm_calls), ([], []))


class PrecheckTests(unittest.TestCase):
    def refused_before_password(self, route_answer, expected):
        run = Harness(route_answer=route_answer)
        self.assertEqual(run.register(), 1)
        self.assertEqual(run.text, expected)
        self.assertEqual(run.confirm_calls, [])
        return run

    def test_precheck_asks_no_password(self):
        elsewhere = ('This checkout is registered with beta as api. Nothing changed. '
                     'Run `adt checkout unregister --checkout /work/web` first, then register it again.')
        cases = [
            (route(open_on_inode='true', project='beta', repository='api'), elsewhere),
            (route(open_on_inode='true', project=PROJECT, repository='api'),
             'This checkout is registered with alpha as api. Nothing changed. '
             'Run `adt checkout unregister --checkout /work/web` first, then register it again.'),
            (route(open_on_inode='true', project=PROJECT, repository=REPOSITORY),
             'This checkout has an open registration for alpha as web, but its id file is missing or names '
             'another registration. Nothing changed. Run `adt checkout unregister --checkout /work/web` first, then register it again.'),
            (route(repository_state='new_unservable'),
             'The project alpha is stopped, and web is a new repository name for it. Nothing changed. '
             'Start the project, then run this again.'),
            (api_client.ApiErrorValue('E_API_NOT_FOUND', 'not_found', {'kind': 'project_unknown'}, ''),
             'There is no project named alpha. Nothing changed. Check the name, then run this again.'),
            (api_client.ApiErrorValue('E_API_UNAVAILABLE', 'unavailable', {'kind': 'runtime_not_ready'}, ''),
             "The engine cannot read this project's records right now. Nothing changed. "
             "Run `adt engine status`, then run the same command again."),
        ]
        for route_answer, expected in cases:
            with self.subTest(expected=expected):
                self.refused_before_password(route_answer, expected)
        for passing in (route(), route(repository_state='known'),
                        route(registered='true', open_on_inode='true', project=PROJECT, repository=REPOSITORY,
                              repository_id='r1', pending='true', repository_state='known')):
            with self.subTest(passing=passing):
                run = Harness(route_answer=passing)
                self.assertEqual(run.register(), 0)
                self.assertEqual(len(run.confirm_calls), 1)

    def test_new_unservable_precheck_unchanged(self):
        self.refused_before_password(
            route(repository_state='new_unservable'),
            'The project alpha is stopped, and web is a new repository name for it. Nothing changed. '
            'Start the project, then run this again.')

    def test_precheck_reads_wire_strings(self):
        self.refused_before_password(
            route(registered='false', open_on_inode='true', project=PROJECT, repository=REPOSITORY),
            'This checkout has an open registration for alpha as web, but its id file is missing or names '
            'another registration. Nothing changed. Run `adt checkout unregister --checkout /work/web` first, then register it again.')
        for field in ('registered', 'open_on_inode', 'pending', 'repository_name_unread'):
            for value in (True, False, 'True', '1', '', None):
                with self.subTest(field=field, value=value):
                    run = Harness(route_answer=route(**{field: value}))
                    self.assertEqual(run.register(), 1)
                    self.assertEqual(run.text, _PRE + 'Run the same command again.')
                    self.assertEqual(run.confirm_calls, [])
        for broken in (route(repository_state='other'), route(project=3), {'registered': 'false'},
                       dict(route(), extra='x'), ['x']):
            with self.subTest(broken=broken):
                run = Harness(route_answer=broken)
                self.assertEqual(run.register(), 1)
                self.assertEqual(run.text, _PRE + 'Run the same command again.')

    def test_precheck_not_ready_two_inputs(self):
        not_ready = ("The engine cannot read this project's records right now. Nothing changed. "
                     "Run `adt engine status`, then run the same command again.")
        self.refused_before_password(
            route(open_on_inode='true', project=PROJECT, repository_name_unread='true', repository_state='known'),
            not_ready)
        self.refused_before_password(
            api_client.ApiErrorValue('E_API_UNAVAILABLE', 'unavailable', {'kind': 'runtime_not_ready'}, ''),
            not_ready)

    def test_precheck_same_project_unread_name(self):
        self.refused_before_password(
            route(registered='true', open_on_inode='true', project=PROJECT, repository_name_unread='true'),
            "The engine cannot read this project's records right now. Nothing changed. "
            "Run `adt engine status`, then run the same command again.")

    def test_clear_route_null_name_is_not_missing(self):
        run = Harness(route_answer=route(open_on_inode='false', repository=None, repository_name_unread='false'))
        self.assertEqual(run.register(), 0)
        self.assertEqual(len(run.confirm_calls), 1)

    def test_missing_record_never_reads_as_refused(self):
        for project in (PROJECT, 'beta'):
            with self.subTest(project=project):
                self.refused_before_password(
                    route(open_on_inode='true', project=project, repository=None),
                    f"This checkout is registered with {project}, but that project's records do not name its "
                    "repository. Nothing changed. Run `adt checkout unregister --checkout /work/web` first, then register it again.")

    def test_precheck_missing_row_refused(self):
        run = self.refused_before_password(
            route(registered='true', open_on_inode='true', project=PROJECT, repository=None),
            "This checkout is registered with alpha, but that project's records do not name its repository. "
            "Nothing changed. Run `adt checkout unregister --checkout /work/web` first, then register it again.")
        self.assertEqual(run.client.calls[0][0], 'checkout.route')

    def test_route_unread_name_for_other_project(self):
        self.refused_before_password(
            route(open_on_inode='true', project='beta', repository_name_unread='true', repository_state=None),
            "This checkout is registered with beta; its repository's name cannot be read right now. "
            "Nothing changed. Run `adt checkout unregister --checkout /work/web` first, then register it again.")


class ServiceTests(unittest.TestCase):
    def test_no_service_refuses(self):
        words = 'The engine is not running. Nothing changed. Start it, then run this again.'
        for command in ('register', 'unregister'):
            if command == 'unregister':
                words = 'The engine is not running. Nothing changed. Start it.\n' + _RETRY
            with self.subTest(command=command, how='no target'):
                run = Harness(service=False)
                self.assertEqual(getattr(run, command)(), 1)
                self.assertEqual(run.text, words)
                self.assertEqual(run.confirm_calls, [])
            for failure in (api_client.EndpointUnavailable('not_performed'), api_client.LocalRefusal('endpoint_not_selected')):
                with self.subTest(command=command, failure=failure):
                    run = Harness()
                    run.client = FakeClient([failure])
                    self.assertEqual(getattr(run, command)(), 1)
                    self.assertEqual(run.text, words)
                    self.assertEqual(run.confirm_calls, [])
                    self.assertEqual(run.client.closed, 1)

    def test_one_confirmation_per_command(self):
        for command, act in (('register', REGISTERED), ('unregister', UNREGISTERED)):
            with self.subTest(command=command):
                run = Harness(act_answer=act)
                self.assertEqual(getattr(run, command)(), 0)
                self.assertEqual(len(run.confirm_calls), 1)
                self.assertEqual([call[0] for call in run.client.calls], ['checkout.route'])
                self.assertEqual(run.client.closed, 1)

    def test_exit_codes(self):
        partial = answer('partial', 'registered', {'project': PROJECT, 'repository': REPOSITORY},
                         [('i', 'owed')], hooks('hooks_state'))
        for act, code in ((REGISTERED, 0), (answer('ok', 'already_registered',
                                                    {'project': PROJECT, 'repository': REPOSITORY}), 0),
                          (answer('refused', 'checkout_busy'), 1), (partial, 2),
                          ({'status': 'ok'}, 1)):
            with self.subTest(act=act):
                self.assertEqual(Harness(act_answer=act).register(), code)

    def test_act_not_sent_and_answer_lost(self):
        run = Harness(confirm_raises=operator_terminal.ActNotSent('The operator check was refused.'))
        self.assertEqual(run.register(), 1)
        self.assertEqual(run.out, ['The operator check was refused.', checkout_cli.NOT_SENT_LINE])
        run = Harness(confirm_raises=operator_terminal.ActNotSent(None))
        self.assertEqual(run.register(), 1)
        self.assertEqual(run.out, [checkout_cli.NOT_SENT_LINE])
        run = Harness(confirm_raises=operator_terminal.ActAnswerLost('lost'))
        self.assertEqual(run.unregister(), 1)
        self.assertEqual(run.out, [
            'lost', _LOST + _RETRY])
        run = Harness(act_answer=api_client.ApiErrorValue('E_API_ADMISSION', 'admission',
                                                          {'kind': 'challenge_expired'}, ''))
        self.assertEqual(run.register(), 1)
        self.assertEqual(run.text, 'The engine refused the act: E_API_ADMISSION challenge_expired. Nothing changed.')

    def test_unreadable_act_answer_words(self):
        for command in ('register', 'unregister'):
            with self.subTest(command=command):
                run = Harness(act_answer={'status': 'ok'})
                self.assertEqual(getattr(run, command)(), 1)
                self.assertEqual(run.out, [
                    _LOST + (_RETRY if command == 'unregister' else _SAFE)])

    def test_checkout_handler_fault_words(self):
        fault = api_client.ApiErrorValue('E_API_INTERNAL', 'internal', {'kind': 'handler_fault'}, '')
        for command in ('register', 'unregister'):
            with self.subTest(command=command):
                run = Harness(act_answer=fault)
                self.assertEqual(getattr(run, command)(), 1)
                self.assertEqual(run.text, _FAULT + (_RETRY if command == 'unregister' else _SAFE))

    def test_folder_unreadable_words_by_act(self):
        unreadable = answer('refused', 'checkout_folder_unreadable',
                            {'git_common_dir': COMMON, 'error_name': 'EACCES', 'error_message': 'Permission denied'},
                            [('a', 'verified')])
        run = Harness(act_answer=unreadable)
        self.assertEqual(run.register(), 1)
        self.assertEqual(run.text, "The checkout folder /work/web/.git could not be opened (EACCES: Permission "
                                   "denied). Nothing changed. Fix the folder's permissions or the disk, then run "
                                   "this again.")
        run = Harness(act_answer=unreadable)
        self.assertEqual(run.unregister(), 1)
        self.assertEqual(run.text, 'The checkout folder /work/web/.git could not be opened (EACCES: Permission '
                                   'denied). Nothing was unregistered, and no registration was changed. Fix the '
                                   "folder's permissions or the disk.\n" + _RETRY)
        gone = answer('refused', 'not_a_checkout', {'path': TOP}, [('a', 'verified')])
        run = Harness(act_answer=gone)
        self.assertEqual(run.register(), 1)
        self.assertEqual(run.text, '/work/web is not a Git checkout with a working tree. Nothing changed.')

    def test_store_root_reaches_connect(self):
        run = Harness()
        run.register(store_root='/stores/one')
        self.assertEqual(run.connect_calls, ['/stores/one'])


class GroupTests(unittest.TestCase):
    @staticmethod
    def parse(*argv):
        parser = argparse.ArgumentParser()
        commands = parser.add_subparsers(dest='command')
        checkout_cli.checkout_group(lambda path: None, lambda common: None,
                                    confirm=lambda *a, **k: None, out=lambda line: None).build(commands)
        return parser.parse_args(list(argv))

    @staticmethod
    def help_group():
        return checkout_cli.checkout_group(Mock(), Mock(), confirm=Mock(), connect=Mock(), out=Mock())

    def test_parent_help_shows_operator_commands(self):
        expected = (
            "Only the operator runs these commands, in their own terminal. Each asks for the password once.\n"
            "\n"
            "  adt checkout register --project NAME --repository NAME [--checkout PATH] [--store-root PATH]\n"
            "  adt checkout unregister [--checkout PATH] [--store-root PATH]\n"
        )
        with patch.dict(os.environ, COLUMNS='40', NO_COLOR='1'), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(adt_cli.main(['checkout', '--help'], groups=[self.help_group()]), 0)
        self.assertIn(expected, output.getvalue())

    def test_operator_syntax_matches_parsers(self):
        with patch.dict(os.environ, NO_COLOR='1', COLUMNS='120'):
            root = argparse.ArgumentParser(prog='adt')
            commands = root.add_subparsers()
            self.help_group().build(commands)
            parent = commands.choices['checkout']
            actions, = (a for a in parent._actions if isinstance(a, argparse._SubParsersAction))
            lines = (parent.epilog or '').splitlines()
            for name in ('register', 'unregister'):
                usage = actions.choices[name].format_usage().removeprefix('usage: ').replace('[-h]', '')
                actual = [line.strip() for line in lines if line.startswith(f'  adt checkout {name} ')]
                self.assertEqual(actual, [' '.join(usage.split())], name)

    def test_help_exits_without_dispatch(self):
        calls = [Mock() for _ in range(5)]
        resolve, decide, connect, confirm, out = calls
        group = checkout_cli.checkout_group(resolve, decide, connect=connect, confirm=confirm, out=out)
        for args in ([], ['register'], ['unregister']):
            for flag in ('-h', '--help'):
                with self.subTest(args=args, flag=flag), redirect_stdout(io.StringIO()):
                    self.assertEqual(adt_cli.main(['checkout', *args, flag], groups=[group]), 0)
                    for call in calls:
                        call.assert_not_called()

    def check_guard(self, text, expected):
        for tool, key in (('Bash', 'command'), ('exec_command', 'cmd')):
            with self.subTest(tool=tool, text=text):
                self.assertEqual(g.classify_tool(tool, {key: text}, (), cwd='/r', home='/home/u'), expected)

    def test_parent_help_passes_guard(self):
        for flag, suffix in itertools.product(('-h', '--help'), ('', ' 2>&1')):
            self.check_guard(f'adt checkout {flag}{suffix}', None)

    def test_help_beside_registration_refused(self):
        for flag in ('-h', '--help'):
            help_text = f'adt checkout {flag}'
            for action in ('adt checkout register --project p --repository r', 'adt checkout unregister'):
                for join in (' && ', '; ', ' | ', '\n'):
                    for pair in ((help_text, action), (action, help_text)):
                        self.check_guard(join.join(pair), g.Match('operator-only'))

    def test_child_help_stays_refused(self):
        for action, flag in itertools.product(('register', 'unregister'), ('-h', '--help')):
            self.check_guard(f'adt checkout {action} {flag}', g.Match('operator-only'))

    def test_group_parses_both_commands(self):
        args = self.parse('checkout', 'register', '--project', 'p', '--repository', 'r')
        self.assertEqual((args.project, args.repository, args.checkout, args.store_root), ('p', 'r', None, None))
        args = self.parse('checkout', 'unregister', '--checkout', '/c', '--store-root', '/s')
        self.assertEqual((args.checkout, args.store_root), ('/c', '/s'))
        for argv in (('checkout',), ('checkout', 'register', '--project', 'p'),
                     ('checkout', 'unregister', '--project', 'p')):
            with self.subTest(argv=argv), self.assertRaises(SystemExit):
                self.parse(*argv)

    def test_marked_session_refused(self):
        for text in ('adt checkout register --project p --repository r', 'adt checkout unregister',
                     'adt checkout register --project p --repository r --checkout /c --store-root /s'):
            with self.subTest(text=text):
                match = g.classify_tool('Bash', {'command': text}, frozenset(), cwd='/r', home='/home/u')
                self.assertEqual(match, g.Match('operator-only'))


class RealWireTests(unittest.TestCase):
    """The renderer over Task 3's real `answer_mapping` and hooks producers (run after the rebase)."""

    @staticmethod
    def wire(status, code, steps=(), values=None, hooks=None, remedy=None):
        return acts.answer_mapping(acts.ActAnswer(
            status, code, tuple(acts.StepOutcome(step, outcome) for step, outcome in steps),
            remedy=remedy, values=dict(values or {}), hooks=hooks))

    def test_render_key_selection_from_the_act(self):
        early = [('a', 'verified'), ('b', 'locked'), ('c', 'keys_read')]
        late = early + [('d', 'clear'), ('e', 'installed'), ('f', 'kept')]
        cases = [
            (self.wire('refused', 'checkout_registered_elsewhere', early,
                       {'other_project': 'b', 'other_repository': 'r'}), 'checkout_registered_elsewhere'),
            (self.wire('refused', 'checkout_registered_elsewhere', early, {'other_project': 'b'}),
             'checkout_registered_elsewhere.name_unread'),
            (self.wire('refused', 'checkout_registered_elsewhere', early, {'project': 'b'}),
             'checkout_registered_elsewhere.record_missing'),
            (self.wire('refused', 'runtime_not_ready', early), 'runtime_not_ready'),
            (self.wire('refused', 'runtime_not_ready', late, {'project': PROJECT, 'repository': REPOSITORY}),
             'runtime_not_ready.late'),
            (self.wire('refused', 'new_unservable', late, {'project': PROJECT, 'repository': REPOSITORY}),
             'new_unservable.late'),
        ]
        for mapping, key in cases:
            with self.subTest(key=key):
                self.assertEqual(checkout_cli.render_key(checkout_cli.answer_from_mapping(mapping)), key)

    def test_partials_from_the_real_hooks_producers(self):

        inspected = acts._inspected_hooks(hook_files.HooksState(('pre-push',), (('reference-transaction',
                                                                                    'old-version'),)))
        mapping = self.wire('partial', 'registered',
                            [('e', 'installed'), ('f', 'new'), ('g', 'inserted'), ('h', 'registered'),
                             ('i', 'written'), ('j', 'not_clean')],
                            {'project': PROJECT, 'repository': REPOSITORY}, inspected)
        self.assertEqual(rendered(mapping).splitlines()[-2:], [_AFTER, _REPEAT])
        failed = hook_files.RemoveFailed((('reference-transaction', 'deleted'),), (('pre-push', 'absent'),),
                                         hook_files.RemoveError('rename', 'pre-push', 13, None))
        mapping = self.wire('partial', 'unregistered', [('d', 'matched'), ('e', 'ended'), ('f', 'deleted'),
                                                       ('g', 'remove_failed')], {}, acts._removal_hooks(failed))
        self.assertEqual(rendered(mapping).splitlines(), [
            'The registration is ended.', "The project's records of this checkout are ended.",
            "This checkout's id file was deleted.",
            'Your own hook, saved as pre-push.adt-local, was not put back as pre-push.',
            f'The kit could not restore your saved hook pre-push ({os.strerror(13)}).', _LATE])
        conflict = hook_files.RemoveFailed((), (('pre-push', 'conflict'),),
                                           hook_files.RemoveError('rename', 'pre-push', None,
                                                                  ('/h/pre-push', '/h/pre-push.adt-local')))
        mapping = self.wire('partial', 'unregistered', [('g', 'remove_failed')], {}, acts._removal_hooks(conflict))
        self.assertIn("pre-push holds a hook that is not the kit's", rendered(mapping))

    def test_superseded_reads_the_route_path(self):
        mapping = self.wire('partial', 'already_registered', [('h', 'already_registered'), ('i', 'superseded'),
                                                             ('j', 'clean')],
                            {'project': PROJECT, 'repository': REPOSITORY, 'worktree_path': TOP})
        self.assertIn('not updated for /work/web:', rendered(mapping))


class CheckoutRuntimeTests(unittest.TestCase):
    def test_private_runtime(self):
        fixture = RealServiceTests()
        act_tests.check_private_runtime(self, fixture, fixture.serve)


class RealServiceTests(unittest.TestCase):
    """The real commands against a real started service and Adapter's real hook functions.

    Only the operator's password is a stand-in: `prove` returns fixed bytes and the service's
    signature check returns the terminal principal, counted.
    """

    def setUp(self):
        from relay_engine.tests import test_checkout_acts as acts_fixture

        acts_fixture.ServiceIntakeTests.setUp(self)
        self.acts_fixture = acts_fixture
        self.launcher = __import__('runpy').run_path(
            os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), 'adt'))
        env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
        self.clone = str(self.base / 'clone')
        subprocess.run(['git', 'init', '-q', self.clone], check=True, env=env)

    def serve(self):
        import threading

        service = self.acts_fixture.ServiceIntakeTests.started(self, checkout_hooks=self.launcher['checkout_hooks']())
        thread = threading.Thread(target=service.serve_forever)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(service.stop)
        self.verified = []
        terminal = service.operation_ports['operator.terminal-act']

        def verify(message, signature):
            self.verified.append(signature)
            return self.acts_fixture.TERMINAL

        patcher = __import__('unittest.mock', fromlist=['patch']).patch.object(terminal, '_verify', verify)
        patcher.start()
        self.addCleanup(patcher.stop)
        return service

    def command(self, service, action, **fields):
        import functools

        self.proved = []

        def prove(message, act_line):
            self.proved.append(act_line)
            return b'signature'

        def connect(_store_root):
            return api_client.ApiClient.open(api_client.read_ready_file(service.ready_path))

        out = []
        confirm = functools.partial(self.launcher['confirm_with_service'], prove=prove, show=lambda line: None)
        if action == 'register':
            args = argparse.Namespace(project=fields.get('project', 'service'),
                                      repository=fields.get('repository', 'repo-a'),
                                      checkout=self.clone, store_root=None)
            code = checkout_cli.run_register(args, resolve=self.launcher['checkout_hooks']()['resolve_checkout_path'],
                                             decide_by_path=self.launcher['checkout_decide_by_path'],
                                             connect=connect, confirm=confirm, out=out.append)
        else:
            args = argparse.Namespace(checkout=self.clone, store_root=None)
            code = checkout_cli.run_unregister(args, resolve=self.launcher['checkout_hooks']()['resolve_checkout_path'],
                                               connect=connect, confirm=confirm, out=out.append)
        return code, out

    def test_one_confirmation_per_command_through_the_service(self):
        service = self.serve()
        code, out = self.command(service, 'register')
        self.assertEqual((code, out), (0, ["Registered this checkout with service as repo-a. "
                                           "The kit's hooks are installed and checked."]))
        self.assertEqual((len(self.proved), len(self.verified)), (1, 1))
        self.assertTrue(os.path.exists(os.path.join(self.clone, '.git', 'adt-checkout-id')))
        code, out = self.command(service, 'register')
        self.assertEqual((code, out), (0, ['This checkout is already registered with service as repo-a. '
                                           "The kit's hooks are installed and checked."]))
        self.assertEqual((len(self.proved), len(self.verified)), (1, 2))

    def test_precheck_refuses_before_the_password_through_the_service(self):
        service = self.serve()
        self.assertEqual(self.command(service, 'register')[0], 0)
        self.verified.clear()
        code, out = self.command(service, 'register', repository='repo-b')
        self.assertEqual((code, out), (1, ['This checkout is registered with service as repo-a. Nothing changed. '
                                           f'Run `adt checkout unregister --checkout {shlex.quote(os.path.realpath(self.clone))}` first, then register it again.']))
        self.assertEqual((self.proved, self.verified), ([], []))
        code, out = self.command(service, 'register', project='nobody')
        self.assertEqual((code, out), (1, ['This checkout is registered with service as repo-a. Nothing changed. '
                                           f'Run `adt checkout unregister --checkout {shlex.quote(os.path.realpath(self.clone))}` first, then register it again.']))

    def test_unregister_through_the_service(self):
        service = self.serve()
        self.assertEqual(self.command(service, 'register')[0], 0)
        code, out = self.command(service, 'unregister')
        self.assertEqual((code, out), (0, ["Unregistered this checkout. The kit's hooks are removed."]))
        self.assertEqual((len(self.proved), len(self.verified)), (1, 2))
        self.assertFalse(os.path.exists(os.path.join(self.clone, '.git', 'adt-checkout-id')))
        code, out = self.command(service, 'unregister')
        self.assertEqual((code, out), (0, ['This checkout had no open registration.']))


class CommandDeathTests(RealServiceTests):
    """r12 section 11 `test_command_death_keeps_the_lock` (review 070146 R2's trace).

    The service runs in this process; the command runs in a child process and is killed by its pid.
    """

    COMMAND = r'''
import functools, runpy, sys, argparse
sys.path.insert(0, sys.argv[1])
from relay_engine import api_checkout, api_writer
from relay_engine.tests import test_checkout_settle as settle
from relay_engine import api_client, checkout_cli
launcher = runpy.run_path(sys.argv[2])
hold_lock = sys.argv[5] == 'command-holds-lock'
held = []
def connect(_root):
    return api_client.ApiClient.open(api_client.read_ready_file(sys.argv[3]))
def prove(message, act_line):
    if hold_lock:
        from relay_engine import checkout_lock
        held.append(checkout_lock.hold(sys.argv[6]))
    return b'signature'
confirm = functools.partial(launcher['confirm_with_service'], prove=prove, show=lambda line: None)
args = argparse.Namespace(project='service', repository='repo-a', checkout=sys.argv[4], store_root=None)
sys.exit(checkout_cli.run_register(args, resolve=launcher['checkout_hooks']()['resolve_checkout_path'],
                                   decide_by_path=launcher['checkout_decide_by_path'], connect=connect,
                                   confirm=confirm, out=print))
'''

    def database_rows(self, path, sql):
        import sqlite3
        from contextlib import closing as closed

        with closed(sqlite3.connect(f'file:{path}?mode=ro', uri=True)) as conn:
            return conn.execute(sql).fetchall()

    def routes(self):
        from relay_engine import store_layout

        return self.database_rows(store_layout.catalogue_path(self.base / 'store'),
                                  'SELECT checkout_id, ended_at, ledger_synced_at FROM checkout_routes '
                                  'ORDER BY created_at')

    def ledger_rows(self):
        from relay_engine import store_layout

        return self.database_rows(store_layout.ledger_path(self.base / 'store', self.acts_fixture.P),
                                  'SELECT checkout_id, ended_at FROM repository_checkouts ORDER BY path')

    def owed_route(self, service):
        """Route R open, its marker NULL and no ledger row: the first registration's write fails."""
        from unittest.mock import patch
        from relay_engine import checkout_acts, checkout_store

        unwritten = object()
        real_result = checkout_acts.job_result

        def not_written(conn, route, *, now_ms):
            return unwritten

        def rolled_back(outcome):
            result = real_result(outcome)
            return checkout_acts.JobResult('rolled_back') if result.value is unwritten else result

        with patch.object(checkout_store, 'write_ledger_row_step', not_written), \
                patch.object(checkout_acts, 'job_result', rolled_back):
            code, out = self.command(service, 'register')
        self.assertEqual(code, 2, out)
        [(route_id, ended, marker)] = self.routes()
        self.assertEqual((ended, marker), (None, None))
        self.assertEqual(self.ledger_rows(), [])
        return route_id

    def run_trace(self, *, command_holds_lock=False):
        wait_failures = []
        self.addCleanup(self.assertEqual, wait_failures, [])
        import signal
        import threading
        from unittest.mock import patch
        from relay_engine import checkout_lock, checkout_store

        service = self.serve()
        route_id = self.owed_route(service)
        from relay_engine import checkout_acts

        paused, release = threading.Event(), threading.Event()

        class BarrierBeforeSubmit:
            """`_owed_work` looks up the write step after reading R as owing it and before submitting it."""

            def __getattr__(self, name):
                if name == 'write_ledger_row_step':
                    paused.set()
                    if not release.wait(180):
                        wait_failures.append('__getattr__: release wait returned False')
                return getattr(checkout_store, name)

        stack = __import__('contextlib').ExitStack()
        self.addCleanup(stack.close)
        self.addCleanup(release.set)
        stack.enter_context(patch.object(checkout_acts, 'checkout_store', BarrierBeforeSubmit()))
        if command_holds_lock:
            class Unlocked:
                def __init__(self, fd):
                    info = os.fstat(fd)
                    self.fd, self.dev, self.ino = fd, info.st_dev, info.st_ino

                def __enter__(self):
                    return self

                def __exit__(self, *exc):
                    os.close(self.fd)

            stack.enter_context(patch.object(checkout_lock, 'hold', lambda path, **_: Unlocked(
                os.open(path, os.O_RDONLY | os.O_DIRECTORY))))
        tools = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
        child = subprocess.Popen(
            [sys.executable, '-I', '-B', '-c', self.COMMAND, tools, os.path.join(tools, 'adt'), service.ready_path,
             self.clone, 'command-holds-lock' if command_holds_lock else 'service-holds-lock',
             os.path.join(self.clone, '.git')],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: child.poll() is None and child.kill())
        self.assertTrue(paused.wait(60), 'the rerun act never reached its owed write')
        os.kill(child.pid, signal.SIGKILL)
        child.wait(60)
        started = time.monotonic()
        busy_code, busy_out = self.command(service, 'unregister')
        waited = time.monotonic() - started
        release.set()
        deadline = time.monotonic() + 60
        while self.routes()[0][2] is None:
            if time.monotonic() >= deadline:
                self.fail('rerun route marker still absent after release')
            time.sleep(0.05)
        end_code, _ = self.command(service, 'unregister') if busy_code != 0 else (0, None)
        return route_id, (busy_code, busy_out, waited), end_code

    def test_command_death_keeps_the_lock(self):
        route_id, (busy_code, busy_out, waited), end_code = self.run_trace()
        self.assertEqual((busy_code, busy_out), (1, [
            'Another kit command is working on this checkout. Nothing changed. Wait until it has finished.', _RETRY]))
        self.assertLess(waited, 12)
        self.assertEqual(end_code, 0)
        [(checkout_id, ended, marker)] = self.routes()
        self.assertEqual(checkout_id, route_id)
        self.assertIsNotNone(ended)
        self.assertIsNotNone(marker)
        [(row_id, row_ended)] = self.ledger_rows()
        self.assertEqual(row_id, route_id)
        self.assertIsNotNone(row_ended, 'an open ledger row stayed for the ended route')

    def test_command_death_control_lock_held_by_the_command(self):
        """Control: erratum 2 r2's lock, held by the command, dies with it.

        The unregistration then ends R while the rerun's act still owes its write, so the busy
        assertion of the test above fails. Store's own-write guard (design erratum 1 G2) keeps the late
        write from reopening the row, so the end state alone no longer tells the two flows apart.
        """
        _route_id, (busy_code, busy_out, _waited), _end = self.run_trace(command_holds_lock=True)
        with self.assertRaises(AssertionError):
            self.assertEqual((busy_code, busy_out), (1, [
                'Another kit command is working on this checkout. Nothing changed. Wait until it has finished.', _RETRY]))
        self.assertEqual(busy_code, 0, busy_out)


# Design errata 11 and 12. Expected output is independent of the renderer.
_AFTER = ('Registered, but the hooks are not as installed: pre-push is missing; reference-transaction is not current. '
          'Run `adt hooks status --checkout /work/web` and fix what its hook lines name; its registration line always reads the default store.')
_CHECKOUT = '/other/checkout folder'
_STORE = '/other/store root'
_ENGINE = "adt engine status --store-root '/other/store root'"
_END = "Run `adt checkout unregister --checkout '/other/checkout folder' --store-root '/other/store root'` first, then register it again."
_RETRY = ('Run the same command again only if this folder has not been registered again since: '
          'it ends whatever registration this folder has when it runs.')
_LATE = ('Then run the same command again, but only if this folder has not been registered again since: '
         "it ends whatever registration this folder has when it runs, and tries to remove the kit's hooks.")
_SAFE = ('Running the same command again is safe: it registers this checkout, says it is already registered, '
         'or refuses; it never ends a registration.')
_REPEAT = 'Then run the same command again; it is safe and never ends a registration.'
_OWED = ("A project's record of this checkout may not be updated yet. Make sure each project this checkout "
         'has been registered to is running.')
_PRE = ("The kit could not read this checkout's registration from the engine, so it did not send the act "
        'and nothing changed. ')
_LOST = "The engine's answer was lost or could not be read, so what it did is not known. "
_FAULT = 'The engine reported a fault while it ran the act, so whether every step finished is not known. '
_RUNTIME = "The engine cannot read this project's records right now"
_INSTALL = "The kit's hooks are installed."
_WRITE = "This checkout's id file was written."
_STOP = 'So this registration attempt did not finish.'
_USTOP = "So this checkout's unregistration did not finish."
_ID = "This checkout's id file in {git_common_dir} could not be "
_DELETE = _ID + "deleted ({error_name}: {error_message}). Fix the folder's permissions or the disk."
_WRITE_FAILED = _ID + 'read or written ({error_name}: {error_message}). It may have changed.'
_FIX = "Fix the folder's permissions or the disk, then run the same command again; it is safe and never ends a registration."
_MISSING = 'This checkout had no open registration.'
_D = {'matched': 'The registration is ended.',
      'unmatched': 'The registration is ended. Its id file was missing or named another registration.',
      'not_registered': _MISSING}
_E = {'ended': "The project's records of this checkout are ended.",
      'unchanged': "The project's records had no open entry for this registration at this path, so they were left as they are.",
      'owed': _OWED}
_F = {'deleted': "This checkout's id file was deleted.", 'absent': 'This checkout had no id file.'}
_G = {'found': "The project's records already name web.", 'inserted': "The project's records now name web.",
      'read_readonly': 'The project alpha is stopped, and its records already name web.'}
_ERR = dict(git_common_dir=COMMON, error_name='EIO', error_message='disk')
_ABC = [('a', 'verified'), ('b', 'locked'), ('c', 'keys_read')]
_CLEAR = _ABC + [('d', 'clear')]
_INSTALLED = _CLEAR + [('e', 'installed')]
_WRITTEN = _INSTALLED + [('f', 'new')]
_NAMES = dict(project=PROJECT, repository=REPOSITORY)


def _runtime_lines(*effects):
    return [_RUNTIME + ', so this registration attempt did not finish.', *effects,
            f'Run `{_ENGINE}`, then run the same command again; it is safe and never ends a registration.']


def _shared_cases(registering):
    retry = _SAFE if registering else _RETRY
    pre = _PRE + ('Run the same command again.' if registering else _RETRY)
    for reply in ({}, api_client.ApiErrorValue('E_API_INTERNAL', 'internal', {'kind': 'handler_fault'}, '')):
        yield 'R5' if registering else 'U4', 'command', dict(route_answer=reply), [pre], 1
    for message in (None, 'declined'):
        yield ('R7' if registering else 'U5', 'command', dict(confirm_raises=operator_terminal.ActNotSent(message)),
               ([message] if message else []) + ['The act was not sent to the engine, so nothing changed.'], 1)
    yield ('R8' if registering else 'U6', 'command', dict(confirm_raises=operator_terminal.ActAnswerLost('lost')),
           ['lost', _LOST + retry], 1)
    fault = api_client.ApiErrorValue('E_API_INTERNAL', 'internal', {'kind': 'handler_fault'}, '')
    denied = api_client.ApiErrorValue('E_API_ADMISSION', 'admission', {'kind': 'challenge_expired'}, '')
    yield 'R9' if registering else 'U7', 'command', dict(act_answer=fault), [_FAULT + retry], 1
    yield ('R10' if registering else 'U8', 'command', dict(act_answer=denied),
           ['The engine refused the act: E_API_ADMISSION challenge_expired. Nothing changed.'], 1)
    yield 'R11' if registering else 'U9', 'command', dict(act_answer={}), [_LOST + retry], 1
    yield ('R2' if registering else 'U1', 'command', dict(resolved=SimpleNamespace(kind='not_a_checkout')),
           [_CHECKOUT + ' is not a Git checkout with a working tree. Nothing changed.'], 1)
    git = f'Git did not answer for {_CHECKOUT}: timeout. Nothing changed'
    yield ('R2' if registering else 'U2', 'command', dict(resolved=SimpleNamespace(kind='git_no_answer', git_message='timeout')),
           [git + '; try again.'] if registering else [git + '.', _RETRY], 1)
    service = 'The engine is not running. Nothing changed. Start it'
    for failure in (dict(service=False), dict(route_answer=OSError())):
        yield ('R4' if registering else 'U3', 'command', failure,
               [service + ', then run this again.'] if registering else [service + '.', _RETRY], 1)


def _refusal(row, code, values, steps, *lines):
    return row, 'answer', answer('refused', code, values, steps), list(lines), 1


def _register_cases():
    yield from _shared_cases(True)
    invalid = ('"BAD" is not a repository name the kit accepts. Use 1 to 32 characters of lowercase letters, '
               'digits and hyphens, starting with a letter or digit. Nothing changed.')
    yield 'R1', 'command', dict(repository='BAD'), [invalid], 1
    yield _refusal('R12', 'repository_name_invalid', dict(name='BAD'), _ABC[:1], invalid)
    yield 'R5', 'command', dict(route_answer=route(open_on_inode='true')), [_PRE + 'Run the same command again.'], 1
    runtime = _RUNTIME + f'. Nothing changed. Run `{_ENGINE}`, then run the same command again.'
    for kind, text in (('runtime_not_ready', runtime), ('project_unknown', 'There is no project named alpha. Nothing changed. Check the name, then run this again.')):
        error = api_client.ApiErrorValue('E_API_INTERNAL', 'internal', {'kind': kind}, '')
        yield 'R6', 'command', dict(route_answer=error), [text], 1
    yield _refusal('R15', 'runtime_not_ready', {}, _ABC, runtime)
    stopped = 'The project alpha is stopped, and web is a new repository name for it'
    early = stopped + '. Nothing changed. Start the project, then run this again.'
    yield 'R6', 'command', dict(route_answer=route(repository_state='new_unservable')), [early], 1
    yield _refusal('R15', 'new_unservable', _NAMES, _ABC, early)
    for code, values, fields, first in (
            ('checkout_registered_elsewhere', dict(other_project='beta', other_repository='api'),
             dict(project='beta', repository='api'), 'This checkout is registered with beta as api.'),
            ('checkout_registered_elsewhere', dict(other_project='beta'), dict(project='beta', repository_name_unread='true'),
             "This checkout is registered with beta; its repository's name cannot be read right now."),
            ('checkout_registered_elsewhere', dict(project='beta'), dict(project='beta'),
             "This checkout is registered with beta, but that project's records do not name its repository."),
            ('checkout_route_unmatched', _NAMES, _NAMES, 'This checkout has an open registration for alpha as web, but its id file is missing or names another registration.'),
            ('project_not_found', dict(project='alpha'), None, 'There is no project named alpha.'),
            ('project_not_active', dict(project='alpha'), None, 'The project alpha is not active.')):
        remedy = _END if fields else ('Check the name, then run this again.' if code == 'project_not_found' else '')
        line = (first + ' Nothing changed. ' + remedy).rstrip()
        if fields:
            yield 'R6', 'command', dict(route_answer=route(open_on_inode='true', **fields)), [line], 1
        yield _refusal('R15', code, values, _ABC, line)
        yield _refusal('R22', code, values, _WRITTEN + [('g', 'found')], first, _STOP, _INSTALL, _WRITE, _G['found'],
                       *([remedy] if remedy else []))
    for code, values, text in (
            ('checkout_busy', {}, 'Another kit command is working on this checkout. Nothing changed. Run this again when it has finished.'),
            ('not_a_checkout', dict(path=_CHECKOUT), _CHECKOUT + ' is not a Git checkout with a working tree. Nothing changed.'),
            ('checkout_lock_failed', _ERR, 'The kit could not lock the checkout folder /work/web/.git (EIO: disk). Nothing changed. Run this again; if it fails again, check the disk.'),
            ('checkout_folder_unreadable', _ERR, "The checkout folder /work/web/.git could not be opened (EIO: disk). Nothing changed. Fix the folder's permissions or the disk, then run this again.")):
        yield _refusal('R13', code, values, _ABC[:1], text)
    yield _refusal('R14', 'checkout_id_file_unreadable', _ERR, _ABC, _ID.format(**_ERR) + "read (EIO: disk). Nothing changed. Fix the file's permissions or the disk, then run this again.")
    yield _refusal('R16b', 'hooks_unreadable', dict(git_message='disk'), _CLEAR, _HOOK_FAILURE)
    yield _refusal('R17', 'checkout_id_file_unreadable', _ERR, _INSTALLED, _WRITE_FAILED.format(**_ERR), _STOP, _INSTALL, _FIX)
    yield _refusal('R18', 'runtime_not_ready', {}, _INSTALLED, *_runtime_lines(_INSTALL))
    yield _refusal('R19', 'runtime_not_ready', {}, _WRITTEN, *_runtime_lines(_INSTALL, _WRITE))
    yield _refusal('R19', 'new_unservable', _NAMES, _WRITTEN, stopped + ', so this registration attempt did not finish.',
                   _INSTALL, _WRITE, 'Start the project, then run the same command again; it is safe and never ends a registration.')
    for g, line in _G.items():
        yield _refusal('R21', 'runtime_not_ready', {}, _WRITTEN + [('g', g)], *_runtime_lines(_INSTALL, _WRITE, line))
    yield from _hook_refusals()
    yield from _registration_results()


_HOOK_FAILURE = ("The kit could not finish installing this checkout's hooks (disk), so this registration attempt "
                 "did not finish. The hooks may have changed. Fix what the message names, then run the same "
                 "command again; it is safe and never ends a registration.")


def _hook_refusals():
    own = COMMON + '/hooks'
    for scope, value, line in (
            ('global', '/home/u/hooks', "This checkout's Git runs hooks from /home/u/hooks, set in your global Git settings. The kit only installs its hooks into the checkout's own hooks folder. Nothing changed. Set `core.hooksPath` in this checkout to /work/web/.git/hooks; your other repositories keep theirs. Then run this again."),
            ('local', '/srv/hooks', "This checkout's Git runs hooks from /srv/hooks, set in local. The kit only installs its hooks into the checkout's own hooks folder. Nothing changed. Move these hooks into /work/web/.git/hooks and remove the setting, then run this again."),
            ('local', '.husky', "This checkout's Git runs hooks from .husky, a folder of the project's own tracked files. The kit only installs its hooks into the checkout's own hooks folder and does not write into the project's files. Nothing changed. Move these hooks into /work/web/.git/hooks and remove the setting, then run this again.")):
        values = dict(scope=scope, value=value, own_hooks=own)
        decision = SimpleNamespace(kind='hooks_dir_elsewhere', **values)
        yield 'R3', 'command', dict(decision=decision), [line], 1
        yield _refusal('R16a', decision.kind, values, _CLEAR, line)
    line = "The checkout's hooks folder /work/web/.git/hooks is a file, not a folder. Nothing changed. Replace it with a folder, then run this again."
    yield 'R3', 'command', dict(decision=SimpleNamespace(kind='hooks_not_a_folder', target=None)), [line], 1
    yield _refusal('R16a', 'hooks_not_a_folder', dict(path=own), _CLEAR, line)
    yield _refusal('R16a', 'git_too_old', dict(found_version='2.25.1'), _CLEAR,
                   'This needs Git 2.47 or later; found 2.25.1. Nothing changed.')
    yield _refusal('R16a', 'local_hook_conflict', dict(name='pre-push'), _CLEAR,
                   'pre-push and pre-push.adt-local both hold hooks of this project. Nothing changed. Keep the one you want at pre-push and delete the other, then run this again.')


def _registration_results():
    found = {'clean': None, 'not_clean': 'pre-push is missing',
             'hooks_dir_elsewhere': "this checkout's Git now runs hooks from another folder",
             'hooks_not_a_folder': "the checkout's hooks folder is no longer a folder",
             'hooks_unreadable': "Git could not read this checkout's hook settings",
             'git_too_old': 'this Git is older than 2.47'}
    ledger = {None: None, 'written': "The project's records of this checkout are updated.", 'owed': _OWED,
              'superseded': "The project's records were not updated for /work/web: they hold a newer entry there, or this registration's entry there is already ended."}
    for h, i, j in itertools.product(('registered', 'already_registered'), ledger, found):
        new = h == 'registered'
        steps = _CLEAR + [('e', 'installed'), ('f', 'new' if new else 'kept'), ('g', 'found'), ('h', h)]
        if i:
            steps.append(('i', i))
        steps.append(('j', j))
        values = dict(_NAMES)
        if i == 'superseded':
            values['worktree_path'] = TOP
        if j == 'clean' and i in (None, 'written'):
            text = 'Registered this checkout with' if new else 'This checkout is already registered with'
            yield ('R23' if new else 'R24', 'answer', answer('ok', h, values, steps),
                   [text + " alpha as web. The kit's hooks are installed and checked."], 0)
            continue
        lines = [_INSTALL, _WRITE if new else "This checkout's id file was kept.", _G['found'],
                 'This checkout is now registered with alpha as web.' if new else 'This checkout was already registered with alpha as web.']
        if i:
            lines.append(ledger[i])
        check = None
        if j != 'clean':
            check = hooks('hooks_state', missing=['pre-push']) if j == 'not_clean' else hooks(j)
            lines.append(f"Registered, but the hooks are not as installed: {found[j]}. Run `adt hooks status --checkout '/other/checkout folder'` and fix what its hook lines name; its registration line always reads the default store.")
        if i == 'owed' or j != 'clean':
            lines.append(_REPEAT)
        yield 'R25', 'answer', answer('partial', h, values, steps, check), lines, 2


def _removals():
    from adapters import hook_files
    from relay_engine import checkout_acts

    yield 'answer', hooks('removed'), {}, []
    yield 'answer', hooks('hooks_not_a_folder'), dict(path='/h'), ['The hooks were not removed: /h is a file, not a folder. Fix that path.']
    first, second = 'reference-transaction', 'pre-push'
    facts = {'stub': "The kit's hook {name} was not removed and still checks.",
             'absent': 'Your own hook, saved as {name}.adt-local, was not put back as {name}.',
             'conflict': "{name} holds a hook that is not the kit's and {name}.adt-local holds your saved one. Keep the one you want at {name} and delete the other."}
    operations = {'open': 'The hooks folder could not be opened',
                  'read': 'The kit could not read the state of the hook {name}',
                  'stat': 'The kit could not check for your saved hook {name}.adt-local',
                  'rename': 'The kit could not restore your saved hook {name}',
                  'unlink': "The kit could not delete the kit's hook {name}",
                  'fsync': 'The hooks folder could not be synced to disk',
                  'unknown': "The kit's hook removal failed: unknown on {name}"}
    conflict = ((first, 'conflict'),)
    forms = [('open', 'hooks', (), ()), ('read', first, (), ()), ('read', second, ((first, 'stub'),), ()),
             ('read', second, conflict, ()), ('fsync', 'hooks', (), ()),
             ('fsync', 'hooks', (), ((first, 'deleted'), (second, 'deleted'))),
             ('fsync', 'hooks', conflict, ()), ('conflict', first, conflict, ()), ('unknown', first, (), ())]
    for call in ('stat', 'rename', 'unlink'):
        for state in ('stub', 'absent') if call == 'rename' else ('stub',):
            forms.extend([(call, second, prefix + ((second, state),), ()) for prefix in ((), conflict)])
        forms.append((call, second, (), ()))
    for call, name, remaining, done in forms:
        synthetic = call == 'unknown' or (call in ('stat', 'rename', 'unlink') and not remaining)
        lines = [facts[state].format(name=hook) for hook, state in remaining]
        files = (first, first + '.adt-local') if call == 'conflict' else None
        if not files:
            lines.append(operations[call].format(name=name) + f' ({os.strerror(13)}).')
        error = hook_files.RemoveError(call, name, None if files else 13, files)
        mapping = checkout_acts._removal_hooks(hook_files.RemoveFailed(done, remaining, error))
        yield 'synthetic' if synthetic else 'answer', mapping, {}, lines


def _unregister_cases():
    yield from _shared_cases(False)
    for code, line in (
            ('checkout_busy', 'Another kit command is working on this checkout. Nothing changed. Wait until it has finished.'),
            ('checkout_lock_failed', 'The kit could not lock the checkout folder /work/web/.git (EIO: disk). Nothing changed. If it fails again, check the disk.'),
            ('checkout_folder_missing', 'The checkout folder /work/web/.git is not there. Nothing was unregistered, and no registration was changed. If this checkout is still registered and its folder was moved, put the folder back at that path. To remove a registration whose folder is gone, remove it from the checkout list on the operator page.'),
            ('checkout_folder_unreadable', "The checkout folder /work/web/.git could not be opened (EIO: disk). Nothing was unregistered, and no registration was changed. Fix the folder's permissions or the disk.")):
        yield _refusal('U10', code, _ERR, _ABC[:1], line, _RETRY)
    yield _refusal('U11', 'checkout_id_file_unreadable', _ERR, _ABC,
                   _ID.format(**_ERR) + "read (EIO: disk). Nothing changed. Fix the file's permissions or the disk.", _RETRY)
    yield _refusal('U12', 'runtime_not_ready', {}, _ABC, _RUNTIME + f'. Nothing changed. Run `{_ENGINE}`.', _RETRY)
    for d in _D:
        no_route = d == 'not_registered'
        code = 'not_registered' if no_route else 'unregistered'
        for e in ([None] if no_route else []) + list(_E):
            steps = _ABC + [('d', d)] + ([('e', e)] if e else [])
            progress = [_D[d]] + ([_E[e]] if e else [])
            yield _refusal('U13', 'checkout_id_file_unreadable', _ERR, steps, _DELETE.format(**_ERR), _USTOP, *progress, _LATE)
            for f, (source, result, values, facts) in itertools.product(_F, _removals()):
                if d == 'matched' and f == 'absent':
                    source = 'synthetic'
                g = result['result']
                full = steps + [('f', f), ('g', g)]
                if e != 'owed' and g == 'removed':
                    yield ('U15' if no_route else 'U14', source, answer('ok', code, values, full, result),
                           [_MISSING if no_route else "Unregistered this checkout. The kit's hooks are removed."], 0)
                else:
                    yield ('U16', source, answer('partial', code, values, full, result),
                           [*progress, _F[f], *facts, _LATE], 2)


class OutcomeTests(unittest.TestCase):
    def result(self, action, source, data, store=_STORE):
        self.assertNotEqual(os.getcwd(), _CHECKOUT)
        self.assertIn(source, ('command', 'answer', 'synthetic'))
        if source == 'synthetic':
            view = checkout_cli.answer_from_mapping(data)
            return checkout_cli._lines(view, act=action), checkout_cli._exit_for(view)
        options = dict(data) if source == 'command' else dict(act_answer=data)
        names = {'repository': options.pop('repository')} if 'repository' in options else {}
        options.setdefault('resolved', SimpleNamespace(kind='resolved', git_common_dir=COMMON, worktree_path=_CHECKOUT))
        run = Harness(**options)
        status = getattr(run, action)(checkout=_CHECKOUT, store_root=store, **names)
        if source == 'answer':
            self.assertEqual(len(run.confirm_calls), 1)
        return run.out, status

    def check_rows(self, action, rows):
        for index, (row, source, data, lines, code) in enumerate(rows):
            with self.subTest(row=row, source=source, index=index):
                self.assertEqual(self.result(action, source, data), (lines, code))

    def test_register_outcomes(self):
        self.check_rows('register', _register_cases())

    def test_unregister_outcomes(self):
        self.check_rows('unregister', _unregister_cases())

    def outputs(self, store=_STORE):
        for action, cases in [('register', _register_cases()), ('unregister', _unregister_cases())]:
            for row, source, data, expected, _ in cases:
                lines, _ = self.result(action, source, data, store)
                yield row, lines, expected

    def test_no_status_or_hooks_remove(self):
        for row, lines, _ in self.outputs():
            for line in lines:
                self.assertNotIn('adt checkout status', line, row)
                self.assertNotIn('adt hooks remove', line, row)

    def test_other_command_targets(self):
        from adapters import hooks_cli
        from relay_engine import adt_cli

        group = checkout_cli.checkout_group(None, None, confirm=None, out=None)
        parser = adt_cli._parser([group, hooks_cli.HOOKS_GROUP])
        for store in (None, _STORE):
            seen = set()
            for row, lines, expected in self.outputs(store):
                commands = re.findall(r'`adt ([^`]+)`', '\n'.join(lines))
                self.assertEqual(len(commands), '\n'.join(expected).count('`adt '), row)
                for text in commands:
                    args = parser.parse_args(shlex.split(text))
                    seen.add(args.command)
                    self.assertEqual(getattr(args, 'checkout', None), None if args.command == 'engine' else _CHECKOUT)
                    self.assertEqual(getattr(args, 'store_root', None), None if args.command == 'hooks' else store)
                    if args.command == 'hooks':
                        self.assertIn('its registration line always reads the default store.', '\n'.join(lines))
            self.assertEqual(seen, {'engine', 'checkout', 'hooks'})


class CommandOutcomeTests(act_tests.CheckoutActFixture):
    """Z2 command cases with scratch stores, real acts and stand-in adapter functions."""

    def setUp(self):
        super().setUp()
        self.common, self.top = self.clone('checkout folder')
        self.marker = Path(self.common) / 'adt-checkout-id'
        self.store = str(self.root.parent / 'store link')
        Path(self.store).symlink_to(self.root)
        self.assertNotEqual(os.getcwd(), self.top)
        self.targets = []
        self.replies = []

    def command(self, action, *, lost=False, bad_route=False, context=None, **adapters):
        run = Harness(resolved=SimpleNamespace(kind='resolved', git_common_dir=self.common, worktree_path=self.top),
                      route_answer={} if bad_route else route())
        ctx = context or self.ctx(act_tests.stand_in_hooks(**adapters))

        def confirm(client, purpose, args, *, act_line):
            self.assertEqual(purpose, 'checkout_' + action)
            self.assertEqual(args['worktree_path'], self.top)
            self.assertEqual(args['git_common_dir'], self.common)
            act = acts.register_act if action == 'register' else acts.unregister_act
            reply = act(act_tests.TERMINAL, args, ctx=ctx)
            self.replies.append(reply)
            if lost:
                raise operator_terminal.ActAnswerLost('lost')
            return acts.answer_mapping(reply)

        argv = ['checkout', action, '--checkout', self.top, '--store-root', self.store]
        if action == 'register':
            argv += ['--project', 'example', '--repository', 'repo-a']
        args = GroupTests.parse(*argv)
        kwargs = dict(resolve=run.resolve, connect=run.connect, confirm=confirm, out=run.out.append)
        if action == 'register':
            code = checkout_cli.run_register(args, decide_by_path=run.decide_by_path, **kwargs)
        else:
            code = checkout_cli.run_unregister(args, **kwargs)
        self.assertEqual(run.resolve_calls, [self.top])
        self.assertEqual(run.connect_calls, [self.store])
        self.targets.append((argv, run.resolve_calls, run.connect_calls))
        return run.out, code

    def test_hooks_unreadable_after_publication(self):
        for published in (False, True):
            with self.subTest(row='R16b', source='command', published=published):
                stub = Path(self.common) / 'hooks' / 'pre-push'

                def install(fd):
                    if published:
                        stub.write_text('stand-in')
                    return hook_files.HooksUnreadable('disk')

                self.assertEqual(self.command('register', install_hooks=install), ([_HOOK_FAILURE], 1))
                self.assertEqual(stub.exists(), published)

    def id_error(self):
        return dict(git_common_dir=self.common, error_name='EIO', error_message=os.strerror(errno.EIO))

    def test_id_step_failures(self):
        for stage in ('second read', 'sync'):
            with self.subTest(row='R17', source='command', stage=stage):
                failure = OSError(errno.EIO, 'disk')
                sync = os.fsync

                def fail_folder(fd):
                    if stat.S_ISDIR(os.fstat(fd).st_mode):
                        raise failure
                    return sync(fd)

                fault = (patch.object(checkout_lock, 'read_checkout_id', side_effect=[None, failure])
                         if stage == 'second read' else patch.object(checkout_lock, 'os', SimpleNamespace(**vars(os))))
                with fault as system:
                    if stage == 'sync':
                        system.fsync = fail_folder
                    result = self.command('register')
                self.assertEqual(self.marker.exists(), stage == 'sync')
                self.assertEqual(result, ([_WRITE_FAILED.format(**self.id_error()), _STOP, _INSTALL, _FIX], 1))

    def test_u13_without_step_e(self):
        """U13 command with an ID file left after a previous attempt."""
        self.marker.write_text('aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa\n')
        with patch.object(checkout_lock, 'os', SimpleNamespace(**vars(os))) as system:
            system.unlink = Mock(side_effect=OSError(errno.EIO, 'disk'))
            result = self.command('unregister')
        self.assertTrue(self.marker.exists())
        self.assertEqual(act_tests.step_list(self.replies[-1]), _ABC + [('d', 'not_registered')])
        self.assertEqual(result, ([_DELETE.format(**self.id_error()), _USTOP, _MISSING, _LATE], 1))

    def test_register_late_values_empty(self):
        for g, cause in itertools.product(_G, ('refused', 'rolled_back')):
            with self.subTest(row='R21', source='command', outcome=g, cause=cause):
                ctx = self.ctx(act_tests.stand_in_hooks(), catalogue_job=lambda fn: acts.JobResult(
                    cause, SimpleNamespace(reason='checkout_registered_elsewhere')))
                with patch.object(acts, '_ensure_repository', return_value=(g, 'repo-id', 1)), \
                        patch.object(acts, '_route_refusal_values', return_value=None) as details:
                    actual = self.command('register', context=ctx)
                self.assertEqual(details.called, cause == 'rolled_back')
                self.assertEqual(self.replies[-1].values, {})
                lines = _runtime_lines(_INSTALL, _WRITE, _G[g].replace('alpha', 'example').replace('web', 'repo-a'))
                lines[-1] = lines[-1].replace("'/other/store root'", shlex.quote(self.store))
                self.marker.unlink()
                self.assertEqual(actual, (lines, 1))

    def first_unregister(self, row):
        if row == 'U13':
            with patch.object(checkout_lock, 'os', SimpleNamespace(**vars(os))) as system:
                system.unlink = Mock(side_effect=OSError(errno.EIO, 'disk'))
                return self.command('unregister')
        if row == 'U16':
            return self.command('unregister', remove_hooks=lambda fd: act_tests.plain('hooks_not_a_folder', target=None))
        if row == 'U11':
            with patch.object(checkout_lock, 'read_checkout_id', side_effect=OSError(errno.EIO, 'disk')):
                return self.command('unregister')
        return self.command('unregister', bad_route=row == 'U4', lost=row == 'U6')

    def test_retry_reaches_same_targets(self):
        for row in ('U13', 'U16'):
            with self.subTest(row=row, source='command'):
                self.assertEqual(self.command('register')[1], 0)
                lines, code = self.first_unregister(row)
                self.assertEqual(code, 1 if row == 'U13' else 2)
                self.assertEqual(self.command('unregister'), ([_MISSING], 0))
                self.assertEqual(self.targets[-2], self.targets[-1])
                self.assertEqual(lines[-1], _LATE)

    def test_unregister_condition_race(self):
        self.admit_second()
        self.writer.open_project(act_tests.Q)
        for row in ('U4', 'U6', 'U11', 'U13', 'U16'):
            with self.subTest(row=row, source='command'):
                self.assertEqual(self.command('register')[1], 0)
                lines, code = self.first_unregister(row)
                self.assertEqual(code, 2 if row == 'U16' else 1)
                first = self.targets[-1]
                if row in ('U4', 'U11'):
                    self.assertEqual(self.command('unregister')[1], 0)
                self.replacement()
                self.assertEqual(self.command('unregister')[1], 0)
                self.assertEqual(self.targets[-1], first)
                self.assertIsNotNone(self.routes()[-1][7])
                self.assertTrue(lines[-1].endswith(_LATE if row in ('U13', 'U16') else _RETRY))

    def replacement(self):
        ctx = self.ctx(act_tests.stand_in_hooks())
        other = self.register(self.common, self.top, project='second', repository='repo-b', ctx=ctx)
        self.assertEqual(other.code, 'registered')
        self.assertIsNone(self.routes()[-1][7])

    def test_register_repeat_refuses_safely(self):
        """R8 command with a new registration between attempts."""
        self.admit_second()
        self.writer.open_project(act_tests.Q)
        first = self.command('register', lost=True)
        self.assertEqual(self.command('unregister')[1], 0)
        self.replacement()
        before = self.routes(), self.marker.read_bytes(), self.ledger_rows(act_tests.Q)
        self.assertEqual(self.command('register')[1], 1)
        self.assertEqual(self.replies[-1].code, 'checkout_registered_elsewhere')
        self.assertEqual(self.targets[-1], self.targets[0])
        self.assertEqual((self.routes(), self.marker.read_bytes(), self.ledger_rows(act_tests.Q)), before)
        self.assertEqual(first, (['lost', _LOST + _SAFE], 1))



# Complete terminal lines from S3, P3 and U2/U3, independent of the renderer.
_STATUS = (
{
 'no_connection': 'The kit could not connect to the engine for this store. Run `adt engine status`, '
                  'then run the same command again.',
 'not_a_checkout': '{path} is not a Git checkout with a working tree.',
 'registered': 'This checkout is registered with {project} as {repository}.',
 'open_on_inode': 'This folder has an open registration for {project} as {repository}, but its id file is '
                  'missing or names another registration. Run `adt checkout unregister` here, then '
                  'register it again.',
 'unregistered': 'This checkout is not registered.',
 '1': "The project's record could not be read, so the kit cannot say which registration it names at "
      '{worktree_path}.',
 '2': "The project's record has no entry at {worktree_path} yet.",
 '3': "The project's record shows this checkout's entry at {worktree_path} as ended. Unregister and "
      "register again here to record this clone's path.",
 '4': "The project's record shows an ended entry at {worktree_path}, last held by registration "
      "{checkout_id}. Unregister and register again here to record this clone's path.",
 '5': "The project's record shows an ended entry at {worktree_path}, last held by a registration this "
      "machine no longer knows, {checkout_id}. Unregister and register again here to record this clone's "
      'path.',
 '6': "The project's record names this checkout at {worktree_path}.",
 '7': "The project's record names another registered checkout, {checkout_id}, at {worktree_path}. "
      "Unregister and register again here to record this clone's path.",
 '8': "The project's record names registration {checkout_id} at {worktree_path}, which has ended here but "
      'is not yet ended in the record. The engine tries again each time {project} starts. Run `adt '
      'checkout status` again with the same options to see whether it is done.',
 '9': "The project's record names a registration this machine no longer knows, {checkout_id}, at "
      "{worktree_path}. Unregister and register again here to record this clone's path.",
 'end': "The engine has not yet confirmed that ended registration {checkout_id} is ended in {project}'s "
        'record. It tries again each time {project} starts; start it if it is stopped. Run `adt checkout '
        'status` again with the same options to see whether it is done.',
 'write': "The engine has not yet confirmed that registration {checkout_id} is recorded in {project}'s "
          'record. Start {project} if it is stopped, then run the same `adt checkout register` command you '
          'used for this checkout again; it tries the confirmation again. Run `adt checkout status` again '
          'with the same options to see whether it is done.',
 'follow': "The engine has not yet confirmed that registration {checkout_id} is recorded in {project}'s "
           'record. Follow the lines above first. Run `adt checkout status` again with the same options to '
           'see whether it is done.',
 'registered_unread': 'This checkout is registered with {project} with a repository whose name cannot be '
                      'read right now.',
 'registered_missing': "This checkout is registered with {project} with a repository the project's records "
                       'do not name.',
 'open_on_inode_unread': 'This folder has an open registration for {project} with a repository whose name '
                         'cannot be read right now, but its id file is missing or names another '
                         'registration. Run `adt checkout unregister` here, then register it again.',
 'open_on_inode_missing': 'This folder has an open registration for {project} with a repository the '
                          "project's records do not name, but its id file is missing or names another "
                          'registration. Run `adt checkout unregister` here, then register it again.',
 'git_no_answer': 'Git did not answer for {path}: {git_message}. Nothing changed; try again.'})
_A = '0193a6f2-7c41-7b0e-9d55-2f6e8c1a4b07'
_B = '0193a71e-4b90-7c2d-a6f1-58d3e2b9c046'
_OLD = '0193a5d0-11e2-7f3a-8c20-9b4e0d7f6a13'
_PATH = '/Users/sam/src/harbor-web'


def _listing(checkout_id, owed, project='harbor'):
    return dict(checkout_id=checkout_id, project=project, repository_id=_B, worktree_path=_PATH,
                open='false' if owed == 'end' else 'true', owed=owed)


def _status_answer(case, owed='none', **changes):
    holder = None
    if case > 2:
        own = case in (3, 6)
        holder = dict(checkout_id=_A if own else _B, this_route='true' if own else 'false',
                      ledger_ended='true' if case <= 5 else 'false',
                      holder_state={4: 'ended', 5: 'unknown', 8: 'ended', 9: 'unknown'}.get(case, 'open'))
    result = route(registered='true', open_on_inode='true', project='harbor', repository='harbor-web',
                   repository_id=_B, repository_state=None, routes=[_listing(_A, owed)],
                   path_holder_unread='true' if case == 1 else 'false', path_holder=holder,
                   pending='false' if owed == 'none' else 'true')
    return result | changes


def _status_lines(answer):
    h = Harness(route_answer=answer)
    args = GroupTests.parse('checkout', 'status', '--checkout', TOP, '--store-root', '/store')
    code = checkout_cli.run_status(args, resolve=h.resolve, connect=h.connect, out=h.out.append)
    if (code, h.resolve_calls, h.connect_calls, h.client.closed) != (0, [TOP], ['/store'], 1):
        raise AssertionError((code, h.out, h.resolve_calls, h.connect_calls, h.client.closed))
    return h.out


def _expected(key, checkout_id=_B, project='harbor', repository='harbor-web', path=_PATH):
    return _STATUS[str(key)].format(project=project, repository=repository,
                                    worktree_path=path, checkout_id=checkout_id)


class StatusFailureTests(unittest.TestCase):
    def test_status_no_connection(self):
        from relay_engine import lifecycle_paths, store_layout

        act_tests.ServiceIntakeTests.setUp(self)
        service = act_tests.ServiceIntakeTests.started(self, 'store space')
        import threading
        thread = threading.Thread(target=service.serve_forever)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(service.stop)
        root = str(self.base / 'store space')
        ready = api_client.read_ready_file(service.ready_path)
        calls = []
        call = api_client.ApiClient.call

        def observe(client, operation, args, **kwargs):
            calls.append(operation)
            return call(client, operation, args, **kwargs)

        def failed_discovery(path, *, keep_client):
            self.assertEqual(path, root)
            self.assertTrue(keep_client)
            # The live engine answers discovery, but the result arrives too late.
            api_client.ApiClient.open(ready).close()
            raise TimeoutError()

        with patch.object(store_layout, 'production_root', return_value=Path(root)), \
                patch.object(lifecycle_paths, '_read_live_locator', side_effect=failed_discovery), \
                patch.object(api_client.ApiClient, 'call', observe):
            for store, option in [(None, ''), (root, f" --store-root '{root}'")]:
                h = Harness()
                code = checkout_cli.run_status(SimpleNamespace(checkout=TOP, store_root=store),
                                               resolve=h.resolve, connect=checkout_cli._connect, out=h.out.append)
                self.assertEqual(calls, ['protocol.connect'])
                calls.clear()
                self.assertEqual((code, h.out), (1, [
                    f'The kit could not connect to the engine for this store. Run `adt engine status{option}`, '
                    'then run the same command again.']))

    def test_status_error_answer(self):
        for store, option in [(None, ''), ('/my store', " --store-root '/my store'")]:
            for code, kind in [('E_API_UNAVAILABLE', 'runtime_not_ready'), ('E_API_INTERNAL', 'handler_fault')]:
                error = api_client.ApiErrorValue(code, 'internal', {'kind': kind, 'extra': 'omit'}, 'omit')
                h = Harness(route_answer=error)
                result = checkout_cli.run_status(SimpleNamespace(checkout=TOP, store_root=store),
                                                 resolve=h.resolve, connect=h.connect, out=h.out.append)
                self.assertEqual((result, h.client.closed, h.out), (1, 1, [
                    f'The engine returned an error ({code} {kind}). Run `adt engine status{option}`, '
                    'then run the same command again.']))

    def test_status_unusable_answer(self):
        incomplete = route()
        del incomplete['routes']
        for failure in ('not_performed', 'timeout', 'lost', 'missing'):
            with self.subTest(failure=failure):
                h = Harness(route_answer=incomplete)
                peer = Mock()
                client = api_client.ApiClient(peer, None, '')
                if failure == 'not_performed':
                    client._lock = Mock()
                    client._lock.acquire.return_value = False
                elif failure == 'timeout':
                    peer.settimeout.side_effect = TimeoutError()
                elif failure == 'lost':
                    peer.recv.return_value = b''
                else:
                    client = h.client
                result = checkout_cli.run_status(SimpleNamespace(checkout=TOP, store_root=None),
                                                 resolve=h.resolve, connect=lambda root: client, out=h.out.append)
                self.assertEqual(peer.sendall.call_count, int(failure == 'lost'))
                self.assertEqual((result, h.out), (1, [
                    "The kit did not receive a usable answer, so it cannot read this checkout's registration. "
                    "Run the same command again."]))


class StatusTests(unittest.TestCase):
    def test_status_uses_resolver(self):
        args = SimpleNamespace(checkout='relative', store_root=None)
        path = os.path.abspath(args.checkout)
        for kind, line in [('resolved', _STATUS['unregistered']),
                           ('not_a_checkout', f'{path} is not a Git checkout with a working tree.'),
                           ('git_no_answer', f'Git did not answer for {path}: first\nsecond. Nothing changed; try again.')]:
            h = Harness(resolved=SimpleNamespace(kind=kind, git_message='first\nsecond', git_common_dir=COMMON))
            with self.subTest(kind=kind), patch.object(subprocess, 'Popen', side_effect=AssertionError('direct Git')):
                code = checkout_cli.run_status(args, resolve=h.resolve, connect=h.connect, out=h.out.append)
                self.assertEqual(code, 0 if kind == 'resolved' else 1)
                self.assertEqual(h.resolve_calls, [path])
                self.assertEqual(h.connect_calls, [None] if kind == 'resolved' else [])
                self.assertEqual(h.out, [line])

    def test_status_needs_no_password(self):
        parser = argparse.ArgumentParser()
        h = Harness()
        checkout_cli.checkout_group(h.resolve, h.decide_by_path, confirm=h.confirm,
                                    connect=h.connect, out=h.out.append).build(parser.add_subparsers())
        args = parser.parse_args(['checkout', 'status'])
        self.assertEqual(args.handler(args), 0)
        self.assertEqual((h.confirm_calls, h.decide_calls), ([], []))
        self.assertEqual(h.client.calls, [('checkout.route', {'git_common_dir': COMMON})])
        self.assertEqual(h.out, [_STATUS['unregistered']])

    def test_status_path_holder(self):
        for case in range(2, 10):
            with self.subTest(case=case):
                answer = _status_answer(case)
                self.assertEqual(checkout_cli.record_case(answer), case)
                self.assertEqual(_status_lines(answer), [_expected('registered'), _expected(case)])
        other = _status_answer(4)
        other['path_holder']['holder_state'] = 'open'
        self.assertEqual(_status_lines(other)[1], _expected(4))

    def test_status_case_8_words(self):
        self.assertEqual(_status_lines(_status_answer(8))[1], _expected(8))

    def test_status_unreadable_ledger(self):
        self.assertEqual(_status_lines(_status_answer(1)), [_expected('registered'), _expected(1)])

    def test_status_no_open_route(self):
        self.assertIsNone(checkout_cli.record_case(route()))
        self.assertEqual(_status_lines(route()), [_expected('unregistered')])
        self.assertEqual(_status_lines(route(routes=[_listing(_OLD, 'end')], pending='true')),
                         [_expected('unregistered'), _expected('end', _OLD)])

    def test_status_lists_owed_routes(self):
        answer = _status_answer(7, 'write')
        answer['routes'].insert(0, _listing(_OLD, 'end', 'other'))
        self.assertEqual(_status_lines(answer), [_expected('registered'), _expected(7),
                                                 _expected('end', _OLD, 'other'), _expected('follow', _A)])
        self.assertEqual(_status_lines(_status_answer(6)), [_expected('registered'), _expected(6)])

    def test_status_owed_end_words(self):
        for answer in (_status_answer(1), _status_answer(6, project='other'), route()):
            answer['routes'].insert(0, _listing(_OLD, 'end'))
            answer['pending'] = 'true'
            self.assertEqual(_status_lines(answer)[-1], _expected('end', _OLD))

    def test_status_owed_lines_hold_no_unsafe_command(self):
        for line in [_status_lines(_status_answer(i, 'write'))[-1] for i in range(1, 10)] + [
                _status_lines(_status_answer(8))[1],
                _status_lines(route(routes=[_listing(_OLD, 'end')]))[-1]]:
            self.assertNotIn('adt checkout unregister', line)
            self.assertIn('`adt checkout status`', line)
            for command in re.findall(r'`([^`]+)`', line):
                self.assertIn(command, ('adt checkout register', 'adt checkout status'))

    def test_status_words_whole(self):
        h = Harness(service=False)
        args = SimpleNamespace(checkout=TOP, store_root=None)
        self.assertEqual(checkout_cli.run_status(args, resolve=h.resolve, connect=h.connect, out=h.out.append), 1)
        self.assertEqual(h.out, [_expected('no_connection')])
        for case in range(1, 10):
            for matched in (True, False):
                for name, unread, suffix in [('harbor-web', 'false', ''), (None, 'true', '_unread'),
                                             (None, 'false', '_missing')]:
                    with self.subTest(case=case, matched=matched, suffix=suffix):
                        answer = _status_answer(case, 'write', registered='true' if matched else 'false',
                                                repository=name, repository_name_unread=unread)
                        key = 'registered' if matched else 'open_on_inode'
                        retry = matched and name and case in (1, 2, 6, 8)
                        self.assertEqual(_status_lines(answer), [
                            _expected(key + suffix), _expected(case), _expected('write' if retry else 'follow', _A)])


def _observe(writer, common):
    component = api_checkout.checkout_component()
    bound = component.port_factory(SimpleNamespace(port=writer))
    return component.handlers['checkout.route']({'git_common_dir': str(common)}, None, bound)


class StatusActTests(act_tests.CheckoutActFixture):
    def setUp(self):
        super().setUp()
        self.normal = self.ctx(act_tests.stand_in_hooks())
        self.common, self.top = self.clone()

    def interrupted(self, *, registering=True, ack=False):
        # Allow the repository creation and the route change. Refuse only the selected job.
        calls = itertools.count()

        def job(*args):
            if next(calls) == 0 and (ack or registering):
                return (self.normal.catalogue_job if ack else self.normal.ledger_job)(*args)
            return acts.JobResult('refused', reason='stopped')

        return replace(self.normal, catalogue_job=job) if ack else replace(self.normal, ledger_job=job)

    def status(self):
        return _observe(self.writer, self.common)

    def line(self, key, checkout_id=None):
        return _expected(key, checkout_id, 'example', 'repo-a', self.top)

    def test_status_owed_write_words(self):
        self.register(self.common, self.top, ctx=self.interrupted())
        a = self.routes()[0][0]
        answer = self.status()
        self.assertEqual(_status_lines(answer), [self.line('registered'), self.line(2), self.line('write', a)])
        for unread, suffix in [('false', 'missing'), ('true', 'unread')]:
            other = answer | dict(repository=None, repository_name_unread=unread)
            self.assertEqual(_status_lines(other), [
                self.line('registered_' + suffix), self.line(2), self.line('follow', a)])
            self.assertIsNotNone(checkout_cli._precheck(other, 'example', 'repo-a'))
        with checkout_lock.hold(self.common) as fd:
            checkout_lock.write_checkout_id(fd, _B)
        self.assertEqual(_status_lines(self.status()), [
            self.line('open_on_inode'), self.line(2), self.line('follow', a)])
        with checkout_lock.hold(self.common) as fd:
            checkout_lock.write_checkout_id(fd, a)
        self.assertEqual(self.register(self.common, self.top, ctx=self.normal).code, 'already_registered')
        self.assertIsNotNone(self.routes()[0][9])
        self.assertEqual(_status_lines(self.status()), [self.line('registered'), self.line(6)])

    def test_status_owed_write_then_replacement(self):
        self.register(self.common, self.top, ctx=self.interrupted())
        other, _ = self.clone('other')
        self.register(other, self.top, ctx=self.normal)
        a, holder = [row[0] for row in self.routes()]
        self.assertEqual(_status_lines(self.status()), [
            self.line('registered'), self.line(7, holder), self.line('follow', a)])
        with patch.object(acts.checkout_store, 'acknowledge_step',
                          wraps=acts.checkout_store.acknowledge_step) as acknowledge:
            self.unregister(self.common, self.top, ctx=self.interrupted(registering=False))
            self.register(self.common, self.top, ctx=self.interrupted())
            b = self.routes()[-1][0]
            self.assertEqual([(r['checkout_id'], r['owed']) for r in self.status()['routes']],
                             [(a, 'end'), (b, 'write')])
            self.register(self.common, self.top, ctx=self.normal)
            self.assertEqual([call.args[1:3] for call in acknowledge.call_args_list], [(a, 'end'), (b, 'write')])

    def test_status_owed_after_committed_update(self):
        self.register(self.common, self.top, ctx=self.interrupted(ack=True))
        a = self.routes()[0][0]
        self.assertEqual(_status_lines(self.status()), [
            self.line('registered'), self.line(6), self.line('write', a)])
        self.assertIsNone(self.routes()[0][9])
        self.assertEqual(self.ledger_rows()[0][2::2], (a, None))
        self.unregister(self.common, self.top, ctx=self.interrupted(registering=False, ack=True))
        self.assertEqual(_status_lines(self.status()), [self.line('unregistered'), self.line('end', a)])
        self.assertIsNone(self.routes()[0][9])
        self.assertEqual(self.ledger_rows()[0][2], a)
        self.assertIsNotNone(self.ledger_rows()[0][4])

    def test_status_then_new_registration(self):
        self.register(self.common, self.top, ctx=self.normal)
        self.unregister(self.common, self.top, ctx=self.interrupted(registering=False))
        a = self.routes()[0][0]
        self.assertEqual(_status_lines(self.status()), [self.line('unregistered'), self.line('end', a)])
        self.register(self.common, self.top, ctx=self.interrupted())

        def state():
            return self.routes()[-1], self.id_file(self.common), self.listing(Path(self.common) / 'hooks')

        before = state()
        self.assertIsNone(before[0][7])
        self.assertIn(before[0][0], before[1])
        self.stop()
        self.restart()
        api_checkout.settle_owed_ends(self.writer, act_tests.P, now_ms=self.clock,
                                      stopping=lambda: False, log=lambda *args: None)
        self.assertEqual(_status_lines(self.status())[0], self.line('registered'))
        self.assertEqual(state(), before)
        self.unregister(self.common, self.top, ctx=self.normal)
        self.assertIsNotNone(self.routes()[-1][7])


class StatusSettleTests(settle.SettleServiceFixture):
    def test_status_owed_end_refused_settle(self):
        path = self.seed_owed_end(settle.A, 'clone', end=False)
        writer = self.start(self.service())
        self.stop_project(writer)
        self.end_while_stopped(writer, settle.A)
        expected = [_expected('unregistered'), _expected('end', settle.A, 'settle')]
        self.assertEqual(_status_lines(_observe(writer, path)), expected)

        def refuse(real, job):
            raise api_writer.WriterUnavailable('busy')

        with patch.object(writer, 'submit', settle._LedgerJobs(writer, refuse)):
            self.start_project(writer)
            self.wait(lambda: self.settled_lines(settle.A), 'no settle result')
        self.assertIsNone(self.marker(settle.A))
        self.assertEqual(_status_lines(_observe(writer, path)), expected)
        self.stop_project(writer)
        self.start_project(writer)
        self.wait(lambda: self.marker(settle.A) is not None, 'end still owed')
        self.assertEqual(_status_lines(_observe(writer, path)), [_expected('unregistered')])


if __name__ == '__main__':
    unittest.main()
