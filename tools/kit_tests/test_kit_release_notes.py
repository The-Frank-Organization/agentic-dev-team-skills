"""Keep the Unreleased notes and their source evidence together."""

import ast
import json
from pathlib import Path
import re
import unittest

from adapters import hooks_cli
from relay_engine import api_checkout, api_client, api_wire, guardrail, store_steps, strings, version


ROOT = Path(__file__).resolve().parents[2]
TOOLS = ROOT / 'tools'
ENGINE = TOOLS / 'relay_engine'
ADAPTERS = TOOLS / 'adapters'

# Approved operator text, numbered as in K16. Compare prose independently of Markdown wrapping.
NOTES = {
    1: ('v3 ships without the 2.9 relay linter script. Use `tools/relay lint` to check a relay. Use '
         '`adt lint` for draft checks only.'),
    2: ("Push protection covers only the literal ref `refs/heads/main`, not a repository's default "
         'branch by another name or other release branches, until the full release.'),
    3: ('The engine refuses a v3 ledger whose schema version or table definitions differ from this '
         "release's, and reports `E-SCHEMA-MISMATCH`. It leaves that ledger unchanged. This alpha cannot "
         'upgrade it in place. Keep the old ledger and start with a new, empty ledger.'),
    4: ('A 2.9.7 root that the migration moved carries a marker that names kit 3.0.0, which means the '
         'v3 line, this alpha included.'),
    5: ('If `adt engine run` reports an interrupted first start and no active project, remove only the '
         'new Store folder it names. Run `adt engine run --initialize` again with a new project ID. '
         'Recovery of an isolated Store, and of an interrupted first start in place, comes with the full '
         'release.'),
    6: ('No production path records a landing report in the alpha, so a landing slip stays live after '
         "its landing. It can allow only its holder's landing of the same PR at the same head and "
         'target, which the host refuses once the PR has landed, and the alarm for a target that changed '
         'between the check and the landing is not raised.'),
    7: ('When the list of allows is too large for the terminal, `adt console allows` and `adt console '
         'revoke ID` print «There are too many allows to list in the terminal. Use the Allowed always '
         'section of the page.» and exit 1.'),
    8: ('If a damaged ledger in a project the engine serves prevents the read, the page cannot list the '
         'allows.'),
    9: ("The operator page's three files are read once when the service starts, so a changed page file "
         'is served only after the service restarts. A page file changed between the start snapshot and '
         "the build fingerprint's own read in the same start is not detected."),
    10: ('`adt hooks remove` also prints «the engine is not running, so I cannot tell whether this '
         'checkout is registered; start it, then run this again» when a running engine refused the read.'),
    11: ('`adt hooks status` reports one checkout, the current one or the one `--checkout PATH` names. '
         'No command lists every checkout in the alpha. When it cannot read the registration, it prints '
         '`registration unknown` and exits 0.'),
    12: ("`adt connect`'s count is exact for local relays; while a local relay waits, relays from other "
         'projects are not counted, and the doorbell and `adt connect --list` still show them.'),
    13: ('When the engine refuses the acknowledgement of a relay that `adt connect --list` printed, it '
         'offers that relay again ahead of newer ones, so the list can print it again: at most once for '
         'each other relay that the same list settles.'),
    14: ('If every relay on one page of `adt connect --list` has its acknowledgement refused, the list '
         'stops on that page, before the newer relays behind it; the doorbell still offers those relays, '
         'and a later `adt connect --list` shows them once the refusals clear.'),
    15: ('When the approval seal cannot record after a change is saved, v3 holds that project until the '
         'operator stops and starts the engine.'),
    16: ('When the encoded result of a terminal register or unregister exceeds 65,536 bytes, the engine '
         'returns `handler_fault`. The terminal says it cannot confirm whether every step finished. '
         'Follow the instructions for that command.'),
    17: ('If the full encoded reply to a checkout action on the page exceeds 16 MiB, the engine returns '
         '`handler_fault`.'),
    18: ('3.0 has no way to install the advice key: configure stays fail-closed and the advice switches '
         'stay off.'),
    19: ('3.0 delivers no relay between computers: a cross-project relay reaches only projects in this '
         "computer's store, and one to a project the store lacks is refused as an unknown project."),
    20: ('You can revoke an allow in the Allowed always section of the console page or in the terminal.'),
    21: ('Kit 3.0 is a large change, not a patch. The README\'s "Migrating existing installs" section '
         'lists its migration steps.'),
    22: ('On a Codex fork without the `monitor` tool, a connected window can receive a reminder when the '
         'doorbell is absent. The Stop hook gives this reminder once per absence. The agent makes no '
         'monitor call. Setting `ADT_CODEX_FORK=0` suppresses all output from this Stop hook.'),
    23: ("If a doorbell's acknowledgement reply is lost and another holder takes the relay, the doorbell "
         'does not ring that relay again. The doorbell prints the overflow line with `adt connect '
         '--list`. While another holder has the relay, the list cannot show it.'),
    24: ('`adt lint` checks the spelling of each REF, but it does not check that the file a REF names '
         'exists. So exit 0 from `adt lint` does not mean the engine accepts the relay. For example, if '
         'one REF names a missing file and a later REF is misspelt, `adt lint` reports only the '
         'spelling, and submit refuses the missing file first.'),
    25: ('The relay index marker keeps its 2.9 name, `<!-- relay-lint: monotonic-from ... -->`, in 3.0, '
         "and the relay engine's index check still reads it."),
    26: ('If v3 cannot confirm the result of your answer to a store reservation, stop and start the '
         'engine. Then run `adt store resolve-reservation` for that project again.'),
    27: ("If the engine stops between publishing a new seat's key folder and recording the seat, that "
         'folder stays under a seat id that was never recorded. Running the command again is safe, '
         'because it makes new ids.'),
    28: ('After an upgrade that adds a terminal act, run `adt operator install-check` again. If the '
         'installed check rejects the new act as unknown, the terminal reports «The installed check does '
         'not know this act. Run adt operator install-check again.»'),
    29: ('If a relay to another project is held, the sender may have to wait for the next check to get '
         'the notice. The engine schedules this check every 60 seconds.'),
    30: ("If a sign-in replaces a seat's session and the old session's connection "
         'then claims a relay that the new session holds, the seat can be offered that relay a second time.'),
    31: ('If the engine marks the store idle but its owner does not receive the new restart receipt, the next `adt engine run` refuses to start. '
         'With a valid previous receipt, the production command reports `incumbent-changed`. '
         'This release cannot recover the store from that state. '
         'Run `adt engine status` to check the engine state. '
         'Do not delete files under the store.'),
    32: ('If an engine stops but its start record remains active, `adt engine run` can now clear that record and serve the store. '
         'A catalogue read during shutdown can leave the record active even after a requested stop. '
         'After `adt engine stop`, the store stays stopped until `adt engine start`. '
         '`adt engine run` refuses recovery if the previous engine is still running or cannot be confirmed stopped. '
         'After a crash, `adt engine run` can recover the store if the start record identifies the built-in notifier used with `--bridge-port`. '
         'It still refuses recovery if the record shows a supplied notifier or does not identify the notifier type. '
         "It also refuses if store creation left the start record, or if the stopped engine's live record cannot be verified. "
         'It also refuses if a store database is busy, fails its integrity check, or still has a leftover file. '
         'For these recovery failures, the message names the cause and ends with the `adt engine status` command for that store.'),
    33: ('In a Codex seat, text typed into a running shell or interpreter through `write_stdin` gets no `PreToolUse` check. '
         "Installed Git hooks still check a marked caller's commits and pushes to a protected branch when Git runs them. "
         'See [Authority hooks and their limits](tools/adapters/README.md#authority-hooks-and-their-limits).'),
}
LIMITS = (1, 25, 24, *range(2, 20), 22, 23, 26, 27, 28, 29, 30, 31, 33)
PAGE_START = 'To use the operator page, add `--bridge-port PORT` to the `adt engine run` command, with an unused local port number for `PORT`.'
PAGE_OPEN = 'Run `adt console open` to open the operator page for a serving store.'
FIRST = 'The README documents the alpha migration commands and their refusals, and defers whole-store restore.'


