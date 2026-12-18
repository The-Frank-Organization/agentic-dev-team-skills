"""Exercise the installed launcher in disposable accounts, including real Git hooks."""
import json
import os
from pathlib import Path
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from adapters import hook_files, seat_record
from relay_engine import account_layout as layout, account_paths, slips, version


TOOLS = Path(__file__).resolve().parents[2]


class LauncherTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.base / "account's home"
        self.home.mkdir()
        self.enterContext(patch.dict(os.environ, HOME=str(self.home)))
        self.enterContext(patch.object(account_paths, "account_home", return_value=str(self.home)))
        self.launcher = layout.launcher(self.home)
        self.folder = self.launcher.parent
        self.target = TOOLS / "adt"
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(("ADT_", "GIT_", "CLAUDE_", "CODEX_", "PYTHON"))}
        self.env.update(HOME=str(self.home), GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                        PYTHONPATH=os.pathsep.join((str(self.base), str(TOOLS))),
                        PYTHONDONTWRITEBYTECODE="1", XDG_RUNTIME_DIR=str(self.base))
        (self.base / "sitecustomize.py").write_text(
            "import os\ntry:\n"
            "    from relay_engine import account_paths\n"
            f"    account_paths.account_home = lambda: {str(self.home)!r}\n"
            "except BaseException:\n    os._exit(92)\n")

    def child(self, *args, mask=0o022):
        return subprocess.run(args, env=self.env, cwd=self.base, text=True, capture_output=True,
                              stdin=subprocess.DEVNULL, timeout=90, umask=mask)

    def install(self, *, mask=0o022, status=0):
        result = self.child(sys.executable, self.target, "engine", "install", mask=mask)
        self.assertEqual(result.returncode, status, result.stderr)
        if status:
            self.assertEqual(result.stdout, "")
            self.assertEqual(len(result.stderr.splitlines()), 1)
        else:
            self.assertEqual(result.stderr, "")
        return result

    def test_install_writes_launcher(self):
        result = self.install()
        line = (f"Installed {self.launcher} for Kit {version.KIT_VERSION} with Python "
                f"{sys.version.split()[0]}. It runs {self.target}.")
        self.assertEqual(result.stdout.splitlines(), [line, f"Add {self.folder} to PATH before you run adt."])
        for path in (layout.account_folder(self.home), self.folder, self.launcher):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700)
        self.assertEqual(self.child(self.launcher, "engine", "--help").returncode, 0)
        self.env["PATH"] = str(self.folder) + os.pathsep + self.env["PATH"]
        self.assertEqual(self.install().stdout.splitlines(), [line])

    def test_git_stub_reaches_launcher(self):
        for args in (("init", "-b", "topic"), ("config", "user.name", "Hook test"),
                     ("config", "user.email", "hook@example.invalid"), ("commit", "--allow-empty", "-m", "base")):
            self.child("git", *args).check_returncode()
        stub = self.base / ".git/hooks/reference-transaction"
        stub.write_bytes(hook_files.stub_text(stub.name))
        stub.chmod(0o700)
        self.env["CODEX_SESSION_ID"] = "fixture"
        seat_record.write("codex", "fixture", "test-seat", "fixture.implementer", "fixture", home=self.home)

        def refused(code):
            reply = self.child("git", "commit", "--allow-empty", "-m", "candidate")
            self.assertNotEqual(reply.returncode, 0)
            reason, remedy = slips.unavailable_words(code)
            self.assertIn(f"refused: {reason} ({code})\nnext: {remedy}; ask operator if you cannot\n", reply.stderr)

        refused("fault")
        self.install()
        refused("no-service")
        self.launcher.unlink()
        refused("fault")

    def copy(self, name):
        folder = self.base / name / "tools"
        shutil.copytree(TOOLS, folder, ignore=shutil.ignore_patterns("tests", "__pycache__", "fixtures"))
        self.target = folder / "adt"
        self.env["PYTHONPATH"] = os.pathsep.join((str(self.base), str(folder)))
        return folder

    def test_install_after_update_rewrites(self):
        first = self.copy("A")
        self.install()
        self.copy("B")
        self.install()
        self.assertIn(str(self.target), self.launcher.read_text())
        shutil.rmtree(first)
        self.child(self.launcher, "engine", "--help").check_returncode()

    def test_stale_target(self):
        self.copy("stale")
        self.install()
        self.target.unlink()
        before = self.launcher.read_bytes()
        result = self.child(self.launcher, "engine", "--help")
        self.assertEqual((result.returncode, result.stdout), (127, ""))
        self.assertEqual(result.stderr, f"adt: Cannot find {self.target}. Run python3 PATH/tools/adt engine install "
                         "from the current installation.\n")
        self.assertEqual(self.launcher.read_bytes(), before)

    def test_paths_with_space_and_quote(self):
        self.copy("Jack's copy")
        self.install()
        self.child(self.launcher, "engine", "--help").check_returncode()

    def test_forwarding_and_interpreter(self):
        self.copy("probe")
        # The installer can report a different spelling of the parent's interpreter path.
        record = self.base / "installer-python"
        with (self.base / "sitecustomize.py").open("a", encoding="utf-8") as startup:
            startup.write(
                "import sys\n"
                "from pathlib import Path\n"
                "if sys.argv[1:] == ['engine', 'install']:\n"
                f"    Path({str(record)!r}).write_text(sys.executable, encoding='utf-8')\n")
        self.install()
        interpreter = record.read_text(encoding="utf-8")
        target = shlex.quote(str(self.target.resolve()))
        self.assertEqual(self.launcher.read_text().splitlines()[-1],
                         f'exec {shlex.quote(interpreter)} {target} "$@"')

        self.target.write_text("import json,sys\nprint(json.dumps([sys.executable, *sys.argv[1:]]))\n")
        fake = self.base / "python3"
        fake.write_text("#!/bin/sh\nexit 89\n")
        fake.chmod(0o700)
        self.env["PATH"] = str(self.base) + os.pathsep + self.env["PATH"]
        args = ["", "two words", "line\nbreak", "*"]
        result = self.child(self.launcher, *args)
        result.check_returncode()
        probe, *forwarded = json.loads(result.stdout)
        self.assertTrue(os.path.samefile(probe, interpreter))
        self.assertEqual(forwarded, args)

    def test_no_store_made(self):
        self.install()
        self.assertFalse(layout.store_root(self.home).exists())
        self.assertFalse(self.home.joinpath(*layout.RUNTIME_COMPONENTS).exists())
        from relay_engine import owner_start, store_layout
        from relay_engine.tests.test_owner_start import PROJECT, synthetic_birth

        root = store_layout.production_root()
        self.assertEqual(root, layout.store_root(self.home))

        def authorize(selection):
            return SimpleNamespace(selection=selection, consume_production_birth=lambda *_: None)

        class LaunchReached(Exception):
            pass

        with patch.object(owner_start, "_run_child", side_effect=LaunchReached):
            with self.assertRaises(LaunchReached):
                owner_start.run_owner(root, PROJECT, initialize=True, project_name="example",
                                      bridge_port=None, authorize=authorize, launch=Mock(),
                                      birth_provider=synthetic_birth, show=Mock())
        self.assertTrue(store_layout.catalogue_path(root).is_file())
        self.child(self.launcher, "engine", "--help").check_returncode()

    def test_folder_modes(self):
        for mask in (0o022, 0o077, 0o277, 0o777):
            with self.subTest(mask=mask):
                try:
                    self.install(mask=mask)
                    self.assertEqual(stat.S_IMODE(self.folder.stat().st_mode), 0o700)
                    self.assertTrue(self.launcher.is_file())
                    self.assertEqual(stat.S_IMODE(self.launcher.stat().st_mode), 0o700)
                    inode = self.folder.stat().st_ino
                    self.install()
                    self.assertEqual(self.folder.stat().st_ino, inode)
                    self.folder.chmod(0o755)
                    self.install()
                    self.assertEqual(stat.S_IMODE(self.folder.stat().st_mode), 0o700)
                finally:
                    if self.folder.is_dir() and not self.folder.is_symlink():
                        self.folder.chmod(0o700)
                        shutil.rmtree(self.folder)

    def test_replaced_folder_refused(self):
        from adapters import launcher_install

        original = self.base / "original"
        chmod = os.chmod

        def swap_after_chmod(path, mode, **kwargs):
            chmod(path, mode, **kwargs)
            if Path(path) == self.folder and not original.exists():
                self.folder.rename(original)
                self.folder.mkdir(mode=0o700)
                chmod(self.folder, 0o700)

        with patch.object(launcher_install.os, "chmod", side_effect=swap_after_chmod):
            with self.assertRaises((OSError, ValueError)):
                launcher_install.install_launcher(self.home, target=self.target, interpreter=sys.executable)
        self.assertNotEqual(original.stat().st_ino, self.folder.stat().st_ino)
        for folder in (original, self.folder):
            self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)
            self.assertEqual(list(folder.iterdir()), [])

    def test_refusals(self):
        layout.ensure_account_folder(self.home)
        other = self.base / "other"
        other.mkdir()
        self.folder.symlink_to(other)
        self.install(status=1)
        self.assertEqual(list(other.iterdir()), [])
        self.folder.unlink()
        self.folder.mkdir(mode=0o700)
        referent = other / "file"
        referent.write_bytes(b"unchanged")
        self.launcher.symlink_to(referent)
        self.install(status=1)
        self.assertTrue(self.launcher.is_symlink())
        self.assertEqual(referent.read_bytes(), b"unchanged")
        self.launcher.unlink()
        self.launcher.mkdir()
        self.install(status=1)
        self.assertTrue(self.launcher.is_dir())
        self.launcher.rmdir()
        self.launcher.write_bytes(b"previous")
        self.folder.chmod(0o500)
        try:
            self.install(status=1)
            self.assertEqual(self.launcher.read_bytes(), b"previous")
        finally:
            self.folder.chmod(0o700)

    def test_foreign_owner_refused_before_change(self):
        from adapters import launcher_install

        self.install()
        before = self.launcher.read_bytes()
        for probe, entry in (("fstat", self.folder), ("stat", self.launcher)):
            info = entry.stat()
            foreign = SimpleNamespace(st_mode=info.st_mode, st_uid=info.st_uid + 1)
            with self.subTest(probe=probe), patch.object(launcher_install, "os", wraps=os) as calls:
                calls.O_DIRECTORY, calls.O_NOFOLLOW, calls.O_RDONLY = os.O_DIRECTORY, os.O_NOFOLLOW, os.O_RDONLY
                getattr(calls, probe).return_value = foreign
                with self.assertRaisesRegex(ValueError, "unexpected launcher"):
                    launcher_install.install_launcher(self.home, target=self.target, interpreter=sys.executable)
                calls.fchmod.assert_not_called()
                calls.replace.assert_not_called()
            self.assertEqual(self.launcher.read_bytes(), before)

    def test_old_interpreter_refused_before_write(self):
        from adapters.launcher_install import install_launcher

        with self.assertRaises(ValueError):
            install_launcher(self.home, target=self.target, interpreter=sys.executable, version_info=(3, 10))
        self.assertFalse(layout.account_folder(self.home).exists())
        code = """
from functools import partial
import runpy, sys
from adapters import launcher_install
launcher_install.install_launcher = partial(launcher_install.install_launcher, version_info=(3, 10))
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
"""
        reply = self.child(sys.executable, "-c", code, self.target, "engine", "install")
        self.assertEqual((reply.returncode, reply.stdout, len(reply.stderr.splitlines())), (1, "", 1))
        self.assertFalse(layout.account_folder(self.home).exists())

    def test_replace_is_atomic(self):
        from adapters import launcher_install

        self.install()
        self.launcher.write_bytes(b"previous")
        replace = os.replace

        def publish(source, destination, **options):
            if destination == layout.kit_interpreter(self.home).name:
                self.assertTrue((self.folder.parent / source).is_symlink())
                return replace(source, destination, **options)
            self.assertEqual(self.launcher.read_bytes(), b"previous")
            self.assertNotEqual((self.folder / source).read_bytes(), b"previous")
            replace(source, destination, **options)

        with patch.object(launcher_install.os, "replace", side_effect=publish) as observed:
            launcher_install.install_launcher(self.home, target=self.target, interpreter=sys.executable)
        self.assertEqual(observed.call_count, 2)
        self.assertNotEqual(self.launcher.read_bytes(), b"previous")

    def test_failed_replace_cleans_up(self):
        from adapters import launcher_install

        record = layout.kit_interpreter(self.home)
        other = self.base / 'other python'
        other.symlink_to(sys.executable)
        replace = os.replace
        for fail_at in (1, 2):
            with self.subTest(fail_at=fail_at):
                self.install()
                original = self.launcher.read_bytes()
                previous = record.readlink()
                calls = []

                def publish(source, destination, **options):
                    calls.append(destination)
                    if len(calls) == fail_at:
                        raise OSError("replace failed")
                    replace(source, destination, **options)

                def install_other():
                    launcher_install.install_launcher(self.home, target=self.target, interpreter=str(other))

                with patch.object(launcher_install.os, "replace", side_effect=publish):
                    with self.assertRaisesRegex(OSError, "replace failed"):
                        install_other()
                self.assertEqual(calls, [record.name, self.launcher.name][:fail_at])
                self.assertEqual(set(record.parent.iterdir()), {record, self.folder})
                self.assertEqual(list(self.folder.iterdir()), [self.launcher])
                self.assertEqual(self.launcher.read_bytes(), original)
                # Each replacement is atomic. The record is published first.
                self.assertEqual(record.readlink(), previous if fail_at == 1 else other)
                install_other()
                self.assertEqual(record.readlink(), other)
                self.assertEqual(self.launcher.read_text(), launcher_install._script(self.target, str(other)))


