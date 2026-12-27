"""Inspect checkout status or send a confirmed registration or unregistration act."""
import argparse
from collections.abc import Callable, Mapping
from dataclasses import dataclass
import json
import os
import re
import shlex
import time
from typing import Literal, TYPE_CHECKING

from relay_engine import addresses, api_client, operator_terminal
from relay_engine.adt_cli import CommandGroup
from relay_engine.checkout_route import bool_from_wire


if TYPE_CHECKING:
    from relay_engine.checkout_acts import AdapterResult


ROUTE_WAIT_S = 10.0

# Keyed by render key (plan r3 erratum 5 r3 P1): a public code, or the name plan r3 Task 5's table gives the row.
WORDS: Mapping[str, str] = {
    'list_truncated': (
        'Only the first {n} registered checkouts are shown; the rest are not listed here or by any command.'
        " Each command below uses this page's store. For a checkout that is not shown, run `adt checkout "
        'status --store-root {root_q}` in its folder. The next command ends whatever registration that '
        'folder has when it runs: make sure you want to end it, and if you are unsure, stop. In that '
        'folder, run `adt checkout unregister --store-root {root_q}`.'
    ),
    'already_registered':
        "This checkout is already registered with {project} as {repository}. The kit's hooks are installed and "
        'checked.',
    'registered': "Registered this checkout with {project} as {repository}. "
                  "The kit's hooks are installed and checked.",
    'checkout_registered_elsewhere': 'This checkout is registered with {other_project} as {other_repository}. '
                                     'Nothing changed. Run `adt checkout unregister --checkout {checkout_q}{store_opt}` first, '
                                     'then register it again.',
    'checkout_route_unmatched': 'This checkout has an open registration for {project} as {repository}, but its '
                                'id file is missing or names another registration. Nothing changed. '
                                'Run `adt checkout unregister --checkout {checkout_q}{store_opt}` first, then register it again.',
    'project_not_found': 'There is no project named {project}. Nothing changed. Check the name, then run this again.',
    'project_not_active': 'The project {project} is not active. Nothing changed.',
    'stopped, new repository': 'The project {project} is stopped, and {repository} is a new repository name for '
                               'it. Nothing changed. Start the project, then run this again.',
    'no service': 'The engine is not running. Nothing changed. Start it, then run this again.',
    'not_a_checkout': '{path} is not a Git checkout with a working tree. Nothing changed.',
    'hooks_dir_elsewhere, global or system scope':
        "This checkout's Git runs hooks from {value}, set in your {scope} Git settings. The kit only installs "
        "its hooks into the checkout's own hooks folder. Nothing changed. Set `core.hooksPath` in this checkout "
        "to {own_hooks}; your other repositories keep theirs. Then run this again.",
    'hooks_dir_elsewhere, local, worktree or included':
        "This checkout's Git runs hooks from {value}, set in {scope}. The kit only installs its hooks into the "
        "checkout's own hooks folder. Nothing changed. Move these hooks into {own_hooks} and remove the "
        "setting, then run this again.",
    'hooks_dir_elsewhere, relative in the tracked tree':
        "This checkout's Git runs hooks from {value}, a folder of the project's own tracked files. The kit only "
        "installs its hooks into the checkout's own hooks folder and does not write into the project's files. "
        "Nothing changed. Move these hooks into {own_hooks} and remove the setting, then run this again.",
    'hooks_not_a_folder': "The checkout's hooks folder {path} is {link_or_file}, not a folder. Nothing changed. "
                          'Replace it with a folder, then run this again.',
    'local_hook_conflict': '{name} and {name}.adt-local both hold hooks of this project. Nothing changed. '
                           'Keep the one you want at {name} and delete the other, then run this again.',
    'hooks_unreadable':
        "The kit could not finish installing this checkout's hooks ({git_message}), so this registration "
        'attempt did not finish. The hooks may have changed. Fix what the message names, then run the same '
        'command again; it is safe and never ends a registration.',
    'git_too_old': 'This needs Git 2.47 or later; found {found_version}. Nothing changed.',
    'checkout_busy': 'Another kit command is working on this checkout. Nothing changed. '
                     'Run this again when it has finished.',
    # An older route on the same keys can owe work in another project.
    'ledger owed':
        "A project's record of this checkout may not be updated yet. Make sure each project this checkout has "
        'been registered to is running.',
    'after-check not clean':
        'Registered, but the hooks are not as installed: {found}. Run `adt hooks status --checkout '
        '{checkout_q}` and fix what its hook lines name; its registration line always reads the default store.',
    'not_registered': 'This checkout had no open registration.',
    'unregistered': "Unregistered this checkout. The kit's hooks are removed.",
    'removal stub': "The kit's hook {name} was not removed and still checks.",
    'removal absent': 'Your own hook, saved as {name}.adt-local, was not put back as {name}.',
    'removal conflict': "{name} holds a hook that is not the kit's and {name}.adt-local holds your saved one. "
                        'Keep the one you want at {name} and delete the other.',
    'removal hooks_not_a_folder': 'The hooks were not removed: {path} is {link_or_file}, not a folder. Fix that path.',
    # Design erratum 2 r3 K5 and erratum 3 r2 M4.
    'path_not_absolute': "Give the checkout's full path, starting with /. Nothing changed.",
    'git_no_answer': 'Git did not answer for {path}: {git_message}. Nothing changed; try again.',
    'checkout_folder_missing': 'The checkout folder {git_common_dir} is not there. Nothing was unregistered, and '
                               'no registration was changed. If this checkout is still registered and its '
                               'folder was moved, put the folder back at that path. '
                               'To remove a registration whose folder is gone, remove it from the checkout list on the operator page.',
    'checkout_folder_unreadable': 'The checkout folder {git_common_dir} could not be opened ({error_name}: '
                                  '{error_message}). Nothing was unregistered, and no registration was changed. '
                                  "Fix the folder's permissions or the disk.",
    # Design erratum 8 U1: the register forms' words for an unreadable folder at act step b.
    'checkout_folder_unreadable.register': 'The checkout folder {git_common_dir} could not be opened '
                                           '({error_name}: {error_message}). Nothing changed. Fix the folder\'s '
                                           'permissions or the disk, then run this again.',
    # Design erratum 9 X2 and X3. Erratum 11 separates the late ID failures from the read failure.
    'checkout_id_file_unreadable': "This checkout's id file in {git_common_dir} could not be read ({error_name}: "
                                   "{error_message}). Nothing changed. Fix the file's permissions or the disk, "
                                   'then run this again.',
    'checkout_id_file_unreadable.write':
        "This checkout's id file in {git_common_dir} could not be read or written ({error_name}: "
        '{error_message}). It may have changed.',
    'checkout_id_file_unreadable.delete':
        "This checkout's id file in {git_common_dir} could not be deleted ({error_name}: {error_message}). Fix "
        "the folder's permissions or the disk.",
    'checkout_lock_failed': 'The kit could not lock the checkout folder {git_common_dir} ({error_name}: '
                            '{error_message}). Nothing changed. Run this again; if it fails again, check the disk.',
    'checkout_selection_stale': 'This checkout changed after the list was shown, so nothing was unregistered. '
                                'Nothing changed. Refresh the list and try again.',
    'repository_name_invalid': '{name} is not a repository name the kit accepts. Use 1 to 32 characters of '
                               'lowercase letters, digits and hyphens, starting with a letter or digit. '
                               'Nothing changed.',
    # Plan r3 erratum 5 r3 P1 and P2.
    'runtime_not_ready':
        "The engine cannot read this project's records right now. Nothing changed. Run `adt engine "
        'status{store_opt}`, then run the same command again.',
    'runtime_not_ready.late':
        "The engine cannot read this project's records right now, so this registration attempt did not finish.\n"
        '{effects}\nRun `adt engine status{store_opt}`, then run the same command again; it is safe and never '
        'ends a registration.',
    'runtime_not_ready.incomplete':
        "The engine cannot read this project's records right now, so this registration attempt did not finish.\n"
        'What the command did to this checkout before stopping could not be read.\nRun `adt engine '
        'status{store_opt}`, then run the same command again; it is safe and never ends a registration.',
    'checkout_registered_elsewhere.name_unread':
        "This checkout is registered with {other_project}; its repository's name cannot be read right now. "
        'Nothing changed. Run `adt checkout unregister --checkout {checkout_q}{store_opt}` first, then register it again.',
    'checkout_registered_elsewhere.record_missing':
        "This checkout is registered with {project}, but that project's records do not name its repository. "
        'Nothing changed. Run `adt checkout unregister --checkout {checkout_q}{store_opt}` first, then register it again.',
    'project_unknown': 'There is no project named {project}. Nothing changed. Check the name, then run this again.',
    # Design erratum 7 V1: a stopped project with a new repository name, met at act step g.
    'new_unservable.late':
        'The project {project} is stopped, and {repository} is a new repository name for it, so this '
        'registration attempt did not finish.\n{effects}\nStart the project, then run the same command again; it '
        'is safe and never ends a registration.',
    'new_unservable.incomplete':
        'The project {project} is stopped, and {repository} is a new repository name for it, so this '
        'registration attempt did not finish.\nWhat the command did to this checkout before stopping could not '
        'be read.\nStart the project, then run the same command again; it is safe and never ends a '
        'registration.',
}

