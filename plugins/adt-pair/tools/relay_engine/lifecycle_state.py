"""Closed lifecycle observations, ordinary status values, and held discovery."""
from collections.abc import Mapping
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from dataclasses import dataclass, field, replace
import hashlib
import json
import os
from pathlib import Path
import re
from shlex import quote
import sqlite3
import stat
import time
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal

from relay_engine import strings
from relay_engine.lifecycle_lock import HolderRecord

if TYPE_CHECKING:
    from relay_engine.api_registry import FrozenApiRegistry
    from relay_engine.api_client import ReadyFile
    from relay_engine.store_layout import IncumbentRecord, ProjectRoute

DownReason = Literal['ordinary', 'identity_unavailable', 'restore_blocked', 'unavailable']
_CAUSES = ('store_job_open', 'catalogue_unopenable', 'catalogue_faulted', 'start_fault', 'ingest_fault')
_STATES = ('running', 'stopped', 'down', 'not answering', 'busy')
_DOWN_REASONS = ('ordinary', 'identity_unavailable', 'restore_blocked', 'unavailable')
_HEX32 = re.compile(r'[0-9a-f]{32}\Z')
_HEX64 = re.compile(r'[0-9a-f]{64}\Z')


def _require(condition, reason):
    if not condition:
        raise ValueError(reason)


def _text(value):
    return type(value) is str


def _optional_text(value):
    return value is None or _text(value)


def _pid(value):
    return type(value) is int and 1 <= value <= 2**64 - 1


def _texts(value):
    return type(value) is tuple and all(_text(member) for member in value)


@dataclass(frozen=True, slots=True)
class ProjectLine:
    project_id: str
    name: str
    state: Literal['served', 'stopped', 'not_served_yet', 'held']
    stopped_since: str | None
    hold: Mapping[str, str] | None = None

    def __post_init__(self):
        _require(_text(self.project_id) and _text(self.name) and _text(self.state)
                 and self.state in ('served', 'stopped', 'not_served_yet', 'held')
                 and _optional_text(self.stopped_since), 'invalid_project_line')
        _require((self.state == 'held') == (self.hold is not None), 'invalid_project_hold')
        if self.hold is not None:
            from relay_engine.api_definitions import PROJECT_HOLD_CAUSE

            _require(isinstance(self.hold, Mapping) and set(self.hold) == {'kind', 'cause'}
                     and self.hold['kind'] in ('seal', 'other') and _text(self.hold['cause'])
                     and re.fullmatch(PROJECT_HOLD_CAUSE, self.hold['cause']), 'invalid_project_hold')
            object.__setattr__(self, 'hold', MappingProxyType(dict(self.hold)))


@dataclass(frozen=True, slots=True)
class RestoreNotChecked:
    kind: Literal['not_checked'] = 'not_checked'

    def __post_init__(self):
        _require(_text(self.kind) and self.kind == 'not_checked', 'invalid_restore_not_checked')


@dataclass(frozen=True, slots=True)
class RestoreClear:
    kind: Literal['clear'] = 'clear'

    def __post_init__(self):
        _require(_text(self.kind) and self.kind == 'clear', 'invalid_restore_clear')


@dataclass(frozen=True, slots=True)
class RestoreUnfinished:
    recovery_job_id: str
    backup: str
    kind: Literal['unfinished'] = field(default='unfinished', kw_only=True)

    def __post_init__(self):
        _require(_text(self.kind) and self.kind == 'unfinished'
                 and _text(self.recovery_job_id) and _text(self.backup), 'invalid_restore_unfinished')


@dataclass(frozen=True, slots=True)
class RestoreAmbiguousObservation:
    job_ids: tuple[str, ...]
    kind: Literal['ambiguous'] = field(default='ambiguous', kw_only=True)

    def __post_init__(self):
        _require(_text(self.kind) and self.kind == 'ambiguous'
                 and _texts(self.job_ids), 'invalid_restore_ambiguous')


@dataclass(frozen=True, slots=True)
class RestoreCheckFailed:
    exception_type: str
    kind: Literal['check_failed'] = field(default='check_failed', kw_only=True)

    def __post_init__(self):
        _require(_text(self.kind) and self.kind == 'check_failed'
                 and _text(self.exception_type), 'invalid_restore_check_failed')


RestoreObservation = (RestoreNotChecked | RestoreClear | RestoreUnfinished
                      | RestoreAmbiguousObservation | RestoreCheckFailed)
_RESTORE_TYPES = (RestoreNotChecked, RestoreClear, RestoreUnfinished,
                  RestoreAmbiguousObservation, RestoreCheckFailed)


def _restore(value):
    _require(type(value) in _RESTORE_TYPES, 'invalid_restore_observation')
    value.__post_init__()


@dataclass(frozen=True, slots=True)
class EngineState:
    state: Literal['running', 'stopped', 'down', 'not answering', 'busy']
    build_id: str | None
    pid: int | None
    store_state: str | None
    held_causes: tuple[str, ...]
    stopped_since: str | None
    holder: HolderRecord | None
    projects: tuple[ProjectLine, ...]
    workers: tuple[Mapping, ...]
    lines: tuple[str, ...]
    stopped_by: str | None
    mode: Literal['normal']
    normal_ready_path: str | None
    down_reason: DownReason | None
    restore_observation: RestoreObservation
    offline_routes: 'tuple[ProjectRoute, ...] | None' = field(default=None, repr=False, compare=False)

    def __post_init__(self):
        _require(_text(self.state) and self.state in _STATES
                 and _text(self.mode) and self.mode == 'normal', 'invalid_normal_state')
        _require(_optional_text(self.build_id) and (self.pid is None or _pid(self.pid))
                 and _optional_text(self.store_state) and _optional_text(self.stopped_since)
                 and _optional_text(self.stopped_by) and _optional_text(self.normal_ready_path)
                 and _texts(self.lines), 'invalid_normal_member')
        _require(self.down_reason is None or (_text(self.down_reason)
                 and self.down_reason in _DOWN_REASONS), 'invalid_down_reason')
        _require(self.state == 'down' or self.down_reason is None, 'down_reason_outside_down')
        _require(_texts(self.held_causes)
                 and all(cause in _CAUSES for cause in self.held_causes)
                 and tuple(cause for cause in _CAUSES if cause in self.held_causes) == self.held_causes,
                 'invalid_held_causes')
        _require(self.store_state in (None, 'serving', 'held'), 'invalid_store_state')
        _require((self.store_state == 'held') == bool(self.held_causes), 'contradictory_store_state')
        _require(type(self.projects) is tuple
                 and all(type(project) is ProjectLine for project in self.projects), 'invalid_projects')
        for project in self.projects:
            project.__post_init__()
        _require(type(self.workers) is tuple
                 and all(isinstance(worker, Mapping) for worker in self.workers), 'invalid_workers')
        _require(self.holder is None or type(self.holder) is HolderRecord, 'invalid_holder')
        if self.holder is not None:
            self.holder.__post_init__()
        _restore(self.restore_observation)
        # Required wire fields cannot turn into fabricated text or null values.
        if self.state == 'running':
            _require(_pid(self.pid), 'missing_answering_pid')
        if self.state == 'not answering':
            _require((self.pid is None) == (self.normal_ready_path is None),
                     'unpaired_not_answering_identity')
        if self.state == 'stopped':
            _require(_text(self.stopped_since) and _text(self.stopped_by), 'missing_stop_text')


