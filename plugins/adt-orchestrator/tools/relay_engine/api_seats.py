"""Unsigned project seat reads for the Platform API."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import closing
from dataclasses import dataclass
from typing import TYPE_CHECKING

from relay_engine import addresses, api_compose, api_definitions as d, api_platform
from relay_engine.api_protocol import ComponentRefusal

if TYPE_CHECKING:
    import sqlite3

    from relay_engine.api_writer import StorePort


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


class SeatService:
    def __init__(self, port: StorePort, clock: Callable[[], int]):
        self.port = port
        self.clock = clock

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
    )
    error = ref('ApiError')
    operation = d.OperationDef('seat.list', ref('SeatListArgs'), ref('SeatListResult'),
                               error, 'unsigned', 'pure_observation', 'read_repeat', 'none')
    return api_compose.ApiComponent('seats', d.DefinitionGraph(types, (operation,), error),
                                    {'seat.list': _list}, lambda context: SeatService(context.port, context.clock))