PAGE_WORDS: Mapping[tuple[str, str], str] = {
    ('unregister', 'checkout_folder_missing'):
        'The checkout folder {git_common_dir} is not there. Nothing was unregistered, and no registration was '
        'changed. If this checkout is still registered and its folder was moved, put the folder back at that '
        'path and unregister again. To remove a registration whose folder is gone, remove it from the checkout list on the operator page.',
    ('unregister', 'checkout_folder_unreadable'):
        'The checkout folder {git_common_dir} could not be opened ({error_name}: {error_message}). Nothing was '
        "unregistered, and no registration was changed. Fix the folder's permissions or the disk, then unregister again.",
    ('unregister', 'checkout_busy'):
        'Another kit command is working on this checkout. Nothing changed. Wait until it has finished.',
    ('unregister', 'checkout_lock_failed'):
        'The kit could not lock the checkout folder {git_common_dir} ({error_name}: {error_message}). '
        'Nothing changed. If it fails again, check the disk.',
    ('unregister', 'checkout_id_file_unreadable'):
        "This checkout's id file in {git_common_dir} could not be read ({error_name}: {error_message}). "
        "Nothing changed. Fix the file's permissions or the disk.",
    ('unregister', 'runtime_not_ready'):
        "The engine cannot read this project's records right now. Nothing changed.",
    ('register', 'not_a_checkout'):
        '{path} is not inside a Git working copy. Nothing changed. Give the path of a folder in a '
        'Git checkout that has its files checked out.',
    ('register', 'project_not_found'):
        'There is no project named {project}. Nothing changed. Check the name, then try again on this'
        ' page.',
    ('register', 'stopped, new repository'):
        'The project {project} is stopped, and {repository} is a new repository name for it. Nothing '
        'changed. Start the project, then try again on this page.',
    ('register', 'hooks_dir_elsewhere, global or system scope'):
        "This checkout's Git runs hooks from {value}, set in your {scope} Git settings. The kit only "
        "installs its hooks into the checkout's own hooks folder. Nothing changed. Set "
        '`core.hooksPath` in this checkout to {own_hooks}; your other repositories keep theirs. Then '
        'try again on this page.',
    ('register', 'hooks_dir_elsewhere, local, worktree or included'):
        "This checkout's Git runs hooks from {value}, set in {scope}. The kit only installs its hooks"
        " into the checkout's own hooks folder. Nothing changed. Move these hooks into {own_hooks} "
        'and remove the setting, then try again on this page.',
    ('register', 'hooks_dir_elsewhere, relative in the tracked tree'):
        "This checkout's Git runs hooks from {value}, a folder of the project's own tracked files. "
        "The kit only installs its hooks into the checkout's own hooks folder and does not write into"
        " the project's files. Nothing changed. Move these hooks into {own_hooks} and remove the "
        'setting, then try again on this page.',
    ('register', 'hooks_not_a_folder'):
        "The checkout's hooks folder {path} is {link_or_file}, not a folder. Nothing changed. Replace"
        ' it with a folder, then try again on this page.',
    ('register', 'local_hook_conflict'):
        '{name} and {name}.adt-local both hold hooks of this project. Nothing changed. Keep the one '
        'you want at {name} and delete the other, then try again on this page.',
    ('register', 'hooks_unreadable'):
        "The kit could not finish installing this checkout's hooks ({git_message}), so this "
        'registration attempt did not finish. The hooks may have changed. Fix what the message names,'
        ' then try again on this page; it is safe and never ends a registration.',
    ('register', 'checkout_busy'):
        'Another kit command is working on this checkout. Nothing changed. Try again on this page '
        'when it has finished.',
    ('register', 'checkout_folder_unreadable.register'):
        'The checkout folder {git_common_dir} could not be opened ({error_name}: {error_message}). '
        "Nothing changed. Fix the folder's permissions or the disk, then try again on this page.",
    ('register', 'checkout_id_file_unreadable'):
        "This checkout's id file in {git_common_dir} could not be read ({error_name}: "
        "{error_message}). Nothing changed. Fix the file's permissions or the disk, then try again on"
        ' this page.',
    ('register', 'checkout_lock_failed'):
        'The kit could not lock the checkout folder {git_common_dir} ({error_name}: {error_message}).'
        ' Nothing changed. Try again on this page; if it fails again, check the disk.',
    ('register', 'runtime_not_ready'):
        "The engine cannot read this project's records right now. Nothing changed. Try again on this "
        'page later.',
    ('register', 'runtime_not_ready.late'):
        "The engine cannot read this project's records right now, so this registration attempt did "
        'not finish.\n{effects}\nTry again on this page later; it is safe and never ends a '
        'registration.',
    ('register', 'runtime_not_ready.incomplete'):
        "The engine cannot read this project's records right now, so this registration attempt did "
        'not finish.\nWhat this attempt did to this checkout before stopping could not be read.\nTry '
        'again on this page later; it is safe and never ends a registration.',
    ('register', 'new_unservable.late'):
        'The project {project} is stopped, and {repository} is a new repository name for it, so this '
        'registration attempt did not finish.\n{effects}\nStart the project, then try again on this '
        'page; it is safe and never ends a registration.',
    ('register', 'new_unservable.incomplete'):
        'The project {project} is stopped, and {repository} is a new repository name for it, so this '
        'registration attempt did not finish.\nWhat this attempt did to this checkout before stopping '
        'could not be read.\nStart the project, then try again on this page; it is safe and never ends'
        ' a registration.',
}