@dataclass(frozen=True, slots=True)
class HeldDiagnosticObservation:
    runtime_instance_id: str
    verified_build_id: str
    verified_schema_digest: str
    held_causes: tuple[str, ...]
    kind: Literal['held_diagnostic'] = field(default='held_diagnostic', kw_only=True)
    provenance: Literal['correlated_error_probe'] = field(default='correlated_error_probe', kw_only=True)

    def __post_init__(self):
        _require(_text(self.kind) and self.kind == 'held_diagnostic'
                 and _text(self.provenance) and self.provenance == 'correlated_error_probe',
                 'invalid_diagnostic_provenance')
        _require(_text(self.runtime_instance_id) and _HEX32.fullmatch(self.runtime_instance_id)
                 and _text(self.verified_build_id) and _HEX64.fullmatch(self.verified_build_id)
                 and _text(self.verified_schema_digest) and _HEX64.fullmatch(self.verified_schema_digest)
                 and type(self.held_causes) is tuple
                 and self.held_causes == ('catalogue_unopenable',), 'invalid_diagnostic_metadata')


@dataclass(frozen=True, slots=True)
class HeldProbeOutcome:
    kind: Literal['absent', 'stale_safe', 'verified', 'invalid_unavailable', 'timed_out']
    diagnostic: HeldDiagnosticObservation | None = None

    def __post_init__(self):
        _require(_text(self.kind) and self.kind in (
            'absent', 'stale_safe', 'verified', 'invalid_unavailable', 'timed_out'),
            'invalid_held_probe_kind')
        if self.kind == 'verified':
            _require(type(self.diagnostic) is HeldDiagnosticObservation, 'missing_verified_diagnostic')
            self.diagnostic.__post_init__()
        else:
            _require(self.diagnostic is None, 'unexpected_held_diagnostic')


@dataclass(frozen=True, slots=True)
class DiagnosticEngineState:
    diagnostic: HeldDiagnosticObservation
    pid: int
    lines: tuple[str, ...]
    restore_observation: RestoreNotChecked
    mode: Literal['held_diagnostic'] = field(default='held_diagnostic', kw_only=True)
    state: Literal['running'] = field(default='running', kw_only=True)
    store_id: None = field(default=None, kw_only=True)
    store_kind: None = field(default=None, kw_only=True)
    projects: None = field(default=None, kw_only=True)
    workers: None = field(default=None, kw_only=True)
    build_id: None = field(default=None, kw_only=True)
    normal_ready_path: None = field(default=None, kw_only=True)
    down_reason: None = field(default=None, kw_only=True)
    stopped_at: None = field(default=None, kw_only=True)
    stopped_by: None = field(default=None, kw_only=True)

    def __post_init__(self):
        _require(_text(self.mode) and self.mode == 'held_diagnostic'
                 and _text(self.state) and self.state == 'running'
                 and type(self.diagnostic) is HeldDiagnosticObservation
                 and _pid(self.pid) and _texts(self.lines), 'invalid_diagnostic_state')
        self.diagnostic.__post_init__()
        _require(all(value is None for value in (self.store_id, self.store_kind, self.projects,
                 self.workers, self.build_id, self.normal_ready_path, self.down_reason,
                 self.stopped_at, self.stopped_by)), 'diagnostic_normal_metadata')
        _require(type(self.restore_observation) is RestoreNotChecked, 'diagnostic_restore_checked')
        self.restore_observation.__post_init__()


EngineObservation = EngineState | DiagnosticEngineState


def state_json(state: EngineState) -> dict:
    """Serialize supplied ordinary data; diagnostics have no ordinary value."""
    if type(state) is not EngineState:
        raise TypeError('ordinary_engine_state_required')
    # Recheck the boundary rather than coerce malformed or unknown records.
    state.__post_init__()
    running = state.state == 'running'
    stopped = state.state == 'stopped'
    holder = None
    if state.state == 'busy':
        record = state.holder
        holder = ({'kind': 'unnamed', 'name': None, 'pid': None} if record is None else
                  {'kind': 'engine' if record.holder == 'engine' else 'command',
                   'name': record.holder, 'pid': str(record.pid)})
    return {
        'state': 'not_answering' if state.state == 'not answering' else state.state,
        'pid': str(state.pid) if state.pid is not None and
        state.state in ('running', 'not answering') else None,
        'held_causes': list(state.held_causes) if running and state.store_state == 'held' else [],
        'stopped_at': state.stopped_since if stopped else None,
        'stopped_by': state.stopped_by if stopped else None,
        'holder': holder,
        'projects': [{'project_id': project.project_id, 'name': project.name,
                      'state': project.state, 'stopped_since': project.stopped_since,
                      **({'hold': dict(project.hold)} if project.state == 'held' else {})}
                     for project in state.projects] if running else [],
    }


def diagnostic_state_json(state: DiagnosticEngineState) -> dict:
    if type(state) is not DiagnosticEngineState:
        raise TypeError('diagnostic_engine_state_required')
    state.__post_init__()
    diagnostic = state.diagnostic
    return {
        'format': 'adt-engine-diagnostic-status-v1',
        'state': 'running',
        'mode': 'held_diagnostic',
        'pid': str(state.pid),
        'runtime_instance_id': diagnostic.runtime_instance_id,
        'build_id': diagnostic.verified_build_id,
        'schema_digest': diagnostic.verified_schema_digest,
        'held_causes': list(diagnostic.held_causes),
        'projects': None,
        'workers': None,
        'stopped_at': None,
        'stopped_by': None,
    }


def probe_held_diagnostic(root: str, *, deadline: float | None = None) -> HeldProbeOutcome:
    """Verify one held discovery reply on the socket derived for the selected root."""
    return _probe_held_diagnostic(root, deadline=deadline)


