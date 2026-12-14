"""Check the shipped act command through both hooks on a store-free account."""

import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import unittest

from adapters.tests import test_authority_hooks, test_pre_tool_use
from relay_engine import lifecycle_paths, store_layout


ADT = Path(__file__).resolve().parents[2] / "adt"
NO_SERVICE = {"outcome": "unavailable", "code": "no-service"}

GIT_WAIT = "waiting for the engine to answer (up to 10 s)…"
GIT_REFUSAL = [
    "refused: the engine is not running, so this act could not be checked (no-service)",
    "next: start the engine, then try again; ask operator if you cannot",
    "fatal: ref updates aborted by hook",
]


class ActHookBindingTests(unittest.TestCase):
    def host_binding(self, fixture, launcher):
        # Keep cold imports out of the unseated probe. Capture the lookup,
        # run it outside the hook and feed its exact reply through the hook.
        call = fixture.scratch / "lookup"
        environ = fixture.scratch / "environ"
        launcher.write_text(
            "#!/bin/sh\nset -e\n"
            f'printf "%s\\000" "$PWD" "$@" >> {shlex.quote(str(call))}\n'
            f'/usr/bin/env -0 > {shlex.quote(str(environ))}\n'
            'printf "%s\\n" "$CLAIM_ACT_ROW"\nexit "$CLAIM_ACT_EXIT"\n'
        )
        stand_in = fixture.hook()
        fixture.assert_pass(stand_in)
        cwd, *argv, end = os.fsdecode(call.read_bytes()).split("\0")
        self.assertEqual(end, "")
        self.assertEqual(argv[:-1], [
            "act", "--effect", "lookup", "--checkout", cwd, "--ref", "main",
            "--host", "codex", "--host-session", test_pre_tool_use.SESSION,
            "--no-record", "--deadline-ms",
        ])
        self.assertEqual(cwd, str(fixture.repo))
        self.assertGreater(int(argv[-1]), 0)
        # The environment stays in the private fixture, never in the trace.
        env = dict(item.split(b"=", 1) for item in environ.read_bytes().split(b"\0") if item)
        command = subprocess.run(
            [sys.executable, "-B", str(ADT), *argv], cwd=cwd, env=env,
            stdin=subprocess.DEVNULL, capture_output=True, timeout=25,
        )
        self.assertEqual(command.returncode, 4)
        line, = command.stdout.splitlines()
        row = json.loads(line)
        self.assertEqual({key: row[key] for key in NO_SERVICE}, NO_SERVICE)
        self.assertTrue({"reason", "unblocker", "remedy"} <= row.keys())

        reply = fixture.scratch / "reply"
        reply.write_bytes(command.stdout)
        launcher.write_text(
            f"#!/bin/sh\n/bin/cat {shlex.quote(str(reply))}\nexit {command.returncode}\n"
        )
        # A missing row also passes the hook. Check the parsed reply itself.
        receipt = fixture.scratch / "receipt"
        script = fixture.wrapped(
            "import json\n"
            "from adapters import authority_hooks as auth\n"
            "original = auth.run_act\n"
            "def observe(*args, **kwargs):\n"
            "    result = original(*args, **kwargs)\n"
            f"    with open({str(receipt)!r}, 'x') as stream:\n"
            "        json.dump([result.exit, result.line, result.problem], stream)\n"
            "    return result\n"
            "auth.run_act = observe\n"
        )
        result = fixture.hook(script=script)
        self.assertEqual(json.loads(receipt.read_text()), [4, row, None])
        fixture.assert_pass(result)
        return result.returncode, result.stdout.splitlines(), result.stderr.splitlines()

    def binding_result(self, fixture_class, *, real=False, reply=(4, NO_SERVICE)):
        fixture = fixture_class()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.reply(*reply)
        if real:
            root = store_layout.production_root()
            store_entries = (lifecycle_paths._LIVE_LOCATOR, store_layout._INCUMBENT, "projects", "operator")
            self.assertFalse(any(os.path.lexists(root / name) for name in store_entries),
                             "Shipped adt act finds the v3 store through the account's "
                             "password-database home, not HOME. "
                             "This test fails by design on store accounts and requires a store-free account.")
            self.assertFalse((fixture.home / ".adt" / "projects").exists())
            launcher = fixture.home / ".adt/bin/adt"
            if fixture_class is test_pre_tool_use.HostTests:
                return self.host_binding(fixture, launcher)
            out, status = fixture.scratch / "act.json", fixture.scratch / "act.exit"
            out_arg, status_arg = shlex.quote(str(out)), shlex.quote(str(status))
            cmd = shlex.join([sys.executable, "-B", str(ADT)])
            # Only capture act. The Git stub's outer hook invocation also uses this launcher.
            launcher.write_text(
                "#!/bin/sh\n"
                f'[ "$1" = act ] || exec {cmd} "$@"\n'
                f'{cmd} "$@" >{out_arg}\n'
                "rc=$?\n"
                f'printf "%s\\n" "$rc" >{status_arg}\n'
                f'/bin/cat {out_arg}\nexit "$rc"\n'
            )
        if fixture_class is test_authority_hooks.GitHookTests:
            fixture.mark()
            fixture.record()
            result = fixture.git("commit", "--allow-empty", "-m", "contract witness", check=False)
        else:
            result = fixture.hook()
        if real:
            self.assertEqual(status.read_text().splitlines(), ["4"])
            line, = out.read_text().splitlines()
            result_row = json.loads(line)
            self.assertEqual({key: result_row[key] for key in NO_SERVICE}, NO_SERVICE)
        return result.returncode, result.stdout.splitlines(), result.stderr.splitlines()

    def check_bindings(self, fixture_class, reply=(4, NO_SERVICE)):
        stand_in = self.binding_result(fixture_class, reply=reply)
        real = self.binding_result(fixture_class, real=True)
        if fixture_class is test_authority_hooks.GitHookTests:
            self.assert_git_bindings(real, stand_in)
            return
        self.assertEqual(real, stand_in, "shipped act and stand-in hook results differ")

    def assert_git_bindings(self, real, stand_in):
        def refusal(result, side):
            status, stdout, stderr = result
            # Both Git calls are seated. Each can print one notice before the refusal.
            if stderr[:1] == [GIT_WAIT]:
                stderr = stderr[1:]
            normalized = status, stdout, stderr
            self.assertEqual(normalized, (128, [], GIT_REFUSAL), side)
            return normalized

        self.assertEqual(refusal(real, "real"), refusal(stand_in, "stand-in"))

    def test_git_wait_notice(self):
        plain = (128, [], GIT_REFUSAL)
        waiting = (128, [], [GIT_WAIT, *GIT_REFUSAL])
        for real in (plain, waiting):
            for stand_in in (plain, waiting):
                with self.subTest(real=real, stand_in=stand_in):
                    self.assert_git_bindings(real, stand_in)

    def test_git_invalid_refusals(self):
        plain = (128, [], GIT_REFUSAL)
        for bad in (
            (128, [], [GIT_REFUSAL[0], GIT_WAIT, *GIT_REFUSAL[1:]]),
            (128, [], [GIT_WAIT, GIT_WAIT, *GIT_REFUSAL]),
            (128, [], [GIT_WAIT + "!", *GIT_REFUSAL]),
            (128, [], [GIT_WAIT, *GIT_REFUSAL[:-1], "fatal: different"]),
            (1, [], GIT_REFUSAL),
            (128, ["unexpected"], GIT_REFUSAL),
            (128, [], []),
        ):
            for real, stand_in in ((bad, plain), (plain, bad), (bad, bad)):
                with self.subTest(real=real, stand_in=stand_in), self.assertRaises(AssertionError):
                    self.assert_git_bindings(real, stand_in)

    def test_real_act_binding(self):
        for fixture in (test_authority_hooks.GitHookTests, test_pre_tool_use.HostTests):
            with self.subTest(hook=fixture.__name__):
                self.check_bindings(fixture)