# Design erratum 6 r2 W2, keyed by (command code family, step, outcome); plan r4 erratum 3 S3.
STEP_WORDS: Mapping[str, str] = {
    'register.e.installed': "The kit's hooks are installed.",
    'register.f.kept': "This checkout's id file was kept.",
    'register.f.new': "This checkout's id file was written.",
    'register.g.found': "The project's records already name {repository}.",
    'register.g.inserted': "The project's records now name {repository}.",
    'register.g.read_readonly': 'The project {project} is stopped, and its records already name {repository}.',
    'register.h.registered': 'This checkout is now registered with {project} as {repository}.',
    'register.h.already_registered': 'This checkout was already registered with {project} as {repository}.',
    'register.i.written': "The project's records of this checkout are updated.",
    'register.i.superseded':
        "The project's records were not updated for {worktree_path}: they hold a newer entry there, or this "
        "registration's entry there is already ended.",
    'register.i.owed': WORDS['ledger owed'],
    'unregister.d.matched': 'The registration is ended.',
    'unregister.d.unmatched': 'The registration is ended. Its id file was missing or named another registration.',
    'unregister.d.not_registered': WORDS['not_registered'],
    'unregister.e.ended': "The project's records of this checkout are ended.",
    'unregister.e.unchanged': "The project's records had no open entry for this registration at this path, "
                              'so they were left as they are.',
    'unregister.e.owed': WORDS['ledger owed'],
    'unregister.f.deleted': "This checkout's id file was deleted.",
    'unregister.f.absent': 'This checkout had no id file.',
}

# The route read precedes the act. A lost act reply can follow a committed change.
_PRE = "The kit could not read this checkout's registration from the engine, so it did not send the act and nothing changed. "
_LOST = "The engine's answer was lost or could not be read, so what it did is not known. "
_HANDLER_FAULT = 'The engine reported a fault while it ran the act, so whether every step finished is not known. '
NOT_SENT_LINE = 'The act was not sent to the engine, so nothing changed.'
_REGISTER_SAFE = ('Running the same command again is safe: it registers this checkout, says it is already '
                  'registered, or refuses; it never ends a registration.')
_PAGE_WARNING = ('This command ends whatever registration this folder has when it runs. '
                 'Use it only if this folder has not been registered again since this answer. '
                 'If you are unsure, stop.')
_PAGE_REGISTER_REPEAT = 'Then try again on this page; it is safe and never ends a registration.'
_REGISTER_REPEAT = 'Then run the same command again; it is safe and never ends a registration.'
_PAGE_UNREGISTER_REPEAT = 'To try again, unregister this checkout again from this answer.'
_PAGE_UNREGISTER_LATE = ('To finish, unregister this checkout again from this answer; '
                         'the kit then tries again to remove its hooks.')
_UNREGISTER_REPEAT = ('Run the same command again only if this folder has not been registered again since: '
                      'it ends whatever registration this folder has when it runs.')
_UNREGISTER_LATE = ('Then run the same command again, but only if this folder has not been registered again since: '
                    "it ends whatever registration this folder has when it runs, and tries to remove the kit's hooks.")
_UNREGISTER_REFUSALS = {
    'git_no_answer': 'Git did not answer for {path}: {git_message}. Nothing changed.',
    'no service': 'The engine is not running. Nothing changed. Start it.',
    'checkout_busy': 'Another kit command is working on this checkout. Nothing changed. Wait until it has finished.',
    'checkout_lock_failed': 'The kit could not lock the checkout folder {git_common_dir} ({error_name}: '
                            '{error_message}). Nothing changed. If it fails again, check the disk.',
    'checkout_folder_missing': WORDS['checkout_folder_missing'],
    'checkout_folder_unreadable': WORDS['checkout_folder_unreadable'],
    'checkout_id_file_unreadable': "This checkout's id file in {git_common_dir} could not be read ({error_name}: "
                                   "{error_message}). Nothing changed. Fix the file's permissions or the disk.",
    'runtime_not_ready': "The engine cannot read this project's records right now. Nothing changed. "
                         'Run `adt engine status{store_opt}`.',
}
_REMOVAL_ERRORS = {
    'open': 'The hooks folder could not be opened ({error}).',
    'read': 'The kit could not read the state of the hook {name} ({error}).',
    'stat': 'The kit could not check for your saved hook {name}.adt-local ({error}).',
    'rename': 'The kit could not restore your saved hook {name} ({error}).',
    'unlink': "The kit could not delete the kit's hook {name} ({error}).",
    'fsync': 'The hooks folder could not be synced to disk ({error}).',
}