def _probe_held_diagnostic(root, *, deadline=None, socket_budget=None, verified_pid=None):
    from relay_engine.lifecycle_paths import HeldMetadataUnavailable, read_held_locator

    invalid = HeldProbeOutcome('invalid_unavailable')
    try:
        locator = read_held_locator(root)
    except (HeldMetadataUnavailable, OSError, ValueError, RuntimeError):
        return invalid
    if locator is None:
        return HeldProbeOutcome('absent')

    from errno import ECONNREFUSED, ENOENT
    from secrets import randbelow
    import socket
    from time import monotonic

    from relay_engine import api_definitions, api_platform, api_registry, api_schema, api_wire, jcs, version

    try:
        build = version.fingerprint(Path(__file__).resolve().parents[1])
        if locator.build_id != build:
            return invalid
        registry = api_platform.build_platform().registry
        schema = api_schema.export_schema(registry, '3.0')
    except (version.FingerprintError, OSError, ValueError):
        return invalid
    if locator.schema_digest != schema.digest:
        return invalid

    instance = locator.paths.runtime_instance_id
    request_id = str(1 + randbelow(api_definitions.MAX_UINT64))
    request = jcs.jcs_encode({
        'request_id': request_id,
        'op': 'protocol.connect',
        'args': {
            'supported': {'min': schema.protocol, 'max': schema.protocol},
            'required_build_id': build, 'required_schema_digest': schema.digest,
        },
    })
    expected_error = {
        'code': 'E_API_UNAVAILABLE',
        'class': 'unavailable',
        'cause': {
            'kind': 'held_identity_unavailable', 'runtime_instance_id': instance,
            'build_id': build, 'schema_digest': schema.digest,
        },
        'remedy': 'inspect_held_store',
    }
    socket_deadline = monotonic() + 1.0 if socket_budget is None else socket_budget()
    if deadline is not None:
        socket_deadline = min(socket_deadline, deadline)

    def remaining():
        seconds = socket_deadline - monotonic()
        if seconds <= 0:
            raise TimeoutError
        return seconds

    decoder = api_wire.ApiFrameDecoder()
    try:
        remaining()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(remaining())
            try:
                connection.connect(locator.paths.socket_path)
            except OSError as error:
                if error.errno in (ENOENT, ECONNREFUSED):
                    return HeldProbeOutcome('stale_safe')
                raise
            connection.settimeout(remaining())
            connection.sendall(len(request).to_bytes(4, 'big') + request)
            while True:
                connection.settimeout(remaining())
                fragment = connection.recv(4096)
                remaining()
                if not fragment:
                    return invalid
                frames = decoder.feed(fragment)
                if frames:
                    break
            if len(frames) != 1:
                return invalid
            decoder.finish()
            response = api_wire.strict_json_loads(frames[0])
            if response != {'request_id': request_id, 'error': expected_error}:
                return invalid
            error = api_registry.validate_type(registry, api_definitions.TypeRef('ApiError'),
                                               response['error'])
            if isinstance(error, api_registry.ValidationFailure):
                return invalid

            # Only a valid held reply needs confirmation that the peer closed cleanly.
            connection.settimeout(remaining())
            trailing = connection.recv(1)
            remaining()
            if trailing:
                return invalid
    except TimeoutError:
        return HeldProbeOutcome('timed_out')
    except (OSError, api_wire.ApiFrameError, api_wire.StrictJsonError):
        return invalid

    if verified_pid is not None:
        verified_pid(locator.pid)
    return HeldProbeOutcome('verified', HeldDiagnosticObservation(
        instance, build, schema.digest, locator.held_causes))


ProbeOutcome = Literal['answered', 'refused', 'timeout']


@dataclass(frozen=True, slots=True)
class ProbeResult:
    outcome: ProbeOutcome
    status: Mapping | None
    build_id: str | None


def _running_fields(status, pid):
    """Decode only the established seven-key running status contract."""
    if (not isinstance(status, Mapping)
            or set(status) != {'state', 'pid', 'held_causes', 'stopped_at', 'stopped_by', 'holder', 'projects'}
            or status['state'] != 'running' or status['pid'] != str(pid)
            or any(status[key] is not None for key in ('stopped_at', 'stopped_by', 'holder'))
            or type(status['held_causes']) is not list or type(status['projects']) is not list):
        raise ValueError('invalid_running_status')
    causes = tuple(status['held_causes'])
    if causes != tuple(cause for cause in _CAUSES if cause in causes):
        raise ValueError('invalid_held_causes')
    return causes, tuple(ProjectLine(**row) for row in status['projects'])


def probe_ready_status(ready, *, deadline: float) -> ProbeResult:
    """Read normal status over one connection without using the ready build as the answer."""
    from errno import ECONNREFUSED, ENOENT
    import socket
    from relay_engine import api_definitions, api_platform, api_registry, api_wire, jcs

    refused = ProbeResult('refused', None, None)
    timeout = ProbeResult('timeout', None, None)
    registry = api_platform.build_platform().registry
    connected = False

    def remaining():
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise TimeoutError
        return seconds

    def request(connection, request_id, op, args):
        decoder = api_wire.ApiFrameDecoder()
        frame = jcs.jcs_encode({'request_id': request_id, 'op': op, 'args': args})
        connection.settimeout(remaining())
        connection.sendall(len(frame).to_bytes(4, 'big') + frame)
        while True:
            connection.settimeout(remaining())
            chunk = connection.recv(65536)
            remaining()
            if not chunk:
                raise ValueError('missing_status_reply')
            frames = decoder.feed(chunk)
            if frames:
                break
        if len(frames) != 1:
            raise ValueError('ambiguous_status_reply')
        decoder.finish()
        envelope = api_wire.strict_json_loads(frames[0])
        if (type(envelope) is not dict or envelope.get('request_id') != request_id
                or set(envelope) not in ({'request_id', 'result'}, {'request_id', 'error'})):
            raise ValueError('invalid_status_reply')
        return envelope.get('result')

    try:
        remaining()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(remaining())
            connection.connect(ready.socket)
            connected = True
            answer = request(connection, '1', 'protocol.connect', {
                'supported': {'min': '3.0', 'max': '3.0'},
                'required_schema_digest': ready.schema_digest,
            })
            valid = api_registry.validate_type(registry, api_definitions.TypeRef('ConnectResult'), answer)
            if (isinstance(valid, api_registry.ValidationFailure) or answer['protocol'] != '3.0'
                    or answer['schema_digest'] != ready.schema_digest
                    or answer['store_id'] != ready.store_id):
                return refused
            status = request(connection, '2', 'engine.status', {})
            _running_fields(status, ready.pid)
            return ProbeResult('answered', status, answer['build_id'])
    except TimeoutError:
        return timeout
    except OSError as error:
        return refused if connected or error.errno in (ENOENT, ECONNREFUSED) else timeout
    except (ValueError, TypeError, api_wire.ApiFrameError, api_wire.StrictJsonError):
        return refused


def _ordinary(state, line, *, pid=None, path=None, build=None, store=None, causes=(),
              holder=None, projects=(), since=None, by=None, why=None, restore=None):
    return EngineState(state, build, pid, store, causes, since, holder, projects, (), (line,),
                       by, 'normal', path, why, RestoreNotChecked() if restore is None else restore)


def _busy(record, path):
    if record is None:
        line = ("The store is in use by a process the kit cannot name, so the engine's state cannot "
                "be read now. Run adt engine status again in a few seconds.")
    elif record.holder == 'engine':
        line = (f'The engine is starting (process {record.pid}) and has not answered yet. '
                'Run adt engine status again in a minute.')
    else:
        line = (f"The store is in use by {record.holder} (process {record.pid}), so the engine's "
                "state cannot be read until it finishes. Run adt engine status again when it has finished.")
    return _ordinary('busy', line, holder=record, path=path)