def read(path):
    return path.read_text(encoding='utf-8')


def parse_notes(text):
    draft = text.split('## [Unreleased]\n', 1)[1].split('\n## ', 1)[0]
    lead, *sections = draft.split('\n### ')
    bullets = {}
    for section in sections:
        heading, body = section.split('\n', 1)
        bullets[heading] = [' '.join(line.strip() for line in item.strip().splitlines())
                            for item in re.split(r'^- ', body, flags=re.M)[1:]]
    return ' '.join(draft.split()), ' '.join(lead.split()), bullets


def production_sources():
    for path in TOOLS.rglob('*'):
        parts = path.relative_to(TOOLS).parts[:-1]
        if any(p == 'tests' or p.endswith('_tests') or p == '__pycache__' for p in parts):
            continue
        if path.suffix == '.py':
            yield path, read(path)
        elif not path.suffix and path.is_file():
            with path.open('rb') as stream:
                if stream.read(2) == b'#!':
                    yield path, read(path)


def caller_hits(path, source):
    """Track imported landing functions separately from unrelated local names."""
    if not Path(path).suffix and not re.match(r'^#!.*python', source):
        return
    if not any(word in source for word in ('merged', 'pr_closed', 'seal_cleared', 'wake')):
        return
    tree = ast.parse(source, filename=str(path))
    modules, functions = set(), set()
    landing = {'merged', 'pr_closed'}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split('.')[-1] == 'merges':
                    modules.add(alias.asname or alias.name)
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name == 'merges':
                    modules.add(alias.asname or alias.name)
                if (node.module or '').split('.')[-1] == 'merges' and alias.name in landing:
                    functions.add(alias.asname or alias.name)
    for node in ast.walk(tree):
        if not isinstance(getattr(node, 'ctx', None), ast.Load):
            continue
        if isinstance(node, ast.Name) and node.id in functions:
            yield str(path), node.lineno, node.id
        if isinstance(node, ast.Attribute):
            if node.attr in ('seal_cleared', 'wake') or (
                    node.attr in landing and ast.unparse(node.value) in modules):
                yield str(path), node.lineno, node.attr


