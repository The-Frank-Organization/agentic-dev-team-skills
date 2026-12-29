"""Pin the alpha engine launch and notification instructions."""

import json
import os
from pathlib import Path
import re
import runpy
import subprocess
import sys
import unittest


ROOT = Path(__file__).resolve().parents[2]
ROLES = (
    'pair-planner', 'pair-implementer', 'orchestrator-planner', 'orchestrator-reviewer',
    'domain-planner', 'domain-reviewer', 'master-planner', 'master-reviewer',
)
AGENT_LINE = 'Report a down or unanswering engine to the governing seat and never stop or restart it.'
L5 = (
    'If you run adt engine status, stop or start, or adt console open, at the very moment the engine is starting, '
    'it can once give a wrong answer or fail; run it again after the engine has started.'
)
COMMANDS = ('adt engine status', 'adt engine stop', 'adt engine start', 'adt console open')


def section(text, title):
    match = re.search(rf'^## {re.escape(title)}\n(.*?)(?=^## |\Z)', text, re.M | re.S)
    return None if match is None else match.group(1)


FIRST_USE = (
    ('Install', '/plugin install adt-master', (
        'After you install or update the kit, run `python3 KIT/tools/adt engine install` once in your own terminal, where `KIT` is the installed copy of the kit: for a Claude Code plugin, `~/.claude/plugins/cache/agentic-dev-team-skills/adt-TIER/VERSION`; for a Codex plugin, `~/.codex/plugins/cache/agentic-dev-team-skills/adt-TIER/VERSION`; for a manual install, the skills root that holds the `tools/` you copied, such as `~/.claude/skills`.',
        "The command writes the kit's launcher at `~/.adt/bin/adt`, which the kit's hooks and Git stubs run.",
        'Use Python 3.11 or newer for the install command.',
        'The installer records that interpreter in the private account folder for plugin hooks and monitors.',
        'If the recorded interpreter is unavailable, plugin hooks and monitors use the first `python3` on `PATH`.',
        'Check the Kit version in the installation message against `KIT_VERSION` in `KIT/tools/relay_engine/version.py`.',
        'Check that the reported target is the new copy of `KIT/tools/adt`.',
        'Put `~/.adt/bin` first on `PATH`.',
        'Each `adt` command in this guide then runs that launcher.',
        "Run `command -v adt` and check that it shows your home folder's `.adt/bin/adt`.",
    )),
    ('Upgrade', 'Install the upgrade.', (
        'Then run `python3 KIT/tools/adt engine install` from the new copy, as in Install, and make the same checks.',
    )),
    ('Usage', 'For explicit host sign-in, use `adt sign-in --host HOST --host-session-id ID --key PATH`.', (
        "After an explicit sign-in, only the operator sets `ADT_KEY_FILE` to the seat's key path and `ADT_SESSION_ID` to the `session_id` in the sign-in's output, in the shell that runs other `adt` commands for that seat.",
        "The operator sets both or neither.",
    )),
    ('Start your first project', '2. The top Planner runs `adt seat claim ROLE --project NAME --team TEAM [--parent TEAM]` before running `adt connect --key PATH` with the printed key path.', (
        'Use `planner` for `ROLE` in a pair team, and `orchestrator-planner` in an orchestrator team.',
        'By default, with the engine running on this account, adt seat claim, adt connect --key PATH and adt sign-in find it.',
        "If a command reports `no_session`, follow Reconnect in the role skill's `protocol.md`.",
        "Run `adt connect --key PATH` only if this chat has not run a connect command and you have the seat's key path.",
    )),
    ('Running the engine', 'In the operator terminal, run `adt engine run --store-root ROOT --project-id ID`.', (
        'Use `~/.adt/store` for `ROOT`.',
    )),
    ('Running the engine', 'On the first run for a new store, add `--initialize --project-name NAME`.', (
        '`NAME` must be 1 to 32 characters: lowercase letters, digits and hyphens, starting with a letter or a digit.',
        'Planners claim the project by this name.',
        "Choose the project ID once, as a lowercase UUID, for example with `python3 -c 'import uuid; print(uuid.uuid4())'`, and keep it.",
        'Every later `adt engine run` for this store uses the same ID.',
    )),
    ('Running the engine', 'Run `adt engine status` to read the engine state.', (
        'Run `adt engine status --json` to read the same state as JSON.',
    )),
    ('Running the engine', 'This alpha has no start at login.', (
        'For `adt engine run`, use only `~/.adt/store` as the store root.',
    )),
)
OLD_ROOT = "Use your home folder's `.adt` directory for `ROOT`."
OLD_LIMIT = "This alpha has no command that starts an engine for a store outside your home's .adt folder."