def _unavailable(*, path=None, why='unavailable', restore=None, line=None):
    if line is None:
        line = 'The engine is down and its state could not be established. Run adt engine status again.'
    return _ordinary('down', line, path=path, why=why, restore=restore)


def _identity_line(root, fault):
    from relay_engine import lifecycle_paths

    return fault.line if isinstance(fault, lifecycle_paths.StoreUnreadable) else lifecycle_paths.identity_line(root, fault)


UNPRINTABLE_STORE_HINT = ("This store's folder name holds characters this terminal cannot show exactly, "
                          "so no command is shown; give its folder to --store-root yourself.")


def lifecycle_command(root, act, *, project=None):
    from relay_engine import owner_start

    command = {'start': 'adt engine start', 'stop': 'adt engine stop'}[act]
    if project is not None:
        command += f' --project {quote(project)}'
    if Path(root) != owner_start._production_root():
        command += f' --store-root {quote(str(root))}'
    return command if strings.terminal_field(command) == command else None


def store_start_command(root):
    return lifecycle_command(root, 'start')


def stopped_store_lines(root, since):
    line = f'The engine is stopped since {since}.'
    command = store_start_command(root)
    return ((line, UNPRINTABLE_STORE_HINT) if command is None else
            (f'{line} Start it with: {command}',))


def cold_start_lines(root, routes, project_id=None):
    from relay_engine import owner_start

    if Path(root) != owner_start._production_root():
        return ("This alpha has no command that starts an engine for a store outside your home's .adt folder.",)
    active = {route.project_id: route.name for route in routes if route.state == 'active'}
    startable = owner_start.startable_projects(root, tuple(active))
    if startable is None:
        return ("The engine's store is in use, so this command cannot tell which project can start it; "
                'run it again in a moment.',)
    if not startable:
        return ('No active project in this store has a restart record that adt engine run '
                'can use, so it cannot start this store in this alpha.',)
    prefix = ()
    choices = ()
    if project_id not in startable:
        if project_id is not None:
            name = active.get(project_id, project_id)
            prefix = (f'Project {name} has no restart record yet, so the start uses another project.',)
        if len(startable) == 1:
            project_id = startable[0]
        else:
            project_id = 'PROJECT_ID'
            choices = ('Projects that can start: ' + ', '.join(
                f'{active[item]} ({item})' for item in startable),)
    command = f'adt engine run --store-root {quote(str(root))} --project-id {quote(project_id)}'
    if strings.terminal_field(command) != command:
        return (UNPRINTABLE_STORE_HINT,)
    return (*prefix, f'To start it in this terminal: {command}', *choices)


def _read_offline_status(root):
    from uuid import uuid4
    from relay_engine import api_writer, store_layout, store_steps
    writer = api_writer.StoreWriter(root, runtime_instance_id=uuid4().hex)
    try:
        writer.start()
        def read(conns):
            db = conns['catalogue']
            return store_layout.open_stops(db), store_layout.project_routes(db)

        return writer.read_declared(store_steps.Declared(catalogue='read', ledgers={}), read)
    finally:
        if not writer.settle_private_io(time.monotonic() + 2.0):
            os._exit(75)


def _locked_observation(root, path, identity_ok, identity_fault):
    from relay_engine import api_writer, errors, store_backup, store_layout

    try:
        unfinished = store_backup.unfinished_restore(root)
    except store_backup.RestoreAmbiguous as error:
        return _unavailable(path=path, why='restore_blocked',
                            restore=RestoreAmbiguousObservation(error.job_ids),
                            line=(f'Restores of store {root} (jobs {", ".join(error.job_ids)}) '
                                  'began to replace the store and did not finish. The engine cannot start. '
                                  'Do not choose a backup. '
                                  f'Leave {root} and every folder in {root}/recovery unchanged.'))
    except Exception as error:
        return _unavailable(
            path=path, why='restore_blocked', restore=RestoreCheckFailed(type(error).__name__),
            line=(f'The engine store at {root} could not be checked for an unfinished restore '
                  f'({type(error).__name__}: {error}). Run this command again; if this line repeats, '
                  'the store needs the operator.'))
    if unfinished is not None:
        return _unavailable(path=path, why='restore_blocked',
                            restore=RestoreUnfinished(unfinished.recovery_job_id, unfinished.backup),
                            line=(f'A restore of store {root} from {unfinished.backup} (job '
                                  f'{unfinished.recovery_job_id}) began to replace the store and did not finish. '
                                  'The engine cannot start. No adt command can finish it. '
                                  f'Leave {root}, {root}/recovery/{unfinished.recovery_job_id} '
                                  f'and {unfinished.backup} unchanged.'))
    clear = RestoreClear()
    if not identity_ok:
        return _unavailable(path=path, why='identity_unavailable', restore=clear,
                            line=_identity_line(root, identity_fault) if identity_fault is not None else None)
    try:
        rows, routes = _read_offline_status(root)
    except (api_writer.WriterUnavailable, api_writer.UndeclaredFile, store_layout.LayoutFault,
            sqlite3.DatabaseError, errors.EngineError, OSError) as error:
        return _unavailable(path=path, why='identity_unavailable', restore=clear,
                            line=_identity_line(root, error.__cause__ or error))
    row = next((row for row in rows if row.scope == 'store'), None)
    if row is not None:
        since = row.stopped_at
        if re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+00:00', since):
            since = since[:-6] + 'Z'
        lines = stopped_store_lines(root, since)
        stopped = _ordinary('stopped', lines[0], path=path, since=since, by=row.stopped_by, restore=clear)
        return replace(stopped, lines=lines)
    observation = _ordinary('down', 'The engine is not running.', path=path, why='ordinary', restore=clear)
    return replace(observation, offline_routes=tuple(routes))