class InterpreterRecordTests(unittest.TestCase):
    def setUp(self):
        from adapters.launcher_install import install_launcher
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.link = layout.account_folder(self.home) / 'kit-python'
        self.install = lambda python: install_launcher(self.home, target=TOOLS / 'adt', interpreter=python)

    def test_InstallWritesInterpreterRecord(self):
        self.install(sys.executable)
        self.assertTrue(self.link.is_symlink())
        self.assertEqual(self.link.readlink(), Path(sys.executable))
        self.assertEqual(stat.S_IMODE(self.link.parent.stat().st_mode), 0o700)
        other = self.home / 'new python'
        other.symlink_to(sys.executable)
        self.install(str(other))
        self.assertEqual(self.link.readlink(), other)

    def test_InstallRefusesForeignEntries(self):
        launcher = self.install(sys.executable)
        original = launcher.read_bytes()
        self.link.unlink(missing_ok=True)
        for create in (self.link.touch, self.link.mkdir):
            create()
            with self.assertRaises(ValueError):
                self.install('/different')
            self.assertEqual(launcher.read_bytes(), original)
            if self.link.is_dir():
                self.link.rmdir()
            else:
                self.assertEqual(self.link.read_bytes(), b'')
                self.link.unlink()
        self.link.symlink_to(sys.executable)
        launcher.unlink()
        launcher.symlink_to('/missing')
        with self.assertRaises(ValueError):
            self.install('/different')
        self.assertEqual(self.link.readlink(), Path(sys.executable))
        self.assertEqual(launcher.readlink(), Path('/missing'))