# Design erratum 9 X1.
_NOT_FINISHED = {'register': 'So this registration attempt did not finish.',
                 'unregister': "So this checkout's unregistration did not finish."}
_CHANGING_STEPS = {'register': ('e', 'f', 'g'), 'unregister': ('d',)}
_UNREADABLE_PROGRESS = 'What the command did to this checkout before stopping could not be read.'
_NOTHING_CHANGED = ' Nothing changed.'
_ACT_REFUSED = 'The engine refused the act: {code} {kind}. Nothing changed.'
_GIT_NO_ANSWER_PHRASE = 'no answer within 10 seconds'

_REGISTER_CODES = frozenset({'registered', 'already_registered'})
_UNREGISTER_CODES = frozenset({'unregistered', 'not_registered'})
_STEP_DECISION_REFUSES = frozenset({'hooks_dir_elsewhere', 'hooks_not_a_folder'})
_GLOBAL_SCOPES = frozenset({'global', 'system'})
_ANSWER_KEYS = frozenset({'status', 'code', 'values', 'steps', 'hooks', 'remedy'})
_HOOKS_KEYS = frozenset({'result', 'done', 'remaining', 'error', 'missing', 'not_current'})
_ROUTE_KEYS = frozenset({'registered', 'open_on_inode', 'project', 'repository', 'repository_id', 'pending',
                         'repository_name_unread', 'repository_state', 'routes', 'path_holder_unread', 'path_holder'})
_ROUTE_FLAGS = ('registered', 'open_on_inode', 'pending', 'repository_name_unread')
_REPOSITORY_STATES = frozenset({'known', 'new', 'new_unservable'})
_UINT64_TEXT = re.compile(r'(?:0|[1-9][0-9]{0,19})')


class AnswerFault(ValueError):
    """An answer whose shape is not the wire's, or whose words cannot be filled."""


@dataclass(frozen=True)
class RemoveErrorView:
    call: str | None
    name: str | None
    errno: str | None
    message: str | None
    conflict: tuple[str, str] | None


@dataclass(frozen=True)
class HooksView:
    result: str
    done: tuple[tuple[str, str], ...]
    remaining: tuple[tuple[str, str], ...]
    error: RemoveErrorView | None
    missing: tuple[str, ...]
    not_current: tuple[str, ...]


@dataclass(frozen=True)
class AnswerView:
    status: Literal['ok', 'refused', 'partial']
    code: str
    values: Mapping[str, str | None]
    steps: tuple[tuple[str, str], ...]
    hooks: HooksView | None
    remedy: str | None


def _text(value, *, nullable=False):
    if type(value) is str or (nullable and value is None):
        return value
    raise AnswerFault('a leaf is not text')


def _record(value, keys):
    if type(value) is not dict or set(value) != keys:
        raise AnswerFault('an object does not have the wire keys')
    return value


def _array(value):
    if type(value) is not list:
        raise AnswerFault('an array is not a list')
    return value


def _hooks_from(value) -> HooksView | None:
    if value is None:
        return None
    value = _record(value, _HOOKS_KEYS)
    done = tuple((_text(item['name']), _text(item['action']))
                 for item in (_record(entry, {'name', 'action'}) for entry in _array(value['done'])))
    remaining = tuple((_text(item['name']), _text(item['state']))
                      for item in (_record(entry, {'name', 'state'}) for entry in _array(value['remaining'])))
    error = value['error']
    if error is not None:
        if type(error) is dict and set(error) == {'conflict'}:
            files = _array(error['conflict'])
            if len(files) != 2:
                raise AnswerFault('a conflict names two files')
            error = RemoveErrorView(None, None, None, None, (_text(files[0]), _text(files[1])))
        else:
            error = _record(error, {'call', 'name', 'errno', 'message'})
            number = _text(error['errno'], nullable=True)
            if number is not None and not _UINT64_TEXT.fullmatch(number):
                raise AnswerFault('errno is not decimal text')
            error = RemoveErrorView(_text(error['call']), _text(error['name']), number,
                                    _text(error['message'], nullable=True), None)
    return HooksView(_text(value['result']), done, remaining, error,
                     tuple(_text(name) for name in _array(value['missing'])),
                     tuple(_text(name) for name in _array(value['not_current'])))


def answer_from_mapping(m: Mapping) -> AnswerView:
    """Decode the act's answer strictly: exact keys, text or null leaves, nothing guessed."""
    m = _record(m, _ANSWER_KEYS)
    status = _text(m['status'])
    if status not in ('ok', 'refused', 'partial'):
        raise AnswerFault('status is not ok, refused or partial')
    values = m['values']
    if type(values) is not dict:
        raise AnswerFault('values is not an object')
    values = {_text(key): _text(value, nullable=True) for key, value in values.items()}
    steps = tuple((_text(item['step']), _text(item['outcome']))
                  for item in (_record(entry, {'step', 'outcome'}) for entry in _array(m['steps'])))
    return AnswerView(status, _text(m['code']), values, steps, _hooks_from(m['hooks']),
                      _text(m['remedy'], nullable=True))


def _fill(words: str, values: Mapping) -> str:
    try:
        return words.format_map({key: value for key, value in values.items() if value is not None})
    except (KeyError, IndexError, ValueError) as error:
        raise AnswerFault('the words need a value the answer does not carry') from error


def _step(view: AnswerView, letter: str) -> str | None:
    return next((outcome for step, outcome in view.steps if step == letter), None)