def engine_state(store_root: str, *, probe, lock, clock, deadline=None) -> EngineObservation:
    """Observe the root in held, ready, then lock/restore order.

    Socket deadlines, including a caller's cap, are absolute monotonic times.
    The observer's clock seam does not set or spend the transport budget.
    """
    from relay_engine import api_client, errors, lifecycle_paths, store_cli, store_layout

    root = lifecycle_paths.canonical_locator_root(store_root)
    socket_limit = None
    verified_pid = None

    def socket_deadline():
        nonlocal socket_limit
        if socket_limit is None:
            socket_limit = time.monotonic() + 1.0
            if deadline is not None:
                socket_limit = min(socket_limit, deadline)
        return socket_limit

    def record_verified_pid(pid):
        nonlocal verified_pid
        verified_pid = pid

    held = _probe_held_diagnostic(root, socket_budget=socket_deadline, verified_pid=record_verified_pid)
    if held.kind == 'verified':
        return DiagnosticEngineState(held.diagnostic, verified_pid, (
            'The engine is held because the catalogue could not be opened.',
            'Normal store identity, projects, workers and engine version are unavailable.',
        ), RestoreNotChecked())
    if held.kind not in ('absent', 'stale_safe'):
        return _ordinary('not answering', 'The engine for the held store is not answering.')

    def observe(*, lookup, retry_pointer=False):
        path = None
        identity_ok = False
        identity_fault = None
        if lookup:
            try:
                target = lifecycle_paths.store_target(root)
            except (lifecycle_paths.StoreUnreadable, errors.EngineError) as error:
                identity_fault = error
            except (ValueError, OSError):
                return _unavailable()
            else:
                identity_ok = True
                store_id, path = target.store_id, target.ready_path
                try:
                    ready = api_client.read_ready_file(path)
                except api_client.LocalRefusal:
                    pass
                else:
                    if ready.store_id == store_id and _pid(ready.pid):
                        return _observe_ready(ready, path, probe, socket_deadline())

        try:
            with lock(root, 'adt engine status'):
                return _locked_observation(root, path, identity_ok, identity_fault)
        except store_cli.StoreBusy as busy:
            if retry_pointer:
                try:
                    disappeared = lifecycle_paths.read_held_locator(root) is None
                except (lifecycle_paths.HeldMetadataUnavailable, OSError, ValueError, RuntimeError):
                    disappeared = False
                if disappeared:
                    return observe(lookup=True)
            return _busy(busy.record, path)
        except (store_layout.LayoutFault, OSError):
            return _unavailable(path=path, why='identity_unavailable' if identity_fault is not None else 'unavailable',
                                line=_identity_line(root, identity_fault) if identity_fault is not None else None)

    return observe(lookup=held.kind == 'absent', retry_pointer=held.kind == 'stale_safe')


def _observe_ready(ready, path, probe, deadline):
    result = (probe(ready, deadline=deadline) if time.monotonic() < deadline
              else ProbeResult('timeout', None, None))
    if result.outcome == 'timeout':
        return _ordinary('not answering', f'The engine (process {ready.pid}) is not answering.',
                         pid=ready.pid, path=path)
    if result.outcome != 'answered' or not _text(result.build_id) or not _HEX64.fullmatch(result.build_id):
        return _unavailable(path=path)
    try:
        causes, projects = _running_fields(result.status, ready.pid)
    except (TypeError, ValueError):
        return _unavailable(path=path)
    line = f'The engine is running (process {ready.pid}).'
    if causes:
        line += f' The store is held: {", ".join(causes)}.'
    return _ordinary('running', line, pid=ready.pid, path=path, build=result.build_id,
                     store='held' if causes else 'serving', causes=causes, projects=projects)


@dataclass(frozen=True, slots=True)
class InstallIdentity:
    layout: Literal['kit', 'plugin'] | None
    launcher_path: str
    launcher_target: str
    interpreter: str
    kit: str
    build_id: str | None
    schema_digest: str | None
    monitor_sha256: str | None
    monitor_paths: tuple[tuple[str, str | None], ...]
    plugins: tuple[tuple[str | None, str | None], ...]
    reason: str | None
    registry: 'FrozenApiRegistry | None' = field(repr=False, compare=False)


def _regular_bytes(path: Path, entry: os.stat_result) -> bytes:
    if not stat.S_ISREG(entry.st_mode):
        raise ValueError('not-regular')
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not os.path.samestat(entry, os.fstat(fd)):
            raise ValueError('file-changed')
        chunks = []
        while chunk := os.read(fd, 1024 * 1024):
            chunks.append(chunk)
        return b''.join(chunks)
    finally:
        os.close(fd)


def launcher_state(home: Path, expected: bytes) -> str:
    from relay_engine import account_layout

    path = account_layout.launcher(home)
    try:
        entry = path.lstat()
    except FileNotFoundError:
        return 'missing'
    except OSError:
        return 'unreadable'
    if not stat.S_ISREG(entry.st_mode) or entry.st_uid != os.getuid():
        return 'not-regular'
    if not entry.st_mode & stat.S_IXUSR or not os.access(path, os.X_OK):
        return 'not-executable'
    try:
        return 'ok' if _regular_bytes(path, entry) == expected else 'differs'
    except (OSError, ValueError):
        return 'unreadable'


def plugin_tree_sha256(plugin_dir: Path) -> str | None:
    """Hash the globally sorted inventory, independent of traversal order."""
    pending = [plugin_dir / 'hooks', plugin_dir / 'tools']
    files = []
    try:
        while pending:
            directory = pending.pop()
            if not stat.S_ISDIR(directory.lstat().st_mode):
                return None
            for path in directory.iterdir():
                relative = path.relative_to(plugin_dir).as_posix().encode('utf-8')
                if b'\n' in relative:
                    return None
                entry = path.lstat()
                if stat.S_ISDIR(entry.st_mode):
                    if path.name != '__pycache__':
                        pending.append(path)
                elif not stat.S_ISREG(entry.st_mode):
                    return None
                elif path.name != '__pycache__' and not path.name.endswith('.pyc'):
                    digest = hashlib.sha256(_regular_bytes(path, entry)).hexdigest()
                    files.append((relative, digest))
    except (OSError, ValueError):
        return None
    result = hashlib.sha256()
    for relative, digest in sorted(files):
        result.update(digest.encode('ascii') + b' ' + relative + b'\n')
    return result.hexdigest()


def _plugin_manifest(folder: Path) -> Path | None:
    for name in ('.claude-plugin', '.codex-plugin'):
        path = folder / name / 'plugin.json'
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        return path
    return None


def _install_layout(root: Path):
    plugins = root / 'plugins'
    try:
        entry = plugins.lstat()
    except FileNotFoundError:
        manifest = _plugin_manifest(root)
        return ('plugin', [(root, manifest)]) if manifest else (None, [])
    if not stat.S_ISDIR(entry.st_mode):
        return None, []
    found = []
    for folder in sorted(plugins.iterdir()):
        mode = folder.lstat().st_mode
        if stat.S_ISLNK(mode):
            raise ValueError('plugin-link')
        if stat.S_ISDIR(mode):
            manifest = _plugin_manifest(folder)
            if manifest:
                found.append((folder, manifest))
    return 'kit', found