class TestFirstUse(unittest.TestCase):
    def check_first_use(self, text):
        lines = [line.strip() for line in text.splitlines()]
        for title, anchor, words in FIRST_USE:
            part = section(text, title)
            self.assertIsNotNone(part, title)
            body = [line.strip() for line in part.splitlines() if line.strip()]
            self.assertIn(anchor, body)
            start = body.index(anchor) + (2 if title == 'Install' else 1)
            self.assertEqual(body[start:start + len(words)], list(words))
            for line in words:
                self.assertEqual(lines.count(line), 1, line)
        self.assertLess(lines.index(FIRST_USE[0][2][-1]), lines.index('## Running the engine'))
        self.assertNotIn(OLD_ROOT, text)
        self.assertNotIn(OLD_LIMIT, text)

    def test_first_use(self):
        self.check_first_use((ROOT / 'README.md').read_text(encoding='utf-8'))

    def test_first_use_controls(self):
        fixture = []
        previous = None
        for title, anchor, words in FIRST_USE:
            if title != previous:
                fixture.append('## ' + title)
                previous = title
            fixture.append(anchor)
            if title == 'Install':
                fixture.append('```')
            fixture.extend(words)
        text = '\n'.join(fixture) + '\n'
        self.check_first_use(text)
        install, _, usage, claim, root = [group[2] for group in FIRST_USE[:5]]
        for line, replacement in (
            (root[0], OLD_ROOT), (install[0], ''), (install[5], ''), (install[-1], ''),
            (claim[0], claim[0].replace('planner', 'pair-planner', 1)),
            (claim[1], ''), (usage[0], ''),
        ):
            with self.subTest(line=line), self.assertRaises(AssertionError):
                self.check_first_use(text.replace(line, replacement))

    def test_first_use_contract(self):
        from relay_engine import account_layout, addresses, adt_cli, api_provisioning, store_layout

        home = Path('/example')
        self.assertEqual(account_layout.store_root(home), home / '.adt/store')
        self.assertEqual(account_layout.launcher(home), home / '.adt/bin/adt')
        for name in ('0', 'a-b', 'a' * 32):
            addresses.validate_name('project', name)
        for name in ('', '-a', 'A', 'a_b', 'a' * 33):
            with self.subTest(name=name), self.assertRaises(addresses.AddressRefused):
                addresses.validate_name('project', name)

        project = 'a25bfae8-e116-4bf3-8272-b659938ef572'
        self.assertEqual(store_layout._canonical_id(project), project)
        with self.assertRaises(ValueError):
            store_layout._canonical_id(project.upper())

        commands = runpy.run_path(str(ROOT / 'tools/adt'))
        parser = adt_cli._parser([commands['_engine_owner_group']()])
        install = parser.parse_args(['engine', 'install'])
        self.assertIs(install.handler, commands['_install_launcher'])
        self.assertTrue(parser.parse_args(['engine', 'status', '--json']).json)
        run = parser.parse_args(['engine', 'run', '--store-root', 'ROOT', '--project-id', project])
        self.assertEqual(run.project_id, project)

        definitions = api_provisioning.provisioning_definitions()
        roles = next(item.shape.values for item in definitions.types if item.name == 'SeatClaimRole')
        self.assertIn('planner', roles)
        self.assertIn('orchestrator-planner', roles)
        self.assertNotIn('pair-planner', roles)