def render_key(view: AnswerView, *, act: Literal['register', 'unregister'] | None = None) -> str:
    """Choose the `WORDS` key for a refusal or a success; a partial answer is composed of lines.

    `act` names the act that answered, where a code's words differ by act (design erratum 8 U1).
    """
    code = view.code
    if code == 'checkout_folder_unreadable' and act == 'register':
        return code + '.register'
    if code == 'checkout_id_file_unreadable':
        if _act_of(view, act) == 'unregister':
            return code + '.delete' if _step(view, 'd') is not None else code
        if _step(view, 'e') is not None:
            return code + '.write'
        return code
    if view.status == 'partial':
        return 'partial'
    if code == 'checkout_registered_elsewhere':
        keys = set(view.values)
        if keys == {'other_project', 'other_repository'}:
            return code
        if keys == {'other_project'}:
            return code + '.name_unread'
        if keys == {'project'}:
            return code + '.record_missing'
        raise AnswerFault('checkout_registered_elsewhere carries another key set')
    if code in ('runtime_not_ready', 'new_unservable'):
        whole = _changes_read_whole(view, 'register')
        if whole is None:
            return 'stopped, new repository' if code == 'new_unservable' else code
        if code == 'new_unservable' and _step(view, 'f') is None:
            return code + '.incomplete'
        return code + ('.late' if whole else '.incomplete')
    if code == 'hooks_dir_elsewhere':
        if view.values.get('scope') in _GLOBAL_SCOPES:
            return 'hooks_dir_elsewhere, global or system scope'
        if not os.path.isabs(view.values.get('value') or ''):
            return 'hooks_dir_elsewhere, relative in the tracked tree'
        return 'hooks_dir_elsewhere, local, worktree or included'
    if code not in WORDS:
        raise AnswerFault('no words for this code')
    return code


def _derived(view: AnswerView) -> dict:
    values = dict(view.values)
    if 'path' in values or 'target' in values:
        target = values.get('target')
        values['link_or_file'] = f'a link to {target}' if target is not None else 'a file'
    if view.code == 'repository_name_invalid' and values.get('name') is not None:
        values['name'] = json.dumps(values['name'], ensure_ascii=False)
    if view.code == 'git_no_answer' and values.get('git_message') is None:
        values['git_message'] = _GIT_NO_ANSWER_PHRASE
    return values


def _step_lines(view: AnswerView, family: str, values: Mapping) -> list[str]:
    lines = []
    for step, outcome in view.steps:
        words = STEP_WORDS.get(f'{family}.{step}.{outcome}')
        if words is not None:
            lines.append(_fill(words, values))
    return lines


def _after_check_found(hooks: HooksView | None) -> str:
    if hooks is None:
        raise AnswerFault('an after-check that is not clean carries its hooks')
    if hooks.result == 'hooks_state':
        found = [f'{name} is missing' for name in hooks.missing]
        found += [f'{name} is not current' for name in hooks.not_current]
        if not found:
            raise AnswerFault('an after-check that is not clean names what it found')
        return '; '.join(found)
    return {
        'hooks_dir_elsewhere': "this checkout's Git now runs hooks from another folder",
        'hooks_not_a_folder': "the checkout's hooks folder is no longer a folder",
        'hooks_unreadable': "Git could not read this checkout's hook settings",
        'git_too_old': 'this Git is older than 2.47',
    }.get(hooks.result) or _raise(AnswerFault('an after-check result with no words'))


def _raise(error):
    raise error


def _removal_lines(view: AnswerView, values: Mapping) -> list[str]:
    hooks = view.hooks
    if hooks is None or hooks.result == 'removed':
        return []
    if hooks.result == 'hooks_not_a_folder':
        return [_fill(WORDS['removal hooks_not_a_folder'], values)]
    if hooks.result != 'remove_failed' or hooks.error is None:
        raise AnswerFault('a removal result with no words')
    lines = []
    for name, state in hooks.remaining:
        if state not in ('stub', 'absent', 'conflict'):
            raise AnswerFault('a remaining hook in a state with no words')
        lines.append(_fill(WORDS['removal ' + state], {'name': name}))
    error = hooks.error
    if error.conflict is None:
        cause = error.message
        if not cause and error.errno not in (None, '0'):
            try:
                cause = os.strerror(int(error.errno))
            except (OverflowError, ValueError) as exc:
                raise AnswerFault('invalid removal error number') from exc
        words = _REMOVAL_ERRORS.get(error.call, "The kit's hook removal failed: {call} on {name} ({error}).")
        lines.append(_fill(words, {'call': error.call, 'name': error.name,
                                   'error': cause or 'no error number available'}))
    return lines


def _act_of(view: AnswerView, act: str | None) -> str:
    if act is not None:
        return act
    return 'unregister' if _step(view, 'd') in ('matched', 'unmatched', 'not_registered') else 'register'


def _changes_read_whole(view: AnswerView, act: str) -> bool | None:
    """None: no changing step ran. True: the changing steps ran in order with known outcomes. False: not."""
    changing = _CHANGING_STEPS[act]
    ran = [(step, outcome) for step, outcome in view.steps if step in changing]
    if not ran:
        return None
    letters = tuple(step for step, _ in ran)
    known = all(f'{act}.{step}.{outcome}' in STEP_WORDS for step, outcome in ran)
    return known and letters == changing[:len(letters)]


def _late_refusal(words: str, view: AnswerView, act: str, values: Mapping, whole: bool,
                  step_names: Mapping, *, page: bool) -> list[str]:
    """X1: drop "Nothing changed.", say the act did not finish, and name each changing step that ran.

    The step lines name the requested project and repository, which the command passes as `step_names`:
    a refusal's own values name the other registration, never the one this command asked for.
    """
    head, marker, tail = words.partition(_NOTHING_CHANGED)
    if not marker:
        raise AnswerFault('a late refusal row with no sentence to replace')
    first, _, rest = head.partition('. ')
    first = first if not rest else first + '.'
    remedy = ' '.join(part for part in (rest, tail.strip()) if part)
    lines = [_fill(first, values)]
    if whole:
        lines.append(_NOT_FINISHED[act])
        changing = _CHANGING_STEPS[act]
        lines += _step_lines(AnswerView(view.status, view.code, view.values,
                                        tuple(entry for entry in view.steps if entry[0] in changing),
                                        None, None), act, {**values, **step_names})
    else:
        lines.append('What this attempt did to this checkout before stopping could not be read.'
                     if page else _UNREADABLE_PROGRESS)
    if remedy:
        lines.append(_fill(remedy, values))
    return lines