def install_identity(tools_dir: Path, interpreter: str) -> InstallIdentity:
    from relay_engine import account_layout, api_platform, api_schema, version

    tools_dir = tools_dir.resolve()
    try:
        build = version.fingerprint(tools_dir)
    except (version.FingerprintError, OSError):
        build = None
    # The pin can be unavailable while the registry still validates replies.
    registry = None
    try:
        registry = api_platform.build_platform().registry
        schema = api_schema.export_schema(registry, '3.0').digest
    except Exception:
        schema = None

    reason = None
    try:
        layout, folders = _install_layout(tools_dir.parent)
    except (OSError, ValueError):
        layout, folders = None, []
        reason = 'install-unreadable'
    if layout is None and not reason:
        reason = 'layout-unknown'
    if build is None or schema is None:
        reason = reason or 'install-unreadable'

    monitors = [tools_dir / 'adapters/relay-monitor.py'] if layout == 'kit' else []
    plugins = []
    for folder, manifest in folders:
        monitors.append(folder / 'tools/adapters/relay-monitor.py')
        try:
            data = json.loads(_regular_bytes(manifest, manifest.lstat()).decode('utf-8'))
            name = data.get('name') if isinstance(data, dict) else None
            if not isinstance(name, str) or not name:
                name = None
        except (ValueError, OSError):
            name = None
        digest = plugin_tree_sha256(folder)
        if name is None or digest is None:
            reason = reason or 'install-unreadable'
        plugins.append((name, digest))

    paths = []
    for path in monitors:
        try:
            digest = hashlib.sha256(_regular_bytes(path, path.lstat())).hexdigest()
        except (OSError, ValueError):
            digest = None
            reason = reason or 'install-unreadable'
        paths.append((str(path), digest))
    hashes = {digest for _, digest in paths}
    monitor = None
    if None not in hashes and len(hashes) == 1:
        monitor = next(iter(hashes))
    elif len(hashes) > 1:
        reason = reason or 'monitor-copies-differ'
    return InstallIdentity(
        layout, str(account_layout.launcher(Path.home())), str((tools_dir / 'adt').resolve()),
        interpreter, version.KIT_VERSION, build, schema, monitor,
        tuple(paths), tuple(plugins), reason, registry)


@dataclass(frozen=True, slots=True)
class StoppedResult:
    store_root: str
    locator: str | None
    reason: str | None
    result: Literal['stopped', 'not-proven'] = 'not-proven'
    exit: int = 4
    checked_at: str | None = None
    restore: RestoreUnfinished | RestoreAmbiguousObservation | None = field(default=None, repr=False)


def _checked_at() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def _locked_status(target) -> tuple[str, RestoreUnfinished | RestoreAmbiguousObservation | None]:
    """Only ordinary down or a stopped store under the start lock proves absence."""
    from relay_engine import store_cli, store_layout

    try:
        with store_cli.held_store(target.root, 'adt engine verify'):
            observation = _locked_observation(target.root, target.ready_path, True, None)
    except store_cli.StoreBusy:
        return 'store-busy', None
    except (store_layout.LayoutFault, OSError):
        return 'identity-unavailable', None
    restore = observation.restore_observation
    if isinstance(restore, RestoreUnfinished):
        return 'restore-unfinished', restore
    if isinstance(restore, RestoreAmbiguousObservation):
        return 'restore-ambiguous', restore
    if not isinstance(restore, RestoreClear):
        return 'restore-unchecked', None
    if observation.state == 'stopped':
        return 'stopped', None
    if observation.state == 'down' and observation.down_reason == 'ordinary':
        return 'down', None
    return 'identity-unavailable', None


def _locator_metadata(root):
    from relay_engine import lifecycle_paths

    with ExitStack() as stack:
        directory = lifecycle_paths._open_directory(stack, root)
        try:
            data = lifecycle_paths._read_metadata(directory, lifecycle_paths._LIVE_LOCATOR, 8192)
        except FileNotFoundError:
            return None
        if set(data) != {'arm', 'runtime', 'socket', 'ready', 'build', 'schema', 'instance'}:
            raise ValueError('invalid live locator')
        return data


def observe_stopped(store_root: str) -> StoppedResult:
    """Observe only metadata and the locked store. Never contact a service."""
    from relay_engine import errors, lifecycle_paths

    try:
        root = lifecycle_paths.canonical_locator_root(store_root)
    except (FileNotFoundError, NotADirectoryError):
        return StoppedResult(store_root, None, 'no-store')
    except (OSError, ValueError, RuntimeError):
        return StoppedResult(store_root, None, 'identity-unavailable')
    try:
        if lifecycle_paths.read_held_locator(root) is not None:
            return StoppedResult(root, None, 'held-present')
    except (lifecycle_paths.HeldMetadataUnavailable, OSError, ValueError, RuntimeError):
        return StoppedResult(root, None, 'held-invalid')
    try:
        target = lifecycle_paths.store_target(root)
    except (lifecycle_paths.StoreUnreadable, errors.EngineError, OSError, ValueError):
        return StoppedResult(root, None, 'identity-unavailable')
    try:
        if _locator_metadata(root) is not None:
            return StoppedResult(root, 'ok', 'locator-present')
    except (lifecycle_paths.HeldMetadataUnavailable, OSError, ValueError, RecursionError):
        return StoppedResult(root, 'invalid', 'locator-invalid')
    status, restore = _locked_status(target)
    if status in ('down', 'stopped'):
        return StoppedResult(root, 'missing', None, 'stopped', 0, _checked_at())
    return StoppedResult(root, 'missing', status, restore=restore)


@dataclass(frozen=True, slots=True)
class _EngineIdentity:
    pid: int | None = None
    store_id: str | None = None
    runtime_instance_id: str | None = None
    build_id: str | None = None
    schema_digest: str | None = None


@dataclass(frozen=True, slots=True)
class VerifyResult:
    store_root: str
    result: str
    exit: int
    reason: str | None
    locator: str | None = None
    publication: str | None = None
    engine: _EngineIdentity = _EngineIdentity()
    differs: tuple[str, ...] = ()
    checked_at: str | None = None
    restore: RestoreUnfinished | RestoreAmbiguousObservation | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class _Publication:
    root: str
    directory: int
    runtime: int
    data: dict
    arm: 'IncumbentRecord'
    ready: 'ReadyFile'


def _valid_member(registry, name, value):
    from relay_engine import api_definitions, api_registry

    checked = api_registry.validate_type(registry, api_definitions.TypeRef(name), value)
    return not isinstance(checked, api_registry.ValidationFailure)


def _read_ready(path, registry):
    """Keep api_client.read_ready_file checks without exporting a local schema."""
    from relay_engine import api_client

    if not path:
        raise api_client.LocalRefusal('endpoint_not_selected')
    try:
        target = Path(path).absolute()
        parent = target.parent.stat()
        entry = target.lstat()
        if (not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.getuid()
                or stat.S_IMODE(parent.st_mode) != 0o700
                or not stat.S_ISREG(entry.st_mode) or entry.st_uid != os.getuid()
                or entry.st_mode & 0o022):
            raise api_client.LocalRefusal('ready_file_invalid')
        with open(target, 'rb', opener=lambda name, flags: os.open(name, flags | os.O_NOFOLLOW)) as stream:
            if not os.path.samestat(entry, os.fstat(stream.fileno())):
                raise api_client.LocalRefusal('ready_file_invalid')
            data = json.loads(stream.read(16385))
        if (type(data) is not dict
                or not {'format', 'socket', 'store_id', 'build_id', 'schema_digest', 'pid'} <= set(data)
                or data['format'] != 'adt-ready-v1' or type(data['socket']) is not str
                or not Path(data['socket']).is_absolute()
                or Path(data['socket']).resolve().parent != target.parent.resolve()
                or not _valid_member(registry, 'OpaqueId', data['store_id'])
                or not _valid_member(registry, 'Digest', data['build_id'])
                or not _valid_member(registry, 'Digest', data['schema_digest'])
                or type(data['pid']) is not int or data['pid'] < 1):
            raise api_client.LocalRefusal('ready_file_invalid')
        return api_client.ReadyFile(str(target), data['socket'], data['store_id'], data['build_id'],
                                    data['schema_digest'], data['pid'])
    except (OSError, ValueError, TypeError, KeyError):
        raise api_client.LocalRefusal('ready_file_invalid') from None


