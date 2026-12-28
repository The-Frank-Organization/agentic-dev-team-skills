"""Run the plugin commands in a disposable account."""
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest

from relay_engine import account_layout

ADAPTERS = Path(__file__).resolve().parents[1]
SELECTOR = ADAPTERS / "kit-python"

# Stop after the lazy import, before the follower can contact any service.
PROBE = """
import os, sys
from relay_engine import account_paths
account_paths.account_home = lambda: os.environ['HOME']
if sys.argv[1:2] == ['follow']:
    import window
    window.window_identity = lambda *a, **kw: window.Window(
        'claude-code', 'fixture', None, None, None, 'fixture')
    def observe(frame, event, result):
        if event == 'return' and frame.f_code.co_name == '_session_api' and result is not None:
            modules = ['relay_engine.api_client', 'relay_engine.api_definitions']
            print(sys.executable, *(sys.modules[name].__name__ for name in modules), sep='\\n', flush=True)
            os._exit(0)
    sys.setprofile(observe)
"""


class Fixture(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.root / "user's home"
        self.home.mkdir()
        self.plugin = self.root / "plugin root"
        self.adapters = self.plugin / "tools/adapters"
        shutil.copytree(ADAPTERS, self.adapters, ignore=shutil.ignore_patterns("tests", "__pycache__"))
        self.selector = self.adapters / "kit-python"
        self.record = account_layout.account_folder(self.home) / "kit-python"
        self.record.parent.mkdir(mode=0o700)
        self.hooks = json.loads((self.adapters / "plugin-hooks.json").read_text())["hooks"]
        self.monitor = json.loads((self.adapters / "plugin-monitors.json").read_text())[0]["command"]
        self.env = dict(HOME=str(self.home), PATH=os.environ['PATH'], CLAUDE_PLUGIN_ROOT=str(self.plugin),
                        PYTHONDONTWRITEBYTECODE="1", PYTHONPATH=os.pathsep.join(
                            map(str, (self.root, self.adapters, ADAPTERS.parent))))
        (self.root / "sitecustomize.py").write_text(PROBE)
        if self.selector.exists():
            self.fixture_copy('home')
        self.marker = self.root / 'started'

    def fixture_copy(self, part):
        source = SELECTOR.read_text()
        if part == 'home':
            pattern = r"^.*# account lookup$"
            replacement = "home=" + shlex.quote(str(self.home))
        else:
            pattern = r"^# exec begin\n[\s\S]*?^# exec end$"
            replacement = 'printf "%s\\n" "$home/$name"'
        text, count = re.subn(pattern, lambda _: replacement, source, flags=re.M)
        self.assertEqual(count, 1)
        self.selector.write_text(text)
        match = re.search(pattern, source, re.M)
        self.assertEqual(self.selector.read_text().replace(replacement, match.group()), source)

    def hook(self, event):
        return self.hooks[event][0]['hooks'][0]

    def reorder(self, old=False):
        stub = self.root / 'python3'
        action = "exit 97"
        if old:
            code = ("import runpy,sys; sys.version_info=(3,9,6); sys.argv=sys.argv[1:]; "
                    "runpy.run_path(sys.argv[0],run_name='__main__')")
            action = shlex.join([sys.executable, '-c', code]) + ' "$@"'
        stub.write_text("#!/bin/sh\n: > " + shlex.quote(str(self.marker)) + "\n" + action + "\n")
        stub.chmod(0o700)
        self.env['PATH'] = str(self.root) + os.pathsep + self.env['PATH']

    def invoke(self, command, **env):
        payload = dict(session_id='fixture', source='startup', tool_name='Read', tool_input={},
                       cwd=str(self.root))
        return subprocess.run(['sh', '-c', command], input=json.dumps(payload), cwd=self.root,
                              env=self.env | env, capture_output=True, text=True, timeout=60)


class Commands(Fixture):
    def startup(self):
        result = self.invoke(self.hook('SessionStart')['command'], PLUGIN_ROOT=str(self.plugin),
                             CODEX_THREAD_ID='fixture')
        self.assertEqual(result.returncode, 0, result.stderr)

    def codex_follow(self):
        from unittest.mock import patch
        from tools.adapters.tests.test_connect import ConnectTests

        case = ConnectTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        with (
            patch.object(case.module(), '__file__', str(self.adapters / 'connect.py')),
            patch.object(sys, 'executable', str(self.record)),
        ):
            rc, output, err = case.run_connect(environ=dict(case.env, CODEX_THREAD_ID='fixture'))
        self.assertEqual((rc, err), (0, ''))
        self.assertIn('follow --host codex --session fixture', output)
        command = re.search(r'action start, command (.+?), and description ', output)
        self.assertIsNotNone(command)
        return command[1]

    def check_import(self, command, **env):
        self.reorder()
        result = self.invoke(command, **env)
        self.assertEqual(result.returncode, 0, (command, result.stderr))
        self.assertFalse(self.marker.exists())
        executable, *modules = result.stdout.splitlines()
        self.assertTrue(self.record.samefile(executable))
        self.assertEqual(modules, ['relay_engine.api_client', 'relay_engine.api_definitions'])

    def test_CodexFollowImportsUnderRecordedInterpreter(self):
        self.record.symlink_to(sys.executable)
        self.check_import(self.codex_follow(), CODEX_THREAD_ID='fixture')

    def test_ClaudeMonitorImportsUnderRecordedInterpreter(self):
        self.record.symlink_to(sys.executable)
        self.check_import(self.monitor, CLAUDE_CODE_SESSION_ID='fixture')

    def test_HookCommandUnderReorderedPath(self):
        self.record.symlink_to(sys.executable)
        self.reorder()
        self.startup()
        self.assertFalse(self.marker.exists())

    def test_PreToolUseRunsUnderRecordedInterpreter(self):
        self.record.symlink_to(sys.executable)
        self.reorder(old=True)
        result = self.invoke(self.hook('PreToolUse')['command'], PLUGIN_ROOT=str(self.plugin))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.marker.exists())

    def test_PreToolUseRefusesUnderOldInterpreter(self):
        self.reorder(old=True)
        entry = self.hook('PreToolUse')
        self.assertEqual(entry['onFailure'], 'block')
        result = self.invoke(entry['command'])
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('adt.python-too-old', result.stderr)

    def commands(self):
        yield self.monitor
        for groups in self.hooks.values():
            for group in groups:
                for hook in group['hooks']:
                    yield hook['command']

    def test_EveryPythonEntryUsesSelector(self):
        for command in self.commands():
            self.assertNotIn('python3', command)
            if '.py"' in command:
                self.assertIn('/tools/adapters/kit-python"', command)
        for script, count in [('bash-relay-guard.sh', 5), ('relay-lint-posttooluse.sh', 2)]:
            text = (self.adapters / 'claude-code' / script).read_text()
            self.assertNotIn('python3', text)
            self.assertEqual(text.count('/../kit-python"'), count)

    def test_JsonRecordNameMatchesLayout(self):
        for command in self.commands():
            value = shlex.split(command)[0]
            self.assertTrue(value.startswith('ADT_KIT_PYTHON_NAME='))
            self.assertEqual(self.home / value.split('=', 1)[1], account_layout.kit_interpreter(self.home))


