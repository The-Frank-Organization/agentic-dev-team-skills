"""Generator-safe Platform component assembly with deferred runtime services."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, replace
from functools import partial
import os
import re
from typing import TYPE_CHECKING

from relay_engine import api_compose, api_definitions, api_delivery, api_protocol
from relay_engine import api_lifecycle, api_provisioning, api_registry, api_relay_reads, api_settings, errors

if TYPE_CHECKING:
    from relay_engine.api_settings_service import SettingsPort


@dataclass(frozen=True)
class PlatformPort:
    sessions: api_protocol.SessionPort
    submit: api_protocol.SubmitPort
    reads: api_relay_reads.RelayReadsPort
    settings: SettingsPort
    delivery: api_delivery.DeliveryService
    provisioning: api_provisioning.ProvisioningPort
    open_at: Callable[[str], str] | None = None
    lifecycle: api_lifecycle.LifecycleService | None = None

    def terminal_registrations(self):
        def replace_top(principal, args):
            return self.provisioning.replace_top(args, principal)

        provisioning = (('seat_replace_top', replace_top, 65536),)
        if self.lifecycle is None:
            return provisioning
        answer = partial(_answer_no, self.lifecycle.store)
        return provisioning + self.lifecycle.terminal_registrations() + (('answer_5d', answer, 65536),)


def _resolve_definitions():
    d = api_definitions
    ref = d.TypeRef
    entry = d.Record((
        d.FieldDef('number', ref('UInt64')),
        *(d.FieldDef(key, ref('EngineStatusText'), optional=True)
          for key in ('kind', 'subject', 'runtime_instance_id', 'cause')),
        d.FieldDef('transaction', ref('UInt64'), optional=True),
    ))
    types = [d.TypeDef('ReservationEntry', entry),
             d.TypeDef('ReservationEntries', d.Array(ref('ReservationEntry'), 1000))]
    arms = []
    for kind, fields in (
            ('question', (('raise_id', 'UInt64'), ('chain_id', 'OpaqueId'),
                          ('minted_at', 'UInt64'), ('entries', 'ReservationEntries'))),
            ('mismatch', ()), ('none', ()), ('not_held', ()),
            ('unreadable', (('cause', 'EngineStatusText'),))):
        name = 'Reservation' + kind.title().replace('_', '')
        types.append(d.TypeDef(name + 'Kind', d.LiteralSet((kind,))))
        types.append(d.TypeDef(name, d.Record((d.FieldDef('kind', ref(name + 'Kind')),
                                              *(d.FieldDef(k, ref(v)) for k, v in fields)))))
        arms.append(ref(name))
    types.append(d.TypeDef('ReservationRead', d.TaggedUnion('kind', tuple(arms))))
    operation = d.OperationDef('store.resolve-question', ref('EngineProjectArgs'),
                               ref('ReservationRead'), ref('ApiError'), 'unsigned',
                               'pure_observation', 'read_repeat', 'none')
    return tuple(types), operation


def _resolve_question(args, _principal, port):
    from relay_engine import store_resolve
    from relay_engine.api_writer import WriterUnavailable

    try:
        question = store_resolve.question(port.lifecycle.store, args['project_id'])
    except WriterUnavailable as error:
        if error.reason == 'project_not_reservation_held':
            return {'kind': 'not_held'}
        return {'kind': 'unreadable', 'cause': error.reason}
    except Exception as error:
        return {'kind': 'unreadable', 'cause': type(error).__name__}
    if question is None:
        return {'kind': 'none'}
    if isinstance(question, store_resolve.MismatchResult):
        return {'kind': 'mismatch'}
    entries = [{key: str(value) if key in ('number', 'transaction') else value
                for key, value in entry.items()} for entry in question.entries]
    return dict(kind='question', raise_id=str(question.raise_id), chain_id=question.chain_id,
                minted_at=str(question.minted_at_ms), entries=entries)


def _answer_no(writer, principal, args):
    import time
    from relay_engine import store_items, store_resolve, store_steps, submit
    from relay_engine.api_principals import OperatorPrincipal
    from relay_engine.api_writer import DeclaredJob, JobOutcome, WriterUnavailable

    if type(principal) is not OperatorPrincipal or principal.surface != 'terminal':
        return api_protocol.ComponentRefusal('E_API_AUTH', 'not_signed_in')
    if (args.keys() != {'project_id', 'raise_id', 'chain_id'}
            or not all(isinstance(v, str) and v and len(v) <= 256 and '\x00' not in v
                       for v in args.values())
            or not re.fullmatch('[1-9][0-9]{0,18}', args['raise_id'])):
        return api_protocol.ComponentRefusal('E_API_PROTOCOL', 'invalid_args')

    project = args['project_id']
    now = time.time_ns() // 1_000_000
    subject = submit.new_uuid7(now)

    def start(conns):
        fields = dict(command='resolve-reservation', scope='project <project>',
                      started_at=now, outcome='passed', principal=principal.surface)
        row = store_items.write_raise(conns['catalogue'], kind='restore_command_started',
                                      subject=subject, project_id=project, fields=fields, at_ms=now)
        return JobOutcome(True, row)

    # Keep the checked start even if the ledger refuses this particular No.
    outcome = writer.submit_declared(DeclaredJob(store_steps.Declared('written', {}), start))
    if not outcome.commit or outcome.indeterminate or outcome.fault:
        return api_protocol.ComponentRefusal('E_API_INTERNAL', 'handler_fault')
    try:
        answer = store_resolve.answer_no(writer, project, int(args['raise_id']), at_ms=now)
    except WriterUnavailable as error:
        if error.reason == 'project_not_reservation_held':
            return {'kind': 'not_held'}
        return {'kind': 'error', 'cause': error.reason}
    return dict(kind=answer.kind, voided=answer.voided, unread=list(answer.unread))


@dataclass(frozen=True)
class PlatformBuild:
    registry: api_registry.FrozenApiRegistry
    composition: api_compose.Composition


def _console_open_at(args, _principal, port: PlatformPort):
    if port.open_at is not None:
        try:
            return {'path': port.open_at(args['item_id'])}
        except (OSError, ValueError):
            pass
    return api_protocol.ComponentRefusal('E_API_UNAVAILABLE', 'runtime_not_ready')


def stop_time_text(stored: str) -> str:
    if re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\+00:00', stored):
        return stored[:-6] + 'Z'
    return stored


def service_projects(routes, stops, served, holds) -> list:
    """Project the authoritative routes without changing their order."""
    stopped = {row.project_id: row.stopped_at for row in stops if row.scope == 'project'}
    projects = []
    for route in routes:
        if route.state != 'active':
            continue
        project = route.project_id
        row = {'project_id': project, 'name': route.name, 'state': 'not_served_yet', 'stopped_since': None}
        if project in stopped:
            row.update(state='stopped', stopped_since=stop_time_text(stopped[project]))
        elif project in served:
            row['state'] = 'served'
        elif project in holds:
            hold = holds[project]
            row.update(state='held', hold={'kind': hold.kind, 'cause': hold.cause})
        projects.append(row)
    return projects


def project_snapshot(store):
    from relay_engine import store_layout, store_steps

    def snapshot(conns):
        db = conns['catalogue']
        return store_layout.project_routes(db), store_layout.open_stops(db)

    return store.read_declared(store_steps.Declared('read', {}), snapshot)


def _engine_status(_args, _principal, port: PlatformPort):
    from relay_engine import lifecycle_state, supervision
    from relay_engine.api_writer import WriterUnavailable

    store = port.lifecycle.store
    try:
        routes, stops = project_snapshot(store)
        projects = service_projects(routes, stops, *store.project_view())
        view = supervision.view_for(store.store_id())
    except WriterUnavailable:
        return api_protocol.ComponentRefusal('E_API_UNAVAILABLE', 'runtime_not_ready')
    observation = lifecycle_state.EngineState(
        state='running', build_id=None, pid=os.getpid(), store_state='serving',
        held_causes=(), stopped_since=None, holder=None, projects=(), lines=(),
        workers=() if view is None else tuple(asdict(worker) for worker in view.status().workers),
        stopped_by=None, mode='normal', normal_ready_path=None, down_reason=None,
        restore_observation=lifecycle_state.RestoreNotChecked())
    answer = lifecycle_state.state_json(observation)
    answer['projects'] = projects
    return answer


def platform_handlers(*, include_open_at: bool = False, include_lifecycle: bool = False) -> Mapping[str, Callable]:
    handlers = {'console.open-at': _console_open_at} if include_open_at else {}
    for additions in (api_protocol.discovery_handlers(), api_protocol.session_handlers(),
                      api_protocol.submit_handlers(), api_relay_reads.reads_handlers(),
                      api_settings.settings_handlers(), api_delivery.delivery_handlers(),
                      api_provisioning.provisioning_handlers()):
        if handlers.keys() & additions.keys():
            raise ValueError('overlapping_handler')
        handlers.update(additions)
    if include_lifecycle:
        handlers.update(api_lifecycle.page_handlers())
        handlers['engine.status'] = _engine_status
        handlers["store.resolve-question"] = _resolve_question
    return handlers


def _platform_port(context, *, include_lifecycle):
    from relay_engine import api_provisioning_service, api_relay_reads_service
    from relay_engine import api_sessions, api_settings_service, api_submit
    return PlatformPort(api_sessions.SessionService(context.port, context.clock,
                        delivery_store_id=context.delivery_store_id),
        api_submit.SubmitService(context),
        api_relay_reads_service.RelayReadsService(context),
        api_settings_service.SettingsService(context),
        api_delivery.DeliveryService(context.port, context.clock, context.delivery_store_id),
        api_provisioning_service.ProvisioningService(context),
        lifecycle=(api_lifecycle.LifecycleService(context.port, getattr(context, 'arm_lifecycle_stop', None))
                   if include_lifecycle else None))


def platform_component(*, include_open_at: bool = False, include_lifecycle: bool = False) -> api_compose.ApiComponent:
    base = api_definitions.platform_definitions(include_open_at=include_open_at)
    reads = api_relay_reads.reads_definitions()
    settings = api_settings.settings_definitions()
    provisioning = api_provisioning.provisioning_definitions()
    definitions = replace(base, types=base.types + reads.types + settings.types + provisioning.types,
                          operations=base.operations + reads.operations + settings.operations
                          + provisioning.operations)
    if include_lifecycle:
        lifecycle = api_definitions.lifecycle_definitions()
        definitions = replace(definitions, types=definitions.types + lifecycle.types,
                              operations=definitions.operations + lifecycle.operations)
        resolve_types, resolve_op = _resolve_definitions()
        definitions = replace(definitions, types=definitions.types + resolve_types,
                              operations=definitions.operations + (resolve_op,))
    return api_compose.ApiComponent('platform', definitions,
                                    platform_handlers(include_open_at=include_open_at,
                                                      include_lifecycle=include_lifecycle),
                                    partial(_platform_port, include_lifecycle=include_lifecycle))


def platform_components() -> tuple[api_compose.ApiComponent, ...]:
    from relay_engine.api_act import act_component
    from relay_engine.api_authority import authority_component
    from relay_engine.api_checkout import checkout_component
    from relay_engine.api_seats import seats_component
    from relay_engine.api_terminal import terminal_component
    from relay_engine.operator_queue.component import queue_component

    return (platform_component(include_open_at=True, include_lifecycle=True), queue_component(),
            authority_component(), terminal_component(), act_component(), checkout_component(), seats_component())


def build_platform() -> PlatformBuild:
    composition = api_compose.compose_components(platform_components())
    registry = api_registry.compile_registry(composition.definitions, composition.handlers,
                                             (errors.api_error_catalog(),))
    return PlatformBuild(registry, composition)