def _inode(info):
    return [info.st_dev, info.st_ino]


@contextmanager
def _read_publication(root, registry):
    """Retain the observed directories through the final publication check."""
    from uuid import UUID
    from relay_engine import lifecycle_paths, store_layout

    with ExitStack() as stack:
        directory = lifecycle_paths._open_directory(stack, root)
        try:
            data = lifecycle_paths._read_metadata(directory, lifecycle_paths._LIVE_LOCATOR, 8192)
        except FileNotFoundError:
            yield None
            return
        if set(data) != {'arm', 'runtime', 'socket', 'ready', 'build', 'schema', 'instance'}:
            raise ValueError('invalid live locator')
        arm = store_layout.IncumbentGuard._parse_record(store_layout._canonical_frame(data['arm']))
        record = lifecycle_paths._read_metadata(directory, store_layout._INCUMBENT,
                                                store_layout._INCUMBENT_LIMIT)
        if record != data['arm'] or arm.phase != 'armed' or list(arm.root) != _inode(os.fstat(directory)):
            raise ValueError('wrong live epoch')
        lock = os.stat(arm.lock_name, dir_fd=directory, follow_symlinks=False)
        if store_layout._owned_inode(lock) != arm.lock:
            raise ValueError('wrong live lock')
        owner = arm.owner
        if UUID(owner.epoch).hex != data['instance']:
            raise ValueError('wrong live instance')
        runtime = lifecycle_paths._open_directory(stack, owner.runtime)
        if _inode(os.fstat(runtime)) != data['runtime']:
            raise ValueError('wrong live runtime')
        ready_info = os.stat('ready.json', dir_fd=runtime, follow_symlinks=False)
        sock_info = os.stat('api.sock', dir_fd=runtime, follow_symlinks=False)
        if (_inode(ready_info) != data['ready'] or _inode(sock_info) != data['socket']
                or not stat.S_ISSOCK(sock_info.st_mode) or sock_info.st_uid != os.geteuid()):
            raise ValueError('wrong live publication')
        ready = _read_ready(str(Path(owner.runtime) / 'ready.json'), registry)
        if ((ready.store_id, ready.pid, ready.socket, ready.build_id, ready.schema_digest) !=
                (arm.store, owner.pid, str(Path(owner.runtime) / 'api.sock'), data['build'], data['schema'])):
            raise ValueError('wrong live endpoint')
        yield _Publication(root, directory, runtime, data, arm, ready)


def _recheck_publication(pub):
    from relay_engine import lifecycle_paths, store_layout

    data = pub.data
    try:
        return (lifecycle_paths._read_metadata(pub.directory, lifecycle_paths._LIVE_LOCATOR, 8192) == data
                and lifecycle_paths._read_metadata(pub.directory, store_layout._INCUMBENT,
                                                   store_layout._INCUMBENT_LIMIT) == data['arm']
                and _inode(os.stat(pub.root, follow_symlinks=False)) == list(pub.arm.root)
                and _inode(os.stat(pub.arm.owner.runtime, follow_symlinks=False)) == data['runtime']
                and _inode(os.stat('ready.json', dir_fd=pub.runtime, follow_symlinks=False)) == data['ready']
                and _inode(os.stat('api.sock', dir_fd=pub.runtime, follow_symlinks=False)) == data['socket'])
    except (OSError, ValueError, RecursionError, lifecycle_paths.HeldMetadataUnavailable):
        return False


def _connect_once(pub, args, registry, deadline):
    """Send only the caller's pins, after checking the owner on this socket."""
    from secrets import randbelow
    import socket
    from relay_engine import api_definitions, api_wire, jcs, lifecycle_paths

    def remaining():
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise TimeoutError
        return seconds

    request_id = str(1 + randbelow(api_definitions.MAX_UINT64))
    request = jcs.jcs_encode({'request_id': request_id, 'op': 'protocol.connect', 'args': args})
    owner = pub.arm.owner
    decoder = api_wire.ApiFrameDecoder()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
        peer.settimeout(remaining())
        peer.connect(pub.ready.socket)
        if (lifecycle_paths._peer_pid(peer) != owner.pid
                or lifecycle_paths._native_identity(owner.pid) != (owner.birth, owner.boot)):
            raise ValueError('wrong live peer')
        peer.settimeout(remaining())
        peer.sendall(len(request).to_bytes(4, 'big') + request)
        while True:
            peer.settimeout(remaining())
            fragment = peer.recv(4096)
            remaining()
            if not fragment:
                raise ValueError('missing reply')
            frames = decoder.feed(fragment)
            if frames:
                break
        if len(frames) != 1:
            raise ValueError('invalid frame count')
        decoder.finish()
        reply = api_wire.strict_json_loads(frames[0])
    if (type(reply) is not dict or reply.get('request_id') != request_id
            or set(reply) not in ({'request_id', 'result'}, {'request_id', 'error'})):
        raise ValueError('invalid reply')
    key, name = ('result', 'ConnectResult') if 'result' in reply else ('error', 'ApiError')
    if not _valid_member(registry, name, reply[key]):
        raise ValueError('invalid reply member')
    return reply


def _connect_args(build, schema):
    args = {'supported': {'min': '3.0', 'max': '3.0'}}
    if build is not None:
        args['required_build_id'] = build
    if schema is not None:
        args['required_schema_digest'] = schema
    return args


def _reply_matches(pub, answer, build, schema):
    return (answer['protocol'] == '3.0' and answer['store_id'] == pub.arm.store
            and answer['runtime_instance_id'] == pub.data['instance']
            and (build is None or answer['build_id'] == build)
            and (schema is None or answer['schema_digest'] == schema))


def _confirmed_pin(cause, args):
    field = cause['field']
    return (args.get('required_' + field) == cause['required']
            and cause['required'] != cause['actual'])