class TestAlphaEngine(unittest.TestCase):
    def test_running_engine_instructions(self):
        readme = (ROOT / 'README.md').read_text(encoding='utf-8')
        engine = section(readme, 'Running the engine')
        self.assertIsNotNone(engine, 'engine section is absent')
        self.assertIn('`adt engine run --store-root ROOT --project-id ID`', engine)
        self.assertIn('`--initialize --project-name NAME`', engine)
        install = '`adt operator install-check`'
        run = '`adt engine run --store-root ROOT --project-id ID`'
        self.assertTrue(install in engine and engine.index(install) < engine.index(run),
                        'one-time check must precede the first engine run')
        self.assertIn("Type your password only into the kit's own command, in your own terminal, after it has printed what you are confirming.", engine)
        self.assertIn("Your account must be an administrator.", engine)
        self.assertIn(FIRST_USE[4][2][0], engine)
        for kind, reason in (
            ('passwordless', "sudo does not ask for a password"),
            ('not_permitted', "Your account is not allowed to run the kit's password check with sudo."),
            ('database unavailable', "The store's machine database could not be opened."),
        ):
            with self.subTest(refusal=kind):
                self.assertIn(reason, engine)
        interpreter = [part for part in re.split(r'(?m)^- ', engine) if 'Python' in part]
        self.assertEqual(len(interpreter), 1, 'expected one unsafe interpreter refusal')
        self.assertNotIn('reported path', interpreter[0],
                         'unsafe interpreter must not require a reported path')
        self.assertNotIn('Use a Python installation', interpreter[0])
        self.assertIn('an account other than root', interpreter[0])
        self.assertIn('its first line cannot be read', interpreter[0])
        self.assertIn('`adt operator install-check`', interpreter[0])
        self.assertIn('`/opt/adt-operator/operator-check`', interpreter[0])
        for line in readme.splitlines():
            if 'E-VERSION-MISMATCH' in line:
                self.assertNotRegex(line, r'\bengine\b', 'legacy-only error must not name the engine')
        self.assertIn('Stopping the engine is the operator\'s own act.', engine)
        self.assertIn('This alpha has no start at login.', engine)
        self.assertIn(FIRST_USE[7][2][0], engine)
        self.assertIn('does not start a down engine', engine)
        for command in COMMANDS:
            with self.subTest(command=command):
                paragraphs = [p for p in engine.split('\n\n') if f'`{command}`' in p]
                self.assertEqual(len(paragraphs), 1)
                self.assertIn(L5, paragraphs[0], f'L5 missing at {command}')
        upgrade = section(readme, 'Upgrade')
        self.assertIn(
            "restart a root's seat sessions before restarting that root's daemon; "
            "a daemon on the newer kit refuses older seats with `E-VERSION-MISMATCH`",
            upgrade, 'the Upgrade line must name the daemon on the newer kit',
        )
        self.assertNotRegex(upgrade, r'(?i)\b2\.9\.7\s+(?:relay\s+)?daemon\b',
                            'Upgrade must not name the old 2.9.7 daemon')
        self.assertIn('`adt engine stop`', upgrade)
        self.assertIn('`adt engine run --store-root ROOT --project-id ID`', upgrade)
        self.assertTrue(all(L5 in p for p in upgrade.split('\n\n') if '`adt engine stop`' in p))
        for state in ('Running', 'Stopped', 'Down', 'Not answering', 'Busy'):
            self.assertIn(f'**{state}.**', engine)

    def test_role_contract_has_engine_instruction(self):
        for role in ROLES:
            with self.subTest(role=role):
                skill = (ROOT / 'skills' / role / 'SKILL.md').read_text(encoding='utf-8')
                self.assertIn(AGENT_LINE, section(skill, 'Role contract'))
        rulebook = (ROOT / 'shared' / 'protocol.md').read_text(encoding='utf-8')
        self.assertNotIn(AGENT_LINE, rulebook)

    def test_notifications_use_only_the_public_start(self):
        readme = (ROOT / 'README.md').read_text(encoding='utf-8')
        self.assertNotIn('adt engine serve', readme, 'README names the child serve command')
        self.assertNotIn('--terminal-notifier', readme, 'README names the child-only notifier option')
        self.assertRegex(readme, r'\*\*Desktop notifications are optional\.\*\*[^\n]+'
                                  r'`adt engine run [^`\n]+ --bridge-port PORT`')
        self.assertIn('`/usr/bin/osascript`', readme)
        self.assertIn('`/usr/bin/notify-send`', readme)

    def test_public_command_paths_parse(self):
        paths = (('engine', 'run'), ('engine', 'status'), ('engine', 'stop'),
                 ('engine', 'start'), ('console', 'open'), ('operator', 'install-check'))
        for path in paths:
            with self.subTest(command=path):
                result = subprocess.run([sys.executable, '-B', 'tools/adt', *path, '--help'],
                                        cwd=ROOT, capture_output=True, text=True, timeout=60)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn('usage:', result.stdout)

    def test_documented_command_paths_parse(self):
        """Check same-line paths after literal adt.

        The test proves that a path parses, not that its options or its words are right.
        The act group disables help. With no options it must give its usage reply.
        All other paths must accept --help.

        Implicit commands are invisible. A line break ends the path.
        The generator check covers plugin copies, so scan only canonical sources.
        The README scan skips hidden folders, even for tracked files.
        """
        readmes = []
        for folder, dirs, files in os.walk(ROOT):
            dirs[:] = [name for name in dirs if not name.startswith('.')
                       and not (Path(folder) == ROOT and name in ('plugins', 'docs'))]
            if 'README.md' in files:
                readmes.append(Path(folder) / 'README.md')
        groups = {
            'skills': (ROOT / 'skills').rglob('*.md'),
            'shared': (ROOT / 'shared').rglob('*.md'),
            'docs': [*readmes, ROOT / 'tools/TESTING.md'],
            'texts': [ROOT / 'tools/relay_engine' / name for name in ('errors.py', 'strings.py')],
        }
        # Stop before another adt so prose after a leaf cannot hide a second command.
        command = re.compile(r'''
            (?<![\w./-])adt
            (?P<path>(?:
                [ \t]+ (?!adt(?![\w-]))
                [a-z][a-z0-9-]* (?![\w-])
            )+)
        ''', re.VERBOSE)
        locations = {}
        for group, sources in groups.items():
            found = False
            for source in sorted(sources):
                lines = source.read_text(encoding='utf-8').splitlines()
                for number, line in enumerate(lines, 1):
                    for match in command.finditer(line):
                        found = True
                        path = tuple(match['path'].split())
                        locations.setdefault(path, []).append(f'{source.relative_to(ROOT)}:{number}')
            self.assertTrue(found, f'No adt command paths found in {group}')

        for path, places in sorted(locations.items()):
            first_three = list(dict.fromkeys(places))[:3]
            with self.subTest(command='adt ' + ' '.join(path), sources=', '.join(first_three)):
                if path == ('act',):
                    result = subprocess.run([sys.executable, '-B', 'tools/adt', 'act'],
                                            cwd=ROOT, capture_output=True, text=True, timeout=60)
                    self.assertEqual(result.returncode, 5)
                    self.assertEqual(result.stderr, '')
                    self.assertEqual(result.stdout.count('\n'), 1)
                    self.assertTrue(result.stdout.endswith('\n'))
                    self.assertEqual(json.loads(result.stdout)['outcome'], 'usage')
                    continue
                # inbox has no subcommands and checks its address before --help.
                # Later words can be part of an address or prose.
                help_path = ('inbox',) if path[0] == 'inbox' else path
                result = subprocess.run([sys.executable, '-B', 'tools/adt', *help_path, '--help'],
                                        cwd=ROOT, capture_output=True, text=True, timeout=60)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn('usage:', result.stdout)