class ReleaseNotes(unittest.TestCase):
    def check_line(self, parsed, number):
        draft, lead, bullets = parsed
        expected = NOTES[number]
        self.assertEqual(draft.count(expected), 1, f'L{number}')
        if number == 21:
            self.assertEqual(lead, expected)
        elif number == 20:
            self.assertIn(expected, bullets['Added'])
        elif number == 32:
            self.assertEqual(bullets['Added'][-2:], [NOTES[20], expected])
        else:
            limits = bullets['Known limitations']
            self.assertEqual(limits[0], FIRST)
            self.assertEqual(limits[1 + LIMITS.index(number)], expected)

    def test_unreleased(self):
        parsed = parse_notes(read(ROOT / 'CHANGELOG.md'))
        for number in NOTES:
            with self.subTest(line=number):
                self.check_line(parsed, number)

    def check_page_start(self, text):
        lines = text.splitlines()
        self.assertEqual(lines.count(PAGE_START), 1)
        start = lines.index(PAGE_START)
        self.assertEqual(lines[start:start + 2], [PAGE_START, PAGE_OPEN])

    def test_page_start(self):
        self.check_page_start(read(ROOT / 'README.md'))

    def check_quotes(self, notes):
        adt = ast.parse(read(TOOLS / 'adt'))
        allows, = [node.value.value for node in adt.body if isinstance(node, ast.Assign)
                   and any(getattr(t, 'id', None) == '_ALLOWS_TOO_LARGE' for t in node.targets)]
        message, = [node.args[1].value for node in ast.walk(adt) if isinstance(node, ast.Call)
                    and getattr(node.func, 'id', None) == 'OperatorCheckRefused'
                    and len(node.args) == 2 and getattr(node.args[0], 'value', None) == 'prove_failed']
        for number, value in ((7, allows), (10, hooks_cli._NO_ROUTE_ANSWER), (28, message)):
            self.assertEqual(re.findall('«([^»]+)»', notes[number]), [value])
        remedy = strings.INVENTORY['engine-cut-first-birth-remedy']
        for fragment in ('Remove only the new Store folder', 'again with a new project ID'):
            self.assertIn(fragment, remedy)

    def test_quotes(self):
        self.check_quotes(NOTES)

    def check_callers(self, sources):
        hits = [hit for path, source in sources for hit in caller_hits(path, source)]
        self.assertEqual(hits, [])

    def test_production_callers(self):
        self.check_callers(production_sources())

    def check_result_limit(self, source):
        value, = [ast.literal_eval(node.value) for node in ast.parse(source).body
                  if isinstance(node, ast.Assign) and any(
                      getattr(t, 'id', None) == '_MAX_RESULT_BYTES' for t in node.targets)]
        self.assertEqual(value, 65536)

    def test_constants(self):
        self.assertEqual(guardrail.table()['protected_refs'], ['refs/heads/main'])
        self.assertEqual(json.loads(store_steps.MARKER_DAEMON_JSON)['identity']['kit'], '3.0.0')
        self.assertEqual(version.KIT_VERSION, '3.0.0-alpha.1')
        self.assertIn(api_client.LocalRefusal, hooks_cli._ROUTE_FAILURES)
        self.assertEqual(api_checkout._MAX_RESULT_BYTES, 65536)
        self.check_result_limit(read(ENGINE / 'api_checkout.py'))
        self.assertEqual(api_wire.MAX_API_FRAME, 16777216)

    def check_owner_rendering(self, source):
        self.assertIn('The selected Store could not be served ({reason}).', source)
        self.assertNotRegex(source, r"""['"]incumbent-changed['"]\s*:""")

    def check_recovery_messages(self, owner):
        tables = [node.value for node in owner.body if isinstance(node, ast.Assign)
                  and any(getattr(t, 'id', None) == '_RECOVERY_MESSAGES' for t in node.targets)]
        self.assertEqual(len(tables), 1, '_RECOVERY_MESSAGES')
        table = tables[0]
        self.assertIsInstance(table, ast.Dict)
        keys = [getattr(key, 'value', None) for key in table.keys]
        self.assertCountEqual(keys, (
            'owner-live', 'owner-unknown', 'not-engine-arm', 'notifier-unresolved',
            'locator-mismatch', 'sidecar-busy', 'integrity-failed', 'sidecar-unrecovered',
        ))
        notifier = table.values[keys.index('notifier-unresolved')]
        self.assertIsInstance(notifier, ast.Constant)
        self.assertIsInstance(notifier.value, str)
        self.assertIn('does not identify', notifier.value)
        self.assertIn('the notifier type', notifier.value)

    def test_source_evidence(self):
        adt = read(TOOLS / 'adt')
        self.assertIn("engine.add_parser('run')", adt)
        cli = read(ENGINE / 'adt_cli.py')
        self.assertIn("engine.add_parser('status')", cli)
        self.assertIn("for act in ('start', 'stop'):", cli)
        self.assertIn('use_notifier = args.bridge_port is not None', cli)
        self.check_owner_rendering(adt)

        owner = ast.parse(read(ENGINE / 'owner_start.py'))
        layout = ast.parse(read(ENGINE / 'store_layout.py'))
        guard = next(node for node in layout.body
                     if isinstance(node, ast.ClassDef) and node.name == 'IncumbentGuard')

        def function_nodes(scope, name):
            functions = [node for node in scope.body
                         if isinstance(node, ast.FunctionDef) and node.name == name]
            self.assertEqual(len(functions), 1, name)
            return ast.walk(functions[0])

        for scope, name, target in ((owner, '_checked_receipt', 'verify_idle'),
                                    (guard, 'verify_idle', '_verify_idle')):
            self.assertTrue(any(
                isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == target for node in function_nodes(scope, name)
            ), f'{name} must call {target}')
        self.assertTrue(any(
            isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call)
            and isinstance(node.exc.func, ast.Name) and node.exc.func.id == 'LayoutFault'
            and node.exc.args and isinstance(node.exc.args[0], ast.Constant)
            and node.exc.args[0].value == 'incumbent-changed'
            for node in function_nodes(guard, '_verify_idle')
        ), '_verify_idle must raise incumbent-changed')

        self.check_recovery_messages(owner)
        self.assertTrue(any(
            isinstance(node, ast.Constant) and isinstance(node.value, str)
            and 'Run adt engine status --store-root' in node.value
            for node in function_nodes(owner, 'recovery_line')
        ), 'recovery_line must include the store status command')

        delivery = ast.parse(read(ENGINE / 'tests/test_api_delivery.py'))
        self.assertTrue(any(
            isinstance(method, ast.FunctionDef) and method.name == 'test_stale_claim_displaces_live_claim'
            for cls in ast.walk(delivery) if isinstance(cls, ast.ClassDef)
            for method in cls.body
        ))

        def ordered(path, *parts):
            source = read(path)
            offset = 0
            for part in parts:
                position = source.find(part, offset)
                self.assertGreaterEqual(position, 0, f'{path}: missing or misplaced {part!r}')
                offset = position + len(part)

        self.assertFalse((TOOLS / 'relay-lint.py').exists())
        ordered(TOOLS / 'adt', "nested.add_parser('revoke')", "result.returncode == 2 and 'unknown purpose'",
                "OperatorCheckRefused('prove_failed',", 'CONNECT_GROUP, LINT_GROUP')
        ordered(TOOLS / 'adt', 'owner_start.recovery_line(error, args.store_root)',
                'The selected Store could not be served ({reason}).')
        ordered(TOOLS / 'adt', 'def _queue_notifier(',
                "service._custodian_notifier = 'builtin' if terminal_notifier is None else 'supplied'",
                'service._notifier_custodian = custodian')
        ordered(ENGINE / 'api_service.py', 'def _recorded_notifier(', 'if self._notifier_custodian is not None:',
                'return self._custodian_notifier', 'owner = store_layout._IncumbentOwner(',
                'str(self.runtime_dir), self._recorded_notifier(),')
        ordered(ENGINE / 'api_service.py', 'if self.bridge_port is not None and not self.is_stopping():',
                'page_files = api_operator_bridge.load_page_files(')
        ordered(ENGINE / 'store_layout.py', "if owner.notifier not in ('off', 'builtin'):",
                "raise LayoutFault('notifier-unresolved')")
        ordered(ENGINE / 'cli.py', 'rules.lint_relay_index(', 'commands.add_parser("lint")')
        ordered(ENGINE / 'schema.py', 'def _require_matching(', 'if row is None:', 'row[0] != SCHEMA_V3',
                'row[1] != ddl_digest()', '_definition_difference(conn)', 'if difference is None:',
                'return', 'raise errors.error_for("E-SCHEMA-MISMATCH"')
        ordered(ENGINE / 'owner_start.py', 'def _report_cut_first_birth(', '_first_birth_marker(',
                'not _no_active_birth_project(', 'return', "show(strings.render('engine-cut-first-birth-remedy'")
        ordered(ENGINE / 'api_xproject.py', 'for sender in sorted(writer.served_projects())',
                'xproject_notice_phase(writer, sender', "'xproject_sweep', 'platform', 60, True",
                'submit.file_xproject_notice(', 'conn, sender, event_id', 'def current_allows(',
                'store.served_projects()', "fault.reason != 'project_not_served'", 'raise')
        ordered(ENGINE / 'api_service.py', 'api_operator_bridge.load_page_files(',
                'version.fingerprint(', 'self._start_bridge(')
        for name in ('index.html', 'page.js', 'page.css'):
            self.assertIn('relay_engine/console_page/' + name, version.ROSTER)
        ordered(ENGINE / 'version.py', 'def fingerprint(', '_read_regular(tools_dir / relative)')
        ordered(ADAPTERS / 'hooks_cli.py', 'def _status(', 'registration unknown', 'return 0',
                '_refuse(_NO_ROUTE_ANSWER)')
        self.assertEqual(re.findall(r"actions\.add_parser\('([^']+)'", read(ENGINE / 'checkout_cli.py')),
                         ['register', 'unregister', 'status'])
        ordered(ADAPTERS / 'connect.py', 'len(answer["rows"]) + int(answer["more"])', '_foreign_more(answer)',
                'while True:', 'client.call("delivery.list"', 'acknowledge_delivery(',
                '"claim_not_held", "not_a_recipient"', 'advanced = True', 'if not advanced')
        ordered(ENGINE / 'api_delivery.py', 'result = deliverable_page(', 'self._foreign_part(')
        ordered(ENGINE / 'queries.py', 'def deliverable_page(', 'c.delivered_at IS NULL', 'ORDER BY r.handle LIMIT')
        ordered(ADAPTERS / 'tests/test_connect.py',
                'def test_connect_list_stops_when_nothing_advances_despite_foreign_more(')
        ordered(ENGINE / 'api_terminal.py', 'result = run(principal, parsed)', 'jcs.jcs_encode(dict(result))',
                'len(encoded) > limit', "'handler_fault'")
        ordered(ENGINE / 'api_wire.py', 'raw = jcs.jcs_encode(envelope)', 'len(raw) <= MAX_API_FRAME')
        ordered(ENGINE / 'console_page/page.js', "element('h2', 'Allowed always')")
        ordered(ROOT / 'README.md', '### Migrating existing installs')
        ordered(ADAPTERS / 'relay-monitor.py', 'def _reconcile_ambiguous_ack(', 'self.emit(overflow_line(int(held)))',
                'def _emit_stop(', 'note.get("stop_rearm") != marker', 'def drain(',
                'os.environ.get("ADT_CODEX_FORK") == "0"', 'return emit_json({})')
        ordered(ADAPTERS / 'tests/test_relay_monitor.py', 'def test_ambiguous_ack_held_elsewhere_counts_in_held(')
        ordered(ENGINE / 'submit.py', 'r.sender_seat_id', 'recipient.seat_id != seat',
                'def _references(', 'enumerate(draft.refs)', '_resolve(', 'refs.parse_ref(text)')
        parser = read(ENGINE / 'lint_cli.py').split('def _parse_references(', 1)[1].split('\ndef ', 1)[0]
        self.assertIn('refs.parse_ref(text)', parser)
        self.assertNotIn('_resolve(', parser)
        ordered(ENGINE / 'rules.py', 'relay-lint:', 'monotonic-from', 'def lint_relay_index(')
        ordered(ENGINE / 'store_resolve.py', 'def _submit(', "return ResolveOutcome('commit_unknown')",
                'def answer_no(', 'return _submit(')
        ordered(ENGINE / 'api_provisioning_service.py', 'def _claim(', 'secret = publish(',
                'INSERT INTO seat_occupants', 'return JobOutcome(True, result)', 'port.submit(project, ProvisionJob(')
        ordered(ENGINE / 'api_writer.py', 'def _run_job(', 'if outcome.commit:', "self._conn.execute('COMMIT')")

    def test_controls(self):
        def fixture(limits, added=(20, 32)):
            return ('## [Unreleased]\n\n' + NOTES[21] + '\n\n### Added\n\n- Other addition.'
                    + ''.join('\n- ' + NOTES[i] for i in added) + '\n\n### Known limitations\n\n- ' + FIRST
                    + ''.join('\n- ' + NOTES[i] for i in limits) + '\n')

        def check(text):
            parsed = parse_notes(text)
            for number in NOTES:
                self.check_line(parsed, number)

        page = PAGE_START + '\n' + PAGE_OPEN
        for label, changed in (
            ('missing page start', PAGE_OPEN),
            ('late page start', PAGE_OPEN + '\n' + PAGE_START),
        ):
            with self.subTest(change=label):
                self.check_page_start(page)
                with self.assertRaises(AssertionError):
                    self.check_page_start(changed)

        swapped = list(LIMITS)
        pos = swapped.index(16)
        swapped[pos:pos + 2] = [17, 16]
        for label, changed in (
            ('old notifier guidance', fixture(LIMITS).replace(
                'After a crash, `adt engine run` can recover the store if the start record identifies the built-in notifier used with `--bridge-port`. '
                'It still refuses recovery if the record shows a supplied notifier or does not identify the notifier type.',
                'It also refuses if the previous engine used the bridge notifier (`--bridge-port`) or the record does not identify the notifier type.')),
            ('missing', fixture([n for n in LIMITS if n != 2])),
            ('order', fixture(swapped)),
            ('section', fixture((*LIMITS, 20), (32,))),
            ('recovery section', fixture((*LIMITS, 32), (20,))),
        ):
            with self.subTest(change=label):
                check(fixture(LIMITS))
                with self.assertRaises(AssertionError):
                    check(changed)

        messages = dict.fromkeys(('owner-live', 'owner-unknown', 'not-engine-arm', 'locator-mismatch',
                                  'sidecar-busy', 'integrity-failed', 'sidecar-unrecovered'), 'cause')
        messages['notifier-unresolved'] = 'The record does not identify the notifier type.'
        missing = messages.copy()
        del missing['locator-mismatch']
        for label, changed in (('missing locator', missing), ('ninth cause', {**messages, 'extra': 'cause'})):
            with self.subTest(change=label):
                self.check_recovery_messages(ast.parse(f'_RECOVERY_MESSAGES = {messages!r}'))
                with self.assertRaises(AssertionError):
                    self.check_recovery_messages(ast.parse(f'_RECOVERY_MESSAGES = {changed!r}'))

        with self.subTest(change='owner guidance'):
            source = read(TOOLS / 'adt')
            self.check_owner_rendering(source)
            changed = source.replace('guidance = {', "guidance = {'incumbent-changed': 'x',", 1)
            with self.assertRaises(AssertionError):
                self.check_owner_rendering(changed)

        with self.subTest(change='terminal quote'):
            self.check_quotes(NOTES)
            changed = {**NOTES, 7: NOTES[7].replace('too many', 'too few')}
            with self.assertRaises(AssertionError):
                self.check_quotes(changed)

        for path, base, addition in (
            ('caller.py', '', 'writer.seal_cleared(project, cause)'),
            ('callback.py', '', 'register(writer.seal_cleared)'),
            ('adt', '#!/usr/bin/env python3\nfrom relay_engine import merges\n', 'merges.pr_closed()'),
            ('envelope.py', read(ENGINE / 'envelope.py') + '\nfrom relay_engine import merges\n', 'merges.merged'),
            ('alias.py', 'from relay_engine.merges import merged as m\n', 'm()'),
        ):
            with self.subTest(path=path):
                self.check_callers([(path, base)])
                with self.assertRaises(AssertionError):
                    self.check_callers([(path, base + addition)])

        with self.subTest(change='terminal limit'):
            self.check_result_limit('_MAX_RESULT_BYTES = 65536')
            with self.assertRaises(AssertionError):
                self.check_result_limit('_MAX_RESULT_BYTES = 65537')