def _second_schema(pub, install, build, deadline, after_connection):
    """Only the original owner can add a schema to a confirmed build difference."""
    schema = install.schema_digest
    if schema is None:
        return None
    args = _connect_args(None, schema)
    try:
        reply = _connect_once(pub, args, install.registry, deadline)
    except (OSError, ValueError, TypeError, RecursionError):
        return None
    if after_connection:
        after_connection(6)
    if 'result' in reply:
        return schema if _reply_matches(pub, reply['result'], build, schema) else None
    cause = reply['error']['cause']
    if cause['kind'] == 'runtime_not_ready':
        return schema
    if cause['kind'] == 'pin_mismatch' and _confirmed_pin(cause, args):
        return cause['actual']
    return None


def _compare_engine(pub, install, deadline, after_connection):
    """Return confirmed engine fields, differences, and the first reply fault."""
    build, schema = install.build_id, install.schema_digest
    args = _connect_args(build, schema)
    engine = _EngineIdentity(pid=pub.arm.owner.pid)
    try:
        reply = _connect_once(pub, args, install.registry, deadline)
    except (OSError, ValueError, TypeError, RecursionError):
        return engine, (), 'connection-unavailable'
    if after_connection:
        after_connection(5)
    if 'result' in reply:
        answer = reply['result']
        if not _reply_matches(pub, answer, build, schema):
            return engine, (), 'reply-inconsistent'
        # Only a requested pin has proved equality. Keep an omitted pin unknown.
        return (_EngineIdentity(engine.pid, answer['store_id'], answer['runtime_instance_id'],
                                build, schema), (), None)
    cause = reply['error']['cause']
    if cause['kind'] == 'runtime_not_ready':
        return replace(engine, build_id=build, schema_digest=schema), (), 'not-ready'
    if cause['kind'] != 'pin_mismatch':
        return engine, (), 'connection-refused'
    if not _confirmed_pin(cause, args):
        return engine, (), 'reply-inconsistent'
    actual = cause['actual']
    if cause['field'] == 'schema_digest':
        return replace(engine, build_id=build, schema_digest=actual), ('schema_digest',), None
    confirmed = _second_schema(pub, install, actual, deadline, after_connection)
    differs = ('build_id',)
    if confirmed is not None and confirmed != schema:
        differs += ('schema_digest',)
    return replace(engine, build_id=actual, schema_digest=confirmed), differs, None


def _publication_state(pub, engine):
    if not _recheck_publication(pub):
        return 'changed'
    if ((engine.build_id is not None and engine.build_id != pub.ready.build_id)
            or (engine.schema_digest is not None and engine.schema_digest != pub.ready.schema_digest)):
        return 'stale'
    if engine.build_id is not None and engine.schema_digest is not None:
        return 'ok'
    return None


def verify_live(store_root: str, install: InstallIdentity, *, deadline: float,
                after_connection=None) -> VerifyResult:
    """Verify the selected engine independently of the launcher decision."""
    from relay_engine import api_client, errors, lifecycle_paths, store_layout

    reason = install.reason
    if install.registry is None or install.build_id is None or install.schema_digest is None:
        reason = reason or 'install-unreadable'
    try:
        root = lifecycle_paths.canonical_locator_root(store_root)
    except (FileNotFoundError, NotADirectoryError):
        return VerifyResult(store_root, 'not-proven', 4, reason or 'no-store')
    except (OSError, ValueError, RuntimeError):
        return VerifyResult(store_root, 'not-proven', 4, reason or 'identity-unavailable')
    if install.registry is None:
        return VerifyResult(root, 'not-proven', 4, reason)
    held = probe_held_diagnostic(root, deadline=deadline)
    if held.kind not in ('absent', 'stale_safe'):
        return VerifyResult(root, 'not-proven', 4, reason or 'held-unproven')

    with ExitStack() as stack:
        try:
            pub = stack.enter_context(_read_publication(root, install.registry))
        except (api_client.LocalRefusal, store_layout.LayoutFault, lifecycle_paths.HeldMetadataUnavailable,
                OSError, ValueError, TypeError, RecursionError):
            locator = 'invalid'
        else:
            locator = 'ok' if pub is not None else 'missing'
        if locator != 'ok':
            if held.kind == 'stale_safe':
                return VerifyResult(root, 'not-proven', 4, reason or 'held-unproven', locator)
            try:
                target = lifecycle_paths.store_target(root)
            except (lifecycle_paths.StoreUnreadable, errors.EngineError, OSError, ValueError):
                status, restore = 'identity-unavailable', None
            else:
                status, restore = _locked_status(target)
            if reason is None and status in ('stopped', 'down'):
                return VerifyResult(root, 'not-running', 3, status, locator)
            return VerifyResult(root, 'not-proven', 4, reason or status, locator,
                                restore=restore if reason is None else None)

        engine, differs, fault = _compare_engine(pub, install, deadline, after_connection)
        publication = _publication_state(pub, engine)

    if differs:
        return VerifyResult(root, 'mismatch', 1, None, locator, publication, engine, differs)
    if publication == 'changed':
        fault = 'owner-changed'
    elif publication == 'stale':
        fault = 'publication-stale'
    if reason or fault or publication != 'ok':
        return VerifyResult(root, 'not-proven', 4, reason or fault or 'identity-unavailable',
                            locator, publication, engine)
    return VerifyResult(root, 'match', 0, None, locator, publication, engine, checked_at=_checked_at())


@dataclass(frozen=True, slots=True)
class _LauncherProcess:
    pid: int
    kind: str
    target: str


@dataclass(frozen=True, slots=True)
class IdleResult:
    result: Literal['idle', 'busy', 'not-proven'] = 'not-proven'
    exit: int = 4
    checked_at: str | None = None
    processes: tuple[_LauncherProcess, ...] = ()


def scan_idle(uid: int, *, list_processes) -> IdleResult:
    """Inspect one account snapshot. Never include unrelated arguments in the result."""
    from relay_engine import account_layout

    if list_processes is None:
        return IdleResult()
    try:
        listing = list_processes(uid)
    except Exception:
        return IdleResult()
    if not isinstance(listing, bytes):
        return IdleResult()

    own_pid = os.getpid()
    saw_self = False
    matches = []
    suffixes = ('/tools/adt', '/' + account_layout.LAUNCHER)
    try:
        for row in os.fsdecode(listing).split('\n'):
            if not row:
                continue
            fields = row.split()
            if not fields or not fields[0].isascii() or not fields[0].isdecimal():
                return IdleResult()
            pid = int(fields[0])
            if pid == own_pid:
                saw_self = True
            for target, kind in zip(fields[1:], fields[2:]):
                if target.endswith(suffixes) and kind in ('hook', 'act'):
                    path = os.fsencode(target).decode('utf-8', errors='backslashreplace')
                    matches.append(_LauncherProcess(pid, kind, path))
                    break
    except ValueError:
        return IdleResult()

    # Require the caller even when no launcher matched. This cannot prove completeness.
    if not saw_self:
        return IdleResult()
    if matches:
        return IdleResult('busy', 1, _checked_at(), tuple(matches))
    return IdleResult('idle', 0, _checked_at())