class Selector(Fixture):
    def test_SelectorCopiesDifferOnlyInMarkedLine(self):
        for part in ('home', 'exec'):
            self.fixture_copy(part)

    def test_ProductionHomeLookupMatchesAccountHome(self):
        self.fixture_copy('exec')
        result = self.invoke(self.hook('SessionStart')['command'])
        # Read only the path. The outer test harness can redirect pwd in this process.
        reference = subprocess.check_output(
            [sys.executable, '-ISB', '-c', 'import sys; sys.path.insert(0, sys.argv[1]); '
             'from relay_engine import account_paths; print(account_paths.account_home())',
             str(ADAPTERS.parent)], text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(Path(result.stdout.strip()), account_layout.kit_interpreter(reference.strip()))

    def test_SelectorUsesPasswordHome(self):
        self.fixture_copy('exec')
        self.record.symlink_to(sys.executable)
        result = self.invoke(self.hook('SessionStart')['command'])
        self.assertEqual(result.returncode, 0)
        self.assertNotEqual(Path(result.stdout.strip()), self.record)

    def fallback(self):
        result = self.invoke(self.monitor)
        self.assertEqual(result.returncode, 97, result.stderr)

    def test_SelectorFallsBackToPath(self):
        self.reorder()
        self.fallback()

    def test_SelectorIgnoresNonExecutableRecord(self):
        self.reorder()
        self.record.symlink_to(self.root / "absent")
        self.fallback()
        self.record.unlink()
        self.record.touch()
        self.fallback()

    def test_SelectorRejectsUnsafeName(self):
        self.reorder()
        self.record.symlink_to(sys.executable)
        for name in ('', str(self.record), 'other/../' + str(self.record.relative_to(self.home))):
            (self.home / 'other').mkdir(exist_ok=True)
            result = self.invoke(shlex.join(['sh', str(self.selector), '-V']), ADT_KIT_PYTHON_NAME=name)
            self.assertEqual(result.returncode, 97)
