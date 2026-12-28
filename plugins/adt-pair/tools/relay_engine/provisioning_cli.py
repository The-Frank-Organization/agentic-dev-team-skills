"""Terminal clients for the local provisioning operations."""
from argparse import ArgumentParser
from collections.abc import Callable, Mapping, Sequence
import os
import time

from relay_engine import api_client, jcs, lifecycle_paths, operator_terminal, store_layout, strings
from relay_engine.adt_cli import _refusal, _resolve
from relay_engine.submit import new_uuid7


def _issue_args(parser):
    parser.add_argument('seat_address')
    parser.add_argument('--skill', required=True)
    parser.add_argument('--boot', required=True, dest='boot_relay_id')
    parser.add_argument('--key')
    parser.add_argument('--session-id')
    parser.add_argument('--ready')


def _issue(args, resolver, *, operation='seat.issue'):
    key_id = new_uuid7(time.time_ns() // 1000000)
    try:
        key_path, session, ready = _resolve(args, resolver)
        key = api_client.read_key_file(key_path)
        client = api_client.ApiClient.open(api_client.read_ready_file(ready))
        try:
            resumed = client.call('session.resume', {'key_id': key.key_id,
                                  'key_secret': key.key_secret, 'session_id': session})
            if isinstance(resumed, api_client.ApiErrorValue):
                return _refusal(resumed)
            result = client.call(operation, {
                'seat_address': args.seat_address, 'skill': args.skill,
                'boot_relay_id': args.boot_relay_id, 'key_id': key_id,
            })
        finally:
            client.close()
    except (api_client.LocalRefusal, api_client.EndpointUnavailable) as error:
        strings.emit('stderr', 'adt-local-refusal', result=strings.machine_result({'local': str(error)}))
        return 1
    if isinstance(result, api_client.ApiErrorValue):
        return _refusal(result)
    strings.emit('stdout', 'reference-line', line=result['seat_address'] + ' ' + result['boot_path'])
    return 0


def run_seat_issue(argv: list[str]) -> int:
    parser = ArgumentParser(prog='adt seat issue')
    _issue_args(parser)
    return _issue(parser.parse_args(argv), None)


def run_seat_replace(argv: list[str]) -> int:
    parser = ArgumentParser(prog='adt seat replace')
    _issue_args(parser)
    return _issue(parser.parse_args(argv), None, operation='seat.replace')


def _claim_args(parser):
    parser.add_argument('role')
    parser.add_argument('--project', required=True)
    parser.add_argument('--team', required=True)
    parser.add_argument('--parent')
    parser.add_argument('--new-team', action='store_true')
    parser.add_argument('--ready')


def _claim(args, resolver, parser):
    if args.new_team and args.parent is None:
        parser.error('--new-team requires --parent')
    ready = args.ready if args.ready is not None else os.environ.get('ADT_READY_FILE')
    if ready is None and resolver is not None:
        window = resolver()
        if window is not None:
            ready = window.ready_path
    if ready is None:
        ready = lifecycle_paths.running_ready_path()
    request = {'role': args.role, 'project': args.project, 'team': args.team,
               'key_id': new_uuid7(time.time_ns() // 1000000)}
    if args.parent is not None:
        request['parent'] = args.parent
    if args.new_team:
        request['only'] = 'new_team'
    try:
        client = api_client.ApiClient.open(api_client.read_ready_file(ready))
        try:
            result = client.call('seat.claim', request)
        finally:
            client.close()
    except (api_client.LocalRefusal, api_client.EndpointUnavailable) as error:
        strings.emit('stderr', 'adt-local-refusal', result=strings.machine_result({'local': str(error)}))
        return 1
    if isinstance(result, api_client.ApiErrorValue):
        return _refusal(result)
    strings.emit('stdout', 'reference-line', line=result['seat_address'] + ' ' + result['key_path'])
    return 0


def run_seat_claim(argv: list[str]) -> int:
    parser = ArgumentParser(prog='adt seat claim')
    _claim_args(parser)
    return _claim(parser.parse_args(argv), None, parser)


def _replace_top(args, confirm):
    def local_refusal(reason):
        strings.emit('stderr', 'adt-local-refusal', result=strings.machine_result({'local': reason}))
        return 1

    if confirm is None:
        return local_refusal('operator_check_unavailable')
    request = {'seat_address': args.seat_address, 'key_id': new_uuid7(time.time_ns() // 1000000)}
    ready = args.ready if args.ready is not None else os.environ.get('ADT_READY_FILE')
    try:
        if ready is None:
            ready = lifecycle_paths.running_ready_path()
        client = api_client.ApiClient.open(api_client.read_ready_file(ready))
        try:
            result = confirm(client, 'seat_replace_top', request,
                             act_line='Replace the top-seat key for ' + args.seat_address)
        finally:
            client.close()
    except (api_client.LocalRefusal, api_client.EndpointUnavailable) as error:
        return local_refusal(str(error))
    except operator_terminal.ActNotSent:
        return local_refusal('operator_check_not_sent')
    except operator_terminal.ActAnswerLost:
        return local_refusal('operator_check_answer_lost')
    if isinstance(result, api_client.ApiErrorValue):
        return _refusal(result)
    if (not isinstance(result, Mapping) or set(result) != {'seat_address', 'key_path'}
            or not all(type(value) is str for value in result.values())):
        return local_refusal('operator_check_invalid_answer')
    strings.emit('stdout', 'reference-line', line=result['seat_address'] + ' ' + result['key_path'])
    return 0


def _replace_top_args(parser):
    parser.add_argument('seat_address')
    parser.add_argument('--ready')


def run_seat_replace_top(argv: list[str], *, confirm=None) -> int:
    parser = ArgumentParser(prog='adt seat replace-top')
    _replace_top_args(parser)
    return _replace_top(parser.parse_args(argv), confirm)


def _unseat_output(line):
    strings.emit('stdout', 'reference-line', line=strings.terminal_field(line))


def _unseat_down(out):
    out('I could not reach the engine. Nothing changed.')
    out('Run adt engine status, then run this command again.')
    return 1


def _unseat_uncertain(out, reason=None):
    out('The engine did not confirm which agents were unseated.')
    if reason is not None:
        out(f'Reason: {reason.rstrip(".")}.')
    out('Run this command again to see which agents are still signed in. It asks before it unseats anyone.')
    return 1


def _unseat_refused(error, project, out):
    kind = error.cause['kind']
    if kind == 'project_not_served' and error.cause.get('state') == 'stopped':
        out(f'Project {project} is stopped. Nothing changed.')
        out(f'Run adt engine start --project {project}, then run this again.')
    elif kind == 'project_not_served':
        out(f'The engine does not yet serve project {project}. Nothing changed.')
        out('Check adt engine status, then run this again.')
    else:
        out(f'Not unseated: the engine refused the request ({kind}). Nothing changed.')
        out('Check adt engine status and run this command again.')
    return 1


def _unseat_result(selected, result, out):
    rows = result.get('results') if isinstance(result, Mapping) else None
    # A missing or inconsistent reply cannot establish which sessions ended.
    if (not isinstance(rows, list) or len(rows) != len(selected)
            or any(not isinstance(row, Mapping) or row.get('seat_id') != seat['seat_id']
                   or row.get('outcome') not in ('unseated', 'not_held', 'session_changed')
                   for seat, row in zip(selected, rows))):
        return _unseat_uncertain(out)
    outcomes = [(seat['address'], row['outcome']) for seat, row in zip(selected, rows)]
    ended = [name for name, status in outcomes if status == 'unseated']
    if ended:
        names = ended[0] if len(ended) == 1 else ', '.join(ended[:-1]) + ' and ' + ended[-1]
        out(f'Unseated {names}.')
        if len(ended) == 1:
            out('Its window can no longer send relays, commit or merge as that agent, until it signs in again.')
            out('Its seat keeps its key and its go-aheads, which pass to the next window that signs in.')
        else:
            out('Their windows can no longer send relays, commit or merge as those agents, until each signs in again.')
            out('Their seats keep their keys and their go-aheads, which pass to the next window that signs in.')
        out("To seat a new window: run adt connect there with the seat's key.")
    else:
        out('No agent was unseated.')
    for name, status in outcomes:
        if status == 'not_held':
            out(f'{name} is no longer signed in; nothing to unseat.')
        elif status == 'session_changed':
            out(f'The signed-in session for {name} changed. This command did not unseat it.')
            out('Run this command again to review the current session.')
    return 0


def _unseat_time(text):
    from datetime import datetime

    try:
        when = datetime.fromtimestamp(int(text) // 1000)
    except (OverflowError, OSError, ValueError):
        return f'{text} ms since the Unix epoch'
    return when.strftime('%H:%M today' if when.date() == datetime.now().date() else '%H:%M on %Y-%m-%d')


def _unseat_selection(project, addresses, client, confirm, out):
    status = client.call('engine.status', {})
    if isinstance(status, api_client.ApiErrorValue):
        return _unseat_refused(status, project, out)
    projects = {item['name']: item['project_id'] for item in status['projects']}
    if project not in projects:
        out(f'No project named {project} in this store. Nothing changed.')
        out('Projects in this store: ' + ', '.join(projects) if projects else 'Add a project first.')
        return 1
    project_id = projects[project]
    listing = client.call('seat.list', {'project_id': project_id})
    if isinstance(listing, api_client.ApiErrorValue):
        return _unseat_refused(listing, project, out)
    seats = {seat['address']: seat for seat in listing['seats']}
    for name in addresses:
        if name not in seats:
            out(f'No agent {name} in project {project}. Nothing changed.')
            out('Agents in this project: ' + ', '.join(seats) if seats else 'Add an agent first.')
            return 1
    selected = []
    for name in addresses:
        if seats[name]['session'] is None:
            out(f'{name} is not signed in, so there is nothing to unseat.')
        else:
            selected.append(seats[name])
    if not selected:
        out('Nothing changed.')
        return 0

    entries = [dict(seat_id=s['seat_id'], generation=s['session']['generation']) for s in selected]
    request = dict(project_id=project_id, seats=entries)
    if len(jcs.jcs_encode(request)) > 10240:
        # An empty list has no commas. For k entries add k - 1 separators.
        width = max(len(jcs.jcs_encode(entry)) for entry in entries)
        empty = len(jcs.jcs_encode(dict(project_id=project_id, seats=[])))
        limit = (10240 - empty + 1) // (width + 1)
        out(f'These {len(entries)} agents do not fit in one confirmation.')
        out('Nothing changed.')
        out(f'Unseat them in groups of at most {limit}.')
        return 1

    out(f'Agents to unseat in project {project}:')
    hosts = {'claude-code': 'Claude Code', 'codex': 'Codex', 'frank': 'Frank'}
    pad = max(len(s['address']) for s in selected)
    for seat in selected:
        session = seat['session']
        when = _unseat_time(session['signed_in_at'])
        host = hosts.get(session['host'], 'another program')
        out(f"  {seat['address']:<{pad}}   signed in at {when}, from {host}")
    who = selected[0]['address'] if len(selected) == 1 else f'{len(selected)} agents'
    line = f'Unseat {who} in project {project} ({project_id}) in store {store_layout.production_root()}'
    try:
        result = confirm('seat_unseat', request, line)
    except operator_terminal.ActNotSent as error:
        if error.line is None:
            out('Not unseated: you cancelled. Nothing changed.')
            return 130
        if isinstance(error.__cause__, (api_client.LocalRefusal, api_client.EndpointUnavailable)):
            return _unseat_down(out)
        if isinstance(error.__cause__, operator_terminal.OperatorCheckRefused):
            out(f'Not unseated: {error.line.rstrip(".")}. Nothing changed.')
            out('Check the operator settings and run this command again.')
            return 1
        out(f'The engine did not start the confirmation ({error.line}). Nothing changed.')
        out('Wait two minutes, then run this command again.')
        out('If it fails again, run adt engine status.')
        return 1
    except operator_terminal.ActAnswerLost as error:
        return _unseat_uncertain(out, error.line)
    if isinstance(result, api_client.ApiErrorValue):
        if result.cause['kind'] in ('runtime_not_ready', 'handler_fault'):
            return _unseat_uncertain(out)
        return _unseat_refused(result, project, out)
    return _unseat_result(selected, result, out)


def _repeated_address(addresses, out):
    seen = set()
    for address in addresses:
        if address in seen:
            out(f'{address} is named twice. Nothing changed. Name each agent once.')
            return True
        seen.add(address)
    return False


def run_unseat(project: str, addresses: Sequence[str], *, client,
               confirm: Callable[[str, Mapping, str], Mapping | api_client.ApiErrorValue],
               out: Callable[[str], None]) -> int:
    if _repeated_address(addresses, out):
        return 2
    try:
        return _unseat_selection(project, addresses, client, confirm, out)
    except (api_client.LocalRefusal, api_client.EndpointUnavailable):
        return _unseat_down(out)


def _unseat(args, confirm):
    if _repeated_address(args.seat, _unseat_output):
        return 2
    if confirm is None:
        _unseat_output('The operator check is unavailable. Nothing changed. Run adt operator install-check.')
        return 1
    target = lifecycle_paths.console_target(str(store_layout.production_root()), keep_client=True)
    if isinstance(target, lifecycle_paths.ConsoleTargetUnavailable):
        return _unseat_down(_unseat_output)
    client = target.client
    try:
        def checked(purpose, request, line):
            return confirm(client, purpose, request, act_line=line)

        return run_unseat(args.project, args.seat, client=client, confirm=checked, out=_unseat_output)
    finally:
        client.close()


def add_commands(subparsers, *, resolver=None, confirm=None):
    claim = subparsers.add_parser('claim')
    _claim_args(claim)
    claim.set_defaults(handler=lambda args: _claim(args, resolver, claim))
    issue = subparsers.add_parser('issue')
    _issue_args(issue)
    issue.set_defaults(handler=lambda args: _issue(args, resolver))
    replace = subparsers.add_parser('replace')
    _issue_args(replace)
    replace.set_defaults(handler=lambda args: _issue(args, resolver, operation='seat.replace'))
    replace_top = subparsers.add_parser('replace-top')
    _replace_top_args(replace_top)
    replace_top.set_defaults(handler=lambda args: _replace_top(args, confirm))
    unseat = subparsers.add_parser('unseat')
    unseat.add_argument('--project', required=True)
    unseat.add_argument('--seat', action='append', required=True)
    unseat.set_defaults(handler=lambda args: _unseat(args, confirm))
