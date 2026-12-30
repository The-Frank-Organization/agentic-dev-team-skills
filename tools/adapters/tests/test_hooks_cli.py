"""Public hook commands against a real checkout and test-only producer stand-ins."""

import argparse
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from dataclasses import dataclass
import errno
import fcntl
import io
import os
from pathlib import Path
import shlex
import subprocess
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from relay_engine import api_client, lifecycle_paths
from tools.adapters import hook_files


ROUTE_REFUSED = api_client.ApiErrorValue(
    "E_API_UNAVAILABLE", "unavailable", {"kind": "runtime_not_ready"}, "start the engine")


class CheckoutRouteStandIn:
    """Unsigned checkout.route's per-directory reply, with the R1 wire strings."""
    def __init__(self):
        self.answer = {"registered": "false", "open_on_inode": "false"}
        self.calls = []

    def __call__(self, git_common_dir):
        self.calls.append(git_common_dir)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


class CheckoutLockStandIn:
    class CheckoutBusy(Exception):
        pass

    @dataclass
    class Held:
        fd: int
        dev: int
        ino: int

    def __init__(self):
        self.calls = []
        self.after_hold = lambda: None

    @contextmanager
    def hold(self, git_common_dir, *, timeout_ns):
        self.calls.append((git_common_dir, timeout_ns))
        fd = os.open(git_common_dir, os.O_RDONLY | os.O_DIRECTORY)
        try:
            # Bound the test wait, not the recorded production argument.
            until = time.monotonic_ns() + min(timeout_ns, 50_000_000)
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic_ns() >= until:
                        raise self.CheckoutBusy
                    time.sleep(0.001)
            info = os.fstat(fd)
            self.after_hold()
            yield self.Held(fd, info.st_dev, info.st_ino)
        finally:
            os.close(fd)


@contextmanager
def in_directory(path):
    previous = os.getcwd()
    try:
        os.chdir(path)
        yield
    finally:
        os.chdir(previous)


class HooksCliTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.scratch = Path(scratch.name).resolve()
        self.checkout = self.scratch / "checkout"
        env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
        env.update(HOME=str(self.scratch), GIT_CONFIG_NOSYSTEM="1",
                   XDG_CONFIG_HOME=str(self.scratch / "config"))
        patch_env = patch.dict(os.environ, env, clear=True)
        patch_env.start()
        self.addCleanup(patch_env.stop)
        subprocess.run(["git", "init", "--template=", "-q", str(self.checkout)], check=True,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        self.common = self.checkout / ".git"
        self.folder = self.common / "hooks"
        self.route = CheckoutRouteStandIn()
        self.load_lock = Mock(side_effect=AssertionError("status asked for the lock"))

    def call(self, action, checkout=None):
        from tools.adapters import hooks_cli
        out, err = io.StringIO(), io.StringIO()
        args = argparse.Namespace(hooks_action=action, checkout=checkout)
        with redirect_stdout(out), redirect_stderr(err):
            code = hooks_cli.run(args, load_lock=self.load_lock, read_route=self.route)
        return code, out.getvalue(), err.getvalue()

    def install_fixture_hooks(self):
        fd = os.open(self.common, os.O_RDONLY | os.O_DIRECTORY)
        try:
            self.assertIsInstance(hook_files.install_hooks(fd), hook_files.Installed)
        finally:
            os.close(fd)

    def test_status_with_a_setting_in_the_last_worktree(self):
        def git(repo, *args):
            subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)

        git(self.checkout, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "commit", "--allow-empty", "-m", "fixture")
        for name in ("second", "first"):
            git(self.checkout, "worktree", "add", "--quiet", "--detach", str(self.scratch / name))
        git(self.checkout, "config", "extensions.worktreeConfig", "true")
        git(self.scratch / "second", "config", "--worktree", "core.hooksPath", "elsewhere")

        path = str(self.checkout)
        expected = (
            f"{'checkout':<{len(path)}}  reference-transaction  pre-push        registration\n"
            f"{path}  not registered, hooks not working: "
            "This checkout's Git runs hooks from elsewhere, set in worktree. "
            "The kit only installs its hooks into the checkout's own hooks folder. Nothing changed.\n"
            f"  remedy: Move these hooks into {self.folder} and remove the setting, then run this again.\n"
        )
        self.assertEqual(self.call("status", path), (0, expected, ""))
        self.assertEqual(self.route.calls, [str(self.common)])
        self.load_lock.assert_not_called()

    def test_bare_status_equals_explicit_checkout(self):
        self.install_fixture_hooks()
        self.route.answer = {"registered": "true", "open_on_inode": "true"}
        with in_directory(self.checkout):
            bare = self.call("status")
            explicit = self.call("status", str(self.checkout))
        self.assertEqual(bare, explicit)
        code, out, err = bare
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertIn(str(self.checkout), out)
        self.assertIn("reference-transaction", out)
        self.assertIn("pre-push", out)
        self.assertIn("registration", out.splitlines()[0].split())
        self.assertIn("registered", out)
        self.assertEqual(self.route.calls, [str(self.common)] * 2)
        self.load_lock.assert_not_called()

    def test_bare_status_outside_checkout_prints_no_row(self):
        with in_directory(self.scratch):
            code, out, err = self.call("status")
        self.assertNotEqual(code, 0)
        self.assertEqual(out, "")
        self.assertIn("not a Git checkout", err)
        self.assertEqual(self.route.calls, [])
        self.load_lock.assert_not_called()

    def test_status_reads_exact_registration_flags(self):
        self.install_fixture_hooks()
        (self.folder / "pre-push").unlink()
        cases = (
            ({"registered": "true"}, "registered"),
            ({"registered": "false"}, "not registered"),
            ({}, "registration unknown"),
            ({"registered": True}, "registration unknown"),
            (ROUTE_REFUSED, "registration unknown"),
            (OSError("service down"), "registration unknown"),
            (api_client.EndpointUnavailable("not_performed"), "registration unknown"),
            (api_client.LocalRefusal("ready_file_mismatch"), "registration unknown"),
        )
        for answer, state in cases:
            with self.subTest(answer=answer):
                self.route.answer = answer
                code, out, _ = self.call("status", str(self.checkout))
                row = next(line for line in out.splitlines() if line.startswith(str(self.checkout)))
                self.assertIn(state, row)
                if state == "registered":
                    self.assertNotIn("not registered", row)
                    self.assertNotIn("registration unknown", row)
                self.assertIn("missing", out)
                self.assertEqual(code, 0)
        self.assertEqual(self.route.calls, [str(self.common)] * len(cases))
        self.load_lock.assert_not_called()

    def test_status_lists_states(self):
        self.install_fixture_hooks()
        self.route.answer = {"registered": "true", "open_on_inode": "true"}
        before = (self.folder / "reference-transaction").read_bytes()
        (self.folder / "reference-transaction").chmod(0o644)
        pre_push = self.folder / "pre-push"
        old = pre_push.read_bytes().splitlines(keepends=True)
        pre_push.write_bytes(b"".join([old[0], b"# old adt hook\n", *old[2:]]))
        code, out, _ = self.call("status", str(self.checkout))
        self.assertEqual(code, 0)
        self.assertIn("not executable", out)
        self.assertIn("old version", out)
        self.assertIn("remedy:", out)
        self.assertEqual((self.folder / "reference-transaction").read_bytes(), before)
        subprocess.run(["git", "-C", str(self.checkout), "config", "core.hooksPath", ".husky"],
                       check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        _, out, _ = self.call("status", str(self.checkout))
        self.assertIn("registered, hooks not working", out)
        self.assertIn(".husky", out)
        subprocess.run(["git", "-C", str(self.checkout), "config", "--unset", "core.hooksPath"],
                       check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        target = self.scratch / "old-hooks"
        self.folder.rename(target)
        self.folder.symlink_to(target, target_is_directory=True)
        _, out, _ = self.call("status", str(self.checkout))
        self.assertIn("registered, hooks not working", out)
        self.assertIn(str(target), out)
        self.assertTrue(self.folder.is_symlink())
        self.load_lock.assert_not_called()

    def test_status_help_and_absent_lock_module(self):
        from tools.adapters import hooks_cli
        parser = argparse.ArgumentParser(prog="adt")
        hooks_cli.HOOKS_GROUP.build(parser.add_subparsers(required=True))
        out = io.StringIO()
        with self.assertRaises(SystemExit) as exit_code, redirect_stdout(out):
            parser.parse_args(["hooks", "status", "--help"])
        self.assertEqual(exit_code.exception.code, 0)
        self.assertIn("current checkout", out.getvalue())
        self.assertIn("registration unknown", " ".join(out.getvalue().split()))
        def command(action):
            out, err = io.StringIO(), io.StringIO()
            args = parser.parse_args(["hooks", action, "--checkout", str(self.checkout)])
            with redirect_stdout(out), redirect_stderr(err):
                code = args.handler(args)
            return code, out.getvalue(), err.getvalue()

        self.install_fixture_hooks()
        with (patch.dict("sys.modules", {"relay_engine.checkout_lock": None}),
              patch.object(hooks_cli, "_read_route", self.route)):
            code, out, err = command("status")
            self.assertEqual(code, 0)
            self.assertIn(str(self.checkout), out)
            self.assertEqual(err, "")
            before = {p.name: p.read_bytes() for p in self.folder.iterdir()}
            for action in ("install", "remove"):
                self.assertEqual(command(action), (
                    1, "", "refused: the checkout lock is unavailable; no hooks changed\n"))
            self.assertEqual({p.name: p.read_bytes() for p in self.folder.iterdir()}, before)
        self.assertEqual(self.route.calls, [str(self.common)])

    def test_shipped_route_reader_uses_default_store_and_unsigned_path(self):
        from tools.adapters import hooks_cli
        client = Mock()
        client.call.return_value = self.route.answer
        target = hooks_cli.lifecycle_paths.ConsoleTarget("ready", client)
        store = self.scratch / "production"
        with (patch.object(hooks_cli.store_layout, "production_root", return_value=store),
              patch.object(hooks_cli.lifecycle_paths, "console_target", return_value=target) as select):
            self.assertEqual(hooks_cli._read_route(str(self.common)), self.route.answer)
        select.assert_called_once_with(str(store), keep_client=True)
        client.call.assert_called_once()
        self.assertEqual(client.call.call_args.args, ("checkout.route", {"git_common_dir": str(self.common)}))
        self.assertGreater(client.call.call_args.kwargs["deadline"], 0)
        client.close.assert_called_once()


    def test_route_target_unavailable_is_unknown_for_status_and_refuses_remove(self):
        from tools.adapters import hooks_cli
        self.install_fixture_hooks()
        self.load_lock = Mock(return_value=CheckoutLockStandIn())
        self.route = hooks_cli._read_route
        missing = lifecycle_paths.ConsoleTargetUnavailable("diagnostic_unavailable")
        with patch.object(lifecycle_paths, "console_target", return_value=missing):
            code, out, err = self.call("status", str(self.checkout))
            self.assertEqual((code, err), (0, ""))
            self.assertIn("registration unknown", out)
            code, out, err = self.call("remove", str(self.checkout))
            self.assertEqual((code, out), (1, ""))
            self.assertIn("the engine is not running, so I cannot tell", err)
        self.assertEqual((self.folder / "pre-push").read_bytes(), hook_files.stub_text("pre-push"))
        self.assertEqual((self.folder / "reference-transaction").read_bytes(),
                         hook_files.stub_text("reference-transaction"))

    def test_lock_wait_constant(self):
        from tools.adapters import hooks_cli
        self.assertEqual(hooks_cli.CHECKOUT_LOCK_WAIT_S, 10.0)
        lock = CheckoutLockStandIn()
        self.load_lock = Mock(return_value=lock)
        for action in ("install", "remove"):
            self.assertEqual(self.call(action, str(self.checkout))[0], 0)
        self.assertEqual(lock.calls, [(str(self.common), 10_000_000_000)] * 2)
        self.assertTrue(all(type(ns) is int for _, ns in lock.calls))

    def test_remove_refused_while_registered_and_without_exact_negative(self):
        self.load_lock = Mock(return_value=CheckoutLockStandIn())
        self.install_fixture_hooks()
        before = {p.name: p.read_bytes() for p in self.folder.iterdir()}
        marker = self.common / "adt-checkout-id"
        marker.write_text("registered-in-another-store\n")
        code, _, err = self.call("remove", str(self.checkout))
        self.assertEqual(code, 1)
        self.assertIn("this checkout is registered, so its hooks stay", err)
        self.assertEqual(self.route.calls, [])
        marker.unlink()
        # The open route continues to refuse after deleting the marker.
        for answer, phrase in (
            ({"registered": "false", "open_on_inode": "true"}, "this checkout is registered, so its hooks stay"),
            ({"registered": "false"}, "the engine is not running, so I cannot tell"),
            ({"open_on_inode": False}, "the engine is not running, so I cannot tell"),
            (OSError("unavailable"), "the engine is not running, so I cannot tell"),
            (api_client.EndpointUnavailable("not_performed"), "the engine is not running, so I cannot tell"),
            (api_client.LocalRefusal("ready_file_mismatch"), "the engine is not running, so I cannot tell"),
            (ROUTE_REFUSED, "the engine is not running, so I cannot tell"),
        ):
            with self.subTest(answer=answer):
                self.route.answer = answer
                code, _, err = self.call("remove", str(self.checkout))
                self.assertEqual(code, 1)
                self.assertIn(phrase, err)
                self.assertEqual({p.name: p.read_bytes() for p in self.folder.iterdir()}, before)
        self.route.answer = {"registered": "false", "open_on_inode": "false"}
        self.assertEqual(self.call("remove", str(self.checkout))[0], 0)
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_lock_orders_remove_and_register(self):
        self.install_fixture_hooks()
        lock = CheckoutLockStandIn()
        self.load_lock = Mock(return_value=lock)
        with lock.hold(str(self.common), timeout_ns=0):
            code, _, err = self.call("remove", str(self.checkout))
            self.assertEqual(code, 1)
            self.assertIn("another kit command is working on this checkout", err)
            self.assertEqual(self.route.calls, [])
            self.assertTrue((self.folder / "pre-push").is_file())
        read = self.route
        def read_with_registered_contender(path):
            with self.assertRaises(lock.CheckoutBusy):
                with lock.hold(path, timeout_ns=0):
                    self.fail("register acquired the checkout during remove's read")
            return read(path)
        self.route = read_with_registered_contender
        self.assertEqual(self.call("remove", str(self.checkout))[0], 0)

    def test_remove_refuses_checkout_move_before_or_during_read(self):
        for during_read in (False, True):
            with self.subTest(during_read=during_read):
                self.install_fixture_hooks()
                moved = self.scratch / "moved.git"
                lock = CheckoutLockStandIn()
                self.load_lock = Mock(return_value=lock)
                answer = CheckoutRouteStandIn()
                def replace():
                    self.common.rename(moved)
                    self.folder.mkdir(parents=True)
                    (self.folder / "pre-push").write_bytes(b"other checkout")
                def read(path):
                    if during_read:
                        replace()
                    return answer(path)
                self.route = read
                if not during_read:
                    lock.after_hold = replace
                code, _, err = self.call("remove", str(self.checkout))
                self.assertEqual(code, 1)
                self.assertIn("the checkout moved while the command ran", err)
                self.assertEqual(answer.calls, [str(self.common)] if during_read else [])
                self.assertEqual((self.folder / "pre-push").read_bytes(), b"other checkout")
                self.assertEqual((moved / "hooks/pre-push").read_bytes(), hook_files.stub_text("pre-push"))
                (self.folder / "pre-push").unlink()
                self.folder.rmdir()
                self.common.rmdir()
                moved.rename(self.common)

    def run_hooks_command(self, action):
        from tools.adapters import hooks_cli
        parser = argparse.ArgumentParser(prog="adt")
        hooks_cli._build(parser.add_subparsers())
        args = parser.parse_args(["hooks", action, "--checkout", str(self.checkout)])
        out, err = io.StringIO(), io.StringIO()
        # The production store normally ignores the scratch HOME.
        with (patch.object(hooks_cli.store_layout, "production_root", return_value=self.scratch / "store"),
              redirect_stdout(out), redirect_stderr(err)):
            code = args.handler(args)
        return code, out.getvalue(), err.getvalue()

    def fail_git_decision(self):
        start = subprocess.Popen

        def launch(argv, **kwargs):
            if argv[-1] == "--version":
                raise OSError("git unavailable")
            return start(argv, **kwargs)

        return patch.object(subprocess, "Popen", launch)

    def test_hooks_install_words_by_source(self):
        with self.fail_git_decision():
            self.assertEqual(self.run_hooks_command("install"), (
                1, "", "Git could not read this checkout's hook settings: git unavailable. Nothing changed.\n"))
        with patch.object(os, "rename", side_effect=OSError("rename failed")):
            result = self.run_hooks_command("install")
        self.assertEqual(result, (
            1, "", "The kit could not finish installing this checkout's hooks: rename failed. "
            "The hooks may have changed.\n"
            f"Run `adt hooks status --checkout {shlex.quote(str(self.checkout))}` to see them, "
            "fix what the message names, then run this again.\n"))

    def test_hooks_status_words_by_source(self):
        self.install_fixture_hooks()
        with self.fail_git_decision():
            code, out, err = self.run_hooks_command("status")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out.splitlines()[1], (
            f"{self.checkout}  registration unknown, hooks not working: "
            "Git could not read this checkout's hook settings: git unavailable. Nothing changed."))
        real_open = os.open

        def fail_read(name, *args, **kwargs):
            if name == "hooks" and "dir_fd" in kwargs:
                raise OSError("read failed")
            return real_open(name, *args, **kwargs)

        with patch.object(os, "open", fail_read):
            code, out, err = self.run_hooks_command("status")
        self.assertEqual((code, err), (0, ""))
        self.assertIn(f"hooks not working: The kit could not read the hooks folder {self.folder}: read failed", out)
        self.assertNotIn("Nothing changed.", out)

    def test_hooks_install_reports_leftover(self):
        self.install_fixture_hooks()
        failed = []
        unlink = os.unlink

        def fail_backup(name, *args, **kwargs):
            if str(name).startswith(".adt-hook-") and not failed:
                failed.append(self.folder / name)
                raise OSError("backup busy")
            unlink(name, *args, **kwargs)

        with patch.object(os, "unlink", fail_backup):
            code, out, err = self.run_hooks_command("install")
        self.assertEqual(len(failed), 1)
        self.assertTrue(failed[0].is_file())
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out.splitlines(), [
            *(f"{name}: installed" for name in hook_files.HOOK_NAMES),
            f"note: the kit could not delete its temporary file {failed[0]}; you can delete it",
        ])

    def test_floor_lines_name_git_floor(self):
        from relay_engine import checkout_cli
        from tools.adapters import hooks_cli

        major, minor = hook_files.GIT_FLOOR
        floor = f"{major}.{minor}"
        found = "2.46.9"
        problem, _ = hooks_cli._hooks_problem(hook_files.GitTooOld(found), self.common)
        view = checkout_cli.HooksView("git_too_old", (), (), None, (), ())
        for source, line in (
            ("hooks", problem),
            ("checkout", checkout_cli.WORDS["git_too_old"].format(found_version=found)),
            ("after-check", checkout_cli._after_check_found(view)),
        ):
            with self.subTest(source=source):
                self.assertIn(floor, line)

    def test_install_results_words(self):
        self.load_lock = Mock(return_value=CheckoutLockStandIn())
        for result, expected in (
            (hook_files.HooksDirElsewhere(str(self.common), "global", "/elsewhere"),
             "set in your global Git settings."),
            (hook_files.HooksDirElsewhere(str(self.common), "local", ".husky"),
             "set in local."),
            (hook_files.HooksNotAFolder("link", "/elsewhere"),
             "a link to /elsewhere, not a folder."),
            (hook_files.HooksNotAFolder("file", None), "a file, not a folder."),
            (hook_files.LocalHookConflict("pre-push", ("pre-push", "pre-push.adt-local")),
             "pre-push and pre-push.adt-local both hold hooks of this project."),
            (hook_files.HooksUnreadable("Git message"),
             "Git could not read this checkout's hook settings: Git message."),
            (hook_files.GitTooOld("git version 2.25"),
             "This needs Git 2.47 or later; found git version 2.25."),
        ):
            with self.subTest(result=result), patch.object(hook_files, "install_hooks", return_value=result):
                # Invoke the module's presenter with typed primitive results.
                code, out, err = self.call("install", str(self.checkout))
                self.assertEqual((code, out), (1, ""))
                self.assertIn(expected, err)
                self.assertIn("Nothing changed.", err)
        self.assertEqual(self.route.calls, [])

    def test_removal_lines(self):
        self.load_lock = Mock(return_value=CheckoutLockStandIn())
        done = (("reference-transaction", "restored"),)
        for state, text in (
            ("stub", "the kit's hook is still there and still checks; run this again once the error below is fixed"),
            ("absent", "the kit's hook is gone and your own hook, saved as pre-push.adt-local, is not back yet; run this again once the error below is fixed"),
            ("conflict", "pre-push and pre-push.adt-local are both hooks that are not the kit's, so the kit changes neither; keep the one you want as pre-push, delete the other, then run this again"),
        ):
            with self.subTest(state=state):
                failure = (hook_files.RemoveError("conflict", "pre-push", None, ("pre-push", "pre-push.adt-local"))
                           if state == "conflict" else hook_files.RemoveError("rename", "pre-push", errno.EACCES, None))
                result = hook_files.RemoveFailed(done, (("pre-push", state),), failure)
                with patch.object(hook_files, "remove_hooks", return_value=result):
                    code, out, err = self.call("remove", str(self.checkout))
                self.assertEqual(code, 1)
                self.assertEqual(out.splitlines(), ["removed: reference-transaction (your own hook restored)"])
                error_line = (f"error: rename on pre-push: {os.strerror(errno.EACCES)}" if state != "conflict"
                              else "error: conflict on pre-push: pre-push and pre-push.adt-local")
                self.assertEqual(err.splitlines(), [f"not finished: pre-push: {text}", error_line])
        with patch.object(hook_files, "remove_hooks", return_value=hook_files.Removed(
                (*done, ("pre-push", "deleted")))):
            self.assertEqual(self.call("remove", str(self.checkout)),
                             (0, "removed: reference-transaction (your own hook restored)\n"
                                 "removed: pre-push (deleted)\n", ""))

    def test_removal_error_without_errno_still_reports_partial_result(self):
        self.load_lock = Mock(return_value=CheckoutLockStandIn())
        partial = hook_files.RemoveFailed(
            (("reference-transaction", "deleted"),), (("pre-push", "stub"),),
            hook_files.RemoveError("read", "pre-push", None, None))
        with patch.object(hook_files, "remove_hooks", return_value=partial):
            code, out, err = self.call("remove", str(self.checkout))
        self.assertEqual(code, 1)
        self.assertEqual(out, "removed: reference-transaction (deleted)\n")
        self.assertIn("not finished: pre-push:", err)
        self.assertIn("error: read on pre-push: no error number available", err)