def _targets(checkout: str, store_root: str | None) -> dict[str, str]:
    return {'checkout_q': shlex.quote(checkout),
            'store_opt': ' --store-root ' + shlex.quote(store_root) if store_root is not None else ''}


def _lines(view: AnswerView, surface: str = 'terminal', act: str | None = None,
           step_names: Mapping | None = None, *, checkout: str | None = '.', store_root: str | None = None) -> list[str]:
    values = _derived(view)
    if checkout is not None:
        values.update(_targets(checkout, store_root))
    page = surface == 'page'
    unregister_late = _PAGE_UNREGISTER_LATE if page else _UNREGISTER_LATE
    family = _act_of(view, act)
    if view.status == 'partial':
        if view.code in _REGISTER_CODES:
            lines = _step_lines(view, 'register', values)
            dirty = _step(view, 'j') not in (None, 'clean')
            if dirty:
                values['found'] = _after_check_found(view.hooks)
                lines.append(_fill(WORDS['after-check not clean'], values))
            if dirty or _step(view, 'i') == 'owed':
                lines.append(_PAGE_REGISTER_REPEAT if page else _REGISTER_REPEAT)
            return lines
        if view.code in _UNREGISTER_CODES:
            return _step_lines(view, 'unregister', values) + _removal_lines(view, values) + [unregister_late]
        raise AnswerFault('a partial answer for a code with no step words')

    key = render_key(view, act=act)
    # Step b has no step d to identify the act. The register refusal has its own suffixed key.
    if page and key in ('checkout_folder_missing', 'checkout_folder_unreadable'):
        return [_fill(PAGE_WORDS['unregister', key], values)]
    if page and family == 'unregister' and (family, key) in PAGE_WORDS:
        return [_fill(PAGE_WORDS[family, key], values), _PAGE_UNREGISTER_REPEAT]
    if family == 'unregister' and key in _UNREGISTER_REFUSALS:
        return [_fill(_UNREGISTER_REFUSALS[key], values), _UNREGISTER_REPEAT]
    if key == 'checkout_id_file_unreadable.delete':
        return [_fill(WORDS[key], values), _NOT_FINISHED[family],
                *_step_lines(view, family, values), unregister_late]
    if key == 'checkout_id_file_unreadable.write':
        retry = 'try again on this page' if page else 'run the same command again'
        return [_fill(WORDS[key], values), _NOT_FINISHED[family], *_step_lines(view, family, values),
                f"Fix the folder's permissions or the disk, then {retry}; it is safe and never ends a registration."]
    if key in ('runtime_not_ready.late', 'new_unservable.late'):
        values['effects'] = '\n'.join(_step_lines(view, 'register', {**values, **(step_names or {})}))
    words = WORDS[key]
    if page:
        words = PAGE_WORDS.get((family, key), words)
        if view.code in ('checkout_registered_elsewhere', 'checkout_route_unmatched'):
            words = words.replace(_NOTHING_CHANGED, _NOTHING_CHANGED + ' ' + _PAGE_WARNING)
    if view.status == 'refused' and view.code not in ('runtime_not_ready', 'new_unservable'):
        whole = _changes_read_whole(view, family)
        if whole is not None:
            return _late_refusal(words, view, family, values, whole, step_names or {}, page=page)
    return _fill(words, values).split('\n')


def render(view: AnswerView, *, surface: Literal['terminal', 'page'] = 'terminal',
           act: Literal['register', 'unregister'] | None = None, checkout: str | None = '.',
           store_root: str | None = None, step_names: Mapping | None = None) -> str:
    return '\n'.join(_lines(view, surface, act, step_names, checkout=checkout, store_root=store_root))


def _exit_for(view: AnswerView) -> int:
    return {'ok': 0, 'refused': 1, 'partial': 2}[view.status]


def _say(out, key: str, values: Mapping | None = None, *, act='register', checkout='.', store_root=None) -> int:
    view = AnswerView('refused', key, values or {}, (), None, None)
    for line in _lines(view, act=act, checkout=checkout, store_root=store_root):
        out(line)
    return 1


def _resolve_step(args, resolve, out, act='register'):
    path = os.path.abspath(args.checkout if args.checkout is not None else os.getcwd())
    result = resolve(path)
    if result.kind == 'resolved':
        return result
    if result.kind == 'not_a_checkout':
        _say(out, 'not_a_checkout', {'path': path})
    else:
        message = result.git_message if result.kind == 'git_no_answer' else None
        _say(out, 'git_no_answer', {'path': path,
                                    'git_message': message if message is not None else _GIT_NO_ANSWER_PHRASE}, act=act)
    return None


def _decision_refusal(decision, common: str, out) -> bool:
    if decision is None or decision.kind not in _STEP_DECISION_REFUSES:
        return False
    own = os.path.join(common, 'hooks')
    if decision.kind == 'hooks_dir_elsewhere':
        view = AnswerView('refused', 'hooks_dir_elsewhere',
                          {'scope': decision.scope, 'value': decision.value, 'own_hooks': own}, (), None, None)
    else:
        view = AnswerView('refused', 'hooks_not_a_folder', {'path': own, 'target': decision.target},
                          (), None, None)
    for line in _lines(view):
        out(line)
    return True


def _decode_route(answer) -> dict:
    """Decode `checkout.route`'s answer; any flag that is not the wire's text is a fault."""
    if type(answer) is not dict or set(answer) != _ROUTE_KEYS:
        raise AnswerFault('checkout.route answered another shape')
    decoded = {}
    for flag in _ROUTE_FLAGS:
        if type(answer[flag]) is not str:
            raise AnswerFault('a route flag is not text')
        try:
            decoded[flag] = bool_from_wire(answer[flag])
        except ValueError as error:
            raise AnswerFault('a route flag is not true or false') from error
    for name in ('project', 'repository', 'repository_id'):
        decoded[name] = _text(answer[name], nullable=True)
    state = _text(answer['repository_state'], nullable=True)
    if state is not None and state not in _REPOSITORY_STATES:
        raise AnswerFault('repository_state is not a known state')
    decoded['repository_state'] = state
    return decoded


