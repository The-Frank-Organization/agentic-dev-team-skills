"""Project seat reads and operator unseat for the Platform API."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import closing
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

from relay_engine import addresses, api_compose, api_definitions as d, api_platform
from relay_engine.api_principals import OperatorPrincipal
from relay_engine.api_protocol import ComponentRefusal

if TYPE_CHECKING:
    import sqlite3

    from relay_engine.api_writer import JobOutcome, StorePort


@dataclass(frozen=True)
class SeatSession:
    generation: int
    host: str
    signed_in_at: int


@dataclass(frozen=True)
class SeatEntry:
    seat_id: str
    team_instance_id: str
    team: str
    role: str
    address: str
    stood_down: bool
    session: SeatSession | None


def list_seats(conn: sqlite3.Connection) -> tuple[SeatEntry, ...]:
    """Include vacant seats and seats whose last session ended."""
    with closing(conn.execute("""
        SELECT s.id, t.id, t.name, s.role, s.state, ss.generation, ss.host, ss.signed_in_at
          FROM seats AS s
          JOIN team_instances AS t ON t.id = s.team_instance_id
          LEFT JOIN seat_sessions AS ss ON ss.seat_id = s.id AND ss.ended_at IS NULL
         WHERE t.closed_at IS NULL
         ORDER BY t.name || '.' || s.role
    """)) as rows:
        return tuple(
            SeatEntry(seat_id, team_id, team, role,
                      addresses.render(addresses.Address(team=team, role=role)),
                      state == 'stood-down',
                      None if generation is None else SeatSession(generation, host, signed_in_at))
            for seat_id, team_id, team, role, state, generation, host, signed_in_at in rows
        )


def seat_list_answer(entries: tuple[SeatEntry, ...]) -> Mapping:
    return {'seats': [
        {'seat_id': seat.seat_id, 'team_instance_id': seat.team_instance_id,
         'team': seat.team, 'role': seat.role, 'address': seat.address,
         'stood_down': 'true' if seat.stood_down else 'false',
         'session': None if seat.session is None else {
             'generation': str(seat.session.generation), 'host': seat.session.host,
             'signed_in_at': str(seat.session.signed_in_at)}}
        for seat in entries
    ]}


@dataclass(frozen=True)
class UnseatEntry:
    seat_id: str
    generation: int


@dataclass(frozen=True)
class UnseatResult:
    seat_id: str
    outcome: Literal['unseated', 'not_held', 'session_changed']
    ended_at: int | None


@dataclass(frozen=True)
class _Ended(UnseatResult):
    """The writer returns the internal id only to the post-commit notifier."""
    session_id: str = field(repr=False)


def admit_principal(principal, has_instruction: bool) -> ComponentRefusal | None:
    if (not has_instruction and type(principal) is OperatorPrincipal
            and principal.surface in ('terminal', 'page')):
        return None
    return ComponentRefusal('E_API_AUTH', 'not_signed_in')


@dataclass(frozen=True)
class UnseatJob:
    files: frozenset[str]
    project_id: str
    seats: tuple[UnseatEntry, ...]
    surface: Literal['terminal', 'page']
    now_ms: int
    append: Callable[..., int] | None = field(default=None, kw_only=True)

    def run(self, conn: sqlite3.Connection) -> JobOutcome:
        from relay_engine.api_writer import JobOutcome
        from relay_engine.lifecycle_outbox import append_unseat_row

        # Check the whole request before the first write, even if a later refusal rolls back.
        for entry in self.seats:
            with closing(conn.execute("""
                SELECT 1 FROM seats AS s
                JOIN team_instances AS t ON t.id = s.team_instance_id
                WHERE s.id = ? AND t.project_id = ? AND t.closed_at IS NULL
            """, (entry.seat_id, self.project_id))) as rows:
                if rows.fetchone() is None:
                    return JobOutcome(False, ComponentRefusal('E_API_NOT_FOUND', 'seat_unknown'))

        results = tuple(self._end(conn, entry) for entry in self.seats)
        append = append_unseat_row if self.append is None else self.append
        for entry, result in zip(self.seats, results, strict=True):
            if result.outcome == 'unseated':
                append(conn, project_id=self.project_id, seat_id=entry.seat_id,
                       generation=entry.generation, surface=self.surface,
                       carrying_seat_id=None, instruction_relay_id=None, committed_at_ms=self.now_ms)
        return JobOutcome(True, results)

    def _end(self, conn: sqlite3.Connection, entry: UnseatEntry) -> UnseatResult:
        # Values above SQLite's signed integer range cannot match a stored generation.
        if entry.generation <= 2**63 - 1:
            with closing(conn.execute("""
                UPDATE seat_sessions SET ended_at = ?
                WHERE seat_id = ? AND generation = ? AND ended_at IS NULL
                RETURNING id
            """, (self.now_ms, entry.seat_id, entry.generation))) as update:
                ended = update.fetchone()
                if ended is not None:
                    return _Ended(entry.seat_id, 'unseated', self.now_ms, ended[0])
        with closing(conn.execute(
                'SELECT 1 FROM seat_sessions WHERE seat_id = ? AND ended_at IS NULL',
                (entry.seat_id,))) as rows:
            outcome = 'not_held' if rows.fetchone() is None else 'session_changed'
        return UnseatResult(entry.seat_id, outcome, None)


def unseat_answer(results: tuple[UnseatResult, ...]) -> Mapping:
    return {'results': [
        {'seat_id': result.seat_id, 'outcome': result.outcome,
         'ended_at': None if result.ended_at is None else str(result.ended_at)}
        for result in results
    ]}


class SeatService:
    def __init__(self, port: StorePort, clock: Callable[[], int], *,
                 delivery_store_id: str | None = None, dispatch_terminal=None):
        self.port = port
        self.clock = clock
        self.delivery_store_id = delivery_store_id
        self._dispatch_terminal = dispatch_terminal

    def terminal_registrations(self):
        if self._dispatch_terminal is None:
            return ()

        def unseat(principal, args):
            return self._dispatch_terminal('seat.unseat', principal, args)

        # The widest legal result has 149 UUIDs and 20-digit ended_at values.
        # 14 wrapper bytes + 149 records of 105 bytes + 148 commas.
        return (('seat_unseat', unseat, 15807),)

    def classify(self, project_id: str) -> Mapping | ComponentRefusal:
        from relay_engine.api_writer import WriterUnavailable

        try:
            routes, stops = api_platform.project_snapshot(self.port)
            projects = api_platform.service_projects(routes, stops, self.port.served_projects())
        except WriterUnavailable:
            return ComponentRefusal('E_API_UNAVAILABLE', 'runtime_not_ready')
        for project in projects:
            if project['project_id'] == project_id:
                if project['state'] == 'served':
                    return project
                return ComponentRefusal('E_API_UNAVAILABLE', 'project_not_served',
                                        {'state': project['state']})
        return ComponentRefusal('E_API_NOT_FOUND', 'project_unknown')

    def list(self, project_id: str) -> Mapping | ComponentRefusal:
        from relay_engine.api_writer import WriterUnavailable

        project = self.classify(project_id)
        if isinstance(project, ComponentRefusal):
            return project
        try:
            return seat_list_answer(self.port.read(project_id, list_seats))
        except WriterUnavailable:
            return ComponentRefusal('E_API_UNAVAILABLE', 'runtime_not_ready')

    def unseat(self, project_id: str, seats: tuple[UnseatEntry, ...], principal) -> Mapping | ComponentRefusal:
        from relay_engine.api_writer import WriterUnavailable

        refusal = admit_principal(principal, False)
        if refusal is not None:
            return refusal
        if (not seats or len({entry.seat_id for entry in seats}) != len(seats)
                or any(type(entry.generation) is not int or entry.generation < 1 for entry in seats)):
            return ComponentRefusal('E_API_PROTOCOL', 'invalid_args')
        project = self.classify(project_id)
        if isinstance(project, ComponentRefusal):
            return project
        unavailable = ComponentRefusal('E_API_UNAVAILABLE', 'runtime_not_ready')
        try:
            files = frozenset({self.port.ledger_file(project_id)})
            job = UnseatJob(files, project_id, seats, principal.surface, self.clock())
            outcome = self.port.submit(project_id, job)
        except WriterUnavailable as exc:
            if exc.reason == 'project_not_served':
                project = self.classify(project_id)
                if isinstance(project, ComponentRefusal):
                    return project
            return unavailable
        if outcome.indeterminate or outcome.fault is not None:
            return unavailable
        if not outcome.commit:
            return outcome.value if isinstance(outcome.value, ComponentRefusal) else unavailable
        if self.delivery_store_id is not None:
            from relay_engine import delivery_state

            for result in outcome.value:
                if isinstance(result, _Ended):
                    # A failed local wake cannot undo the committed session end.
                    try:
                        delivery_state.notify_session_ended(
                            self.delivery_store_id, project_id, result.session_id)
                    except Exception:
                        pass
        return unseat_answer(outcome.value)


def _unseat(args, principal, port: SeatService):
    entries = tuple(UnseatEntry(item['seat_id'], int(item['generation'])) for item in args['seats'])
    return port.unseat(args['project_id'], entries, principal)


def _list(args, _principal, port: SeatService):
    return port.list(args['project_id'])


def seats_component() -> api_compose.ApiComponent:
    ref = d.TypeRef

    def record(name, *fields):
        return d.TypeDef(name, d.Record(tuple(d.FieldDef(key, ref(kind)) for key, kind in fields)))

    types = (
        record('SeatSession', ('generation', 'UInt64'), ('host', 'SessionHost'), ('signed_in_at', 'UInt64')),
        d.TypeDef('SeatSessionOrNull', d.Nullable(ref('SeatSession'))),
        record('SeatEntry', ('seat_id', 'OpaqueId'), ('team_instance_id', 'OpaqueId'),
               ('team', 'Utf8'), ('role', 'Utf8'), ('address', 'Utf8'),
               ('stood_down', 'Flag'), ('session', 'SeatSessionOrNull')),
        d.TypeDef('SeatEntries', d.Array(ref('SeatEntry'), d.MAX_ARRAY_ITEMS)),
        record('SeatListArgs', ('project_id', 'OpaqueId')),
        record('SeatListResult', ('seats', 'SeatEntries')),
        record('UnseatEntry', ('seat_id', 'OpaqueId'), ('generation', 'UInt64')),
        d.TypeDef('UnseatEntries', d.Array(ref('UnseatEntry'), d.MAX_ARRAY_ITEMS)),
        record('SeatUnseatArgs', ('project_id', 'OpaqueId'), ('seats', 'UnseatEntries')),
        d.TypeDef('UnseatOutcome', d.LiteralSet(('unseated', 'not_held', 'session_changed'))),
        d.TypeDef('UnseatEndedAt', d.Nullable(ref('UInt64'))),
        record('UnseatResult', ('seat_id', 'OpaqueId'), ('outcome', 'UnseatOutcome'),
               ('ended_at', 'UnseatEndedAt')),
        d.TypeDef('UnseatResults', d.Array(ref('UnseatResult'), d.MAX_ARRAY_ITEMS)),
        record('SeatUnseatResult', ('results', 'UnseatResults')),
    )
    error = ref('ApiError')
    operation = d.OperationDef('seat.list', ref('SeatListArgs'), ref('SeatListResult'),
                               error, 'unsigned', 'pure_observation', 'read_repeat', 'none')
    unseat = d.OperationDef('seat.unseat', ref('SeatUnseatArgs'), ref('SeatUnseatResult'),
                            error, 'operator', 'operator_confirmed_act', 'none', 'none')
    return api_compose.ApiComponent(
        'seats', d.DefinitionGraph(types, (operation, unseat), error),
        {'seat.list': _list, 'seat.unseat': _unseat},
        lambda context: SeatService(context.port, context.clock,
                                    delivery_store_id=context.delivery_store_id,
                                    dispatch_terminal=getattr(context, 'dispatch_terminal', None)))