def _precheck(answer, project: str, repository: str) -> tuple[str, dict] | None:
    """Section 5 step 2 from `checkout.route` alone; None lets the command ask for the password."""
    if isinstance(answer, api_client.ApiErrorValue):
        kind = answer.cause.get('kind') if isinstance(answer.cause, Mapping) else None
        if kind == 'project_unknown':
            return 'project_unknown', {'project': project}
        if kind == 'runtime_not_ready':
            return 'runtime_not_ready', {}
        raise AnswerFault('checkout.route refused for a reason with no words')
    route = _decode_route(answer)
    if route['open_on_inode']:
        other = route['project']
        if other is None:
            raise AnswerFault('an open route with no project name')
        same = other == project
        if route['repository_name_unread']:
            if same:
                return 'runtime_not_ready', {}
            return 'checkout_registered_elsewhere.name_unread', {'other_project': other}
        if route['repository'] is None:
            return 'checkout_registered_elsewhere.record_missing', {'project': other}
        if not same or route['repository'] != repository:
            return 'checkout_registered_elsewhere', {'other_project': other,
                                                     'other_repository': route['repository']}
        if not route['registered']:
            return 'checkout_route_unmatched', {'project': project, 'repository': repository}
    if route['repository_state'] == 'new_unservable':
        return 'stopped, new repository', {'project': project, 'repository': repository}
    return None


def _send(client, confirm, purpose, act_args, act_line, out, *, store_root=None) -> int:
    act = 'register' if purpose == 'checkout_register' else 'unregister'
    retry = _REGISTER_SAFE if act == 'register' else _UNREGISTER_REPEAT
    step_names = {name: act_args[name] for name in ('project', 'repository') if name in act_args}
    try:
        reply = confirm(client, purpose, act_args, act_line=act_line)
    except operator_terminal.ActNotSent as error:
        if error.line is not None:
            out(error.line)
        out(NOT_SENT_LINE)
        return 1
    except operator_terminal.ActAnswerLost as error:
        out(error.line)
        out(_LOST + retry)
        return 1
    if isinstance(reply, api_client.ApiErrorValue):
        kind = reply.cause.get('kind') if isinstance(reply.cause, Mapping) else None
        if (reply.code, kind) == ('E_API_INTERNAL', 'handler_fault'):
            out(_HANDLER_FAULT + retry)
            return 1
        out(_ACT_REFUSED.format(code=reply.code, kind=kind))
        return 1
    try:
        view = answer_from_mapping(reply)
        lines = _lines(view, act=act, step_names=step_names,
                       checkout=act_args['worktree_path'], store_root=store_root)
    except AnswerFault:
        out(_LOST + retry)
        return 1
    for line in lines:
        out(line)
    return _exit_for(view)


def _route_read(client, request, out, act='register'):
    """Read `checkout.route`; None means the engine gave no answer and the caller has refused."""
    try:
        return client.call('checkout.route', request, deadline=time.monotonic() + ROUTE_WAIT_S)
    except (api_client.EndpointUnavailable, api_client.LocalRefusal, OSError):
        _say(out, 'no service', act=act)
        return None


def run_register(args, *, resolve, decide_by_path, connect, confirm, out) -> int:
    try:
        addresses.validate_name('repository', args.repository)
    except addresses.AddressRefused:
        return _say(out, 'repository_name_invalid', {'name': args.repository})
    resolved = _resolve_step(args, resolve, out)
    if resolved is None:
        return 1
    common, top = resolved.git_common_dir, resolved.worktree_path
    try:
        decision = decide_by_path(common)
    except OSError:
        decision = None  # The act decides again under the lock; this read is advisory.
    if _decision_refusal(decision, common, out):
        return 1
    client = connect(args.store_root)
    if client is None:
        return _say(out, 'no service')
    try:
        answer = _route_read(client, {'git_common_dir': common, 'project': args.project,
                                      'repository': args.repository}, out)
        if answer is None:
            return 1
        try:
            refusal = _precheck(answer, args.project, args.repository)
        except AnswerFault:
            out(_PRE + 'Run the same command again.')
            return 1
        if refusal is not None:
            return _say(out, *refusal, checkout=top, store_root=args.store_root)
        act_args = {'project': args.project, 'repository': args.repository,
                    'git_common_dir': common, 'worktree_path': top}
        return _send(client, confirm, 'checkout_register', act_args,
                     f'Register the checkout {top} with {args.project} as {args.repository}.', out, store_root=args.store_root)
    finally:
        client.close()


def run_unregister(args, *, resolve, connect, confirm, out) -> int:
    resolved = _resolve_step(args, resolve, out, 'unregister')
    if resolved is None:
        return 1
    common, top = resolved.git_common_dir, resolved.worktree_path
    client = connect(args.store_root)
    if client is None:
        return _say(out, 'no service', act='unregister')
    try:
        answer = _route_read(client, {'git_common_dir': common}, out, 'unregister')
        if answer is None:
            return 1
        try:
            if isinstance(answer, api_client.ApiErrorValue):
                raise AnswerFault('checkout.route refused')
            _decode_route(answer)
        except AnswerFault:
            out(_PRE + _UNREGISTER_REPEAT)
            return 1
        return _send(client, confirm, 'checkout_unregister', {'git_common_dir': common, 'worktree_path': top},
                     f'Unregister the checkout {top}.', out, store_root=args.store_root)
    finally:
        client.close()


STATUS_WORDS: Mapping[str, str] = {
 'no_connection': 'The kit could not connect to the engine for this store. Run `adt engine status{store_opt}`, '
                  'then run the same command again.',
 'error_answer': 'The engine returned an error ({code} {kind}). Run `adt engine status{store_opt}`, '
                 'then run the same command again.',
 'unusable_answer': "The kit did not receive a usable answer, so it cannot read this checkout's registration. "
                    "Run the same command again.",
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
 'git_no_answer': 'Git did not answer for {path}: {git_message}. Nothing changed; try again.'}


def _open_route(answer):
    return next((item for item in answer['routes'] if bool_from_wire(item['open'])), None)


def record_case(answer) -> int | None:
    """Select the first matching record line in the order of checkout design S3."""
    if _open_route(answer) is None:
        return None
    if bool_from_wire(answer['path_holder_unread']):
        return 1
    holder = answer['path_holder']
    if holder is None:
        return 2
    same = bool_from_wire(holder['this_route'])
    state = holder['holder_state']
    if bool_from_wire(holder['ledger_ended']):
        if same:
            return 3
        return 5 if state == 'unknown' else 4
    if same:
        return 6
    return {'open': 7, 'ended': 8, 'unknown': 9}[state]


def _status_lines(answer):
    route = _decode_route(answer)
    case = record_case(answer)
    registration = 'registered' if route['registered'] else 'open_on_inode'
    if case is None:
        yield STATUS_WORDS['unregistered']
    else:
        if route['repository_name_unread']:
            registration += '_unread'
        elif route['repository'] is None:
            registration += '_missing'
        yield STATUS_WORDS[registration].format(**route)
        holder = answer['path_holder']
        yield STATUS_WORDS[str(case)].format(
            worktree_path=_open_route(answer)['worktree_path'], project=route['project'],
            checkout_id=holder['checkout_id'] if holder else None)

    for item in answer['routes']:
        key = item['owed']
        if key == 'none':
            continue
        if key == 'write' and (registration != 'registered' or case not in (1, 2, 6, 8)):
            key = 'follow'
        yield STATUS_WORDS[key].format(**item)


def run_status(args, *, resolve: Callable[[str], "AdapterResult"], connect, out) -> int:
    path = os.path.abspath(args.checkout if args.checkout is not None else os.getcwd())
    resolved = resolve(path)
    if resolved.kind != 'resolved':
        message = resolved.git_message if resolved.kind == 'git_no_answer' else None
        out(STATUS_WORDS[resolved.kind].format(path=path, git_message=message if message is not None else _GIT_NO_ANSWER_PHRASE))
        return 1
    targets = _targets(path, args.store_root)
    try:
        client = connect(args.store_root)
    except (api_client.EndpointUnavailable, api_client.LocalRefusal, OSError):
        client = None
    if client is None:
        out(STATUS_WORDS['no_connection'].format(**targets))
        return 1

    # Discovery already selected this client. Even a failure before send is an unusable answer.
    try:
        try:
            answer = client.call('checkout.route', {'git_common_dir': resolved.git_common_dir},
                                 deadline=time.monotonic() + ROUTE_WAIT_S)
        finally:
            client.close()
        if isinstance(answer, api_client.ApiErrorValue):
            error = STATUS_WORDS['error_answer'].format(code=answer.code, kind=answer.cause['kind'], **targets)
        else:
            # Finish decoding before emitting any part of a successful status.
            lines = tuple(_status_lines(answer))
            error = None
    except (api_client.EndpointUnavailable, api_client.LocalRefusal, OSError,
            AnswerFault, KeyError, TypeError, ValueError):
        error = STATUS_WORDS['unusable_answer']
    if error is not None:
        out(error)
        return 1
    for line in lines:
        out(line)
    return 0


def _connect(store_root):
    from relay_engine import lifecycle_paths, store_layout

    root = store_root if store_root is not None else str(store_layout.production_root())
    target = lifecycle_paths.console_target(root, keep_client=True)
    if isinstance(target, lifecycle_paths.ConsoleTargetUnavailable):
        return None
    return target.client


_OPERATOR_HELP = (
    "Only the operator runs these commands, in their own terminal. Each asks for the password once.\n"
    "\n"
    "  adt checkout register --project NAME --repository NAME [--checkout PATH] [--store-root PATH]\n"
    "  adt checkout unregister [--checkout PATH] [--store-root PATH]"
)


def checkout_group(resolve: Callable, decide_by_path: Callable, *, confirm: Callable,
                   out: Callable[[str], object], connect: Callable = _connect) -> CommandGroup:
    def register(args):
        return run_register(args, resolve=resolve, decide_by_path=decide_by_path, connect=connect,
                            confirm=confirm, out=out)

    def unregister(args):
        return run_unregister(args, resolve=resolve, connect=connect, confirm=confirm, out=out)

    def status(args):
        return run_status(args, resolve=resolve, connect=connect, out=out)

    def build(commands):
        group = commands.add_parser('checkout', help="inspect, register or unregister this checkout",
                                    epilog=_OPERATOR_HELP, formatter_class=argparse.RawDescriptionHelpFormatter)
        actions = group.add_subparsers(dest='checkout_action', required=True)
        command = actions.add_parser('register', help='register this checkout; asks for your password once')
        command.add_argument('--project', required=True, metavar='NAME')
        command.add_argument('--repository', required=True, metavar='NAME')
        command.add_argument('--checkout', metavar='PATH')
        command.add_argument('--store-root', metavar='PATH')
        command.set_defaults(handler=register)
        command = actions.add_parser('unregister', help='unregister this checkout; asks for your password once')
        command.add_argument('--checkout', metavar='PATH')
        command.add_argument('--store-root', metavar='PATH')
        command.set_defaults(handler=unregister)
        command = actions.add_parser('status', help='show the registration and any unconfirmed changes')
        command.add_argument('--checkout', metavar='PATH')
        command.add_argument('--store-root', metavar='PATH')
        command.set_defaults(handler=status)

    return CommandGroup('checkout', build)


def truncated_line(answer: Mapping, *, store_root: str) -> str | None:
    if not bool_from_wire(answer['truncated']):
        return None
    return WORDS['list_truncated'].format(n=len(answer['checkouts']), root_q=shlex.quote(store_root))


FORGET_CONFIRM = (
    "Remove this registration? When you confirm, the kit checks {git_common_dir}: if a folder with this "
    "registration's recorded identity is there, nothing is removed and you are sent to Unregister "
    "instead. A different folder at that path, such as a new clone, is left as it is. No folder or file "
    "is changed. If the checkout was moved rather than deleted, its agents' commits and merges there are "
    "refused until you register it again where it is now.")
_FORGET_WORDS = {
    'checkout_selection_stale': WORDS['checkout_selection_stale'],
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


def forget_text(code: str, values: Mapping[str, str]) -> str:
    """The operator page displays this answer as a single complete message."""
    return _fill(_FORGET_WORDS[code], values)
