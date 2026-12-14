"""Restart a guarded store after a real foreground child disappears."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, ExitStack
from dataclasses import replace
from hashlib import sha256
import json
import sqlite3
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from uuid import UUID

from relay_engine import lifecycle_paths as paths
from relay_engine.tests import owner_home
from relay_engine import approval_seal, operator_terminal, owner_start as owner, store_layout as layout
from relay_engine.tests import test_owner_start as signed, test_api_service as service_tests

P = signed.PROJECT
Q = str(UUID(int=3))
Guard = layout.IncumbentGuard

setUpModule = owner_home.guard_module


def child():
    from relay_engine import adt_cli, api_service
    import threading

    folder, pub, kind, *command = sys.argv[1:]
    base = Path(folder)
    serve = api_service.ApiService.serve_forever
    retire = Guard.retire
    arm = Guard.arm

    def arm_then_exit(guard, *args, **kwargs):
        arm(guard, *args, **kwargs)
        os._exit(75)

    def timed(guard, *args, **kwargs):
        result = retire(guard, *args, **kwargs)
        (base / 'retired').write_text(str(time.monotonic_ns()))
        if (base / 'drop').exists():
            os._exit(0)  # Simulate owner pipe loss after the actual idle publication.
        return result

    def serving(service, *args, **kwargs):
        def joins():
            for project in ((P, Q) if kind == 'production' else (P,)):
                service_tests.wait_for_served(service, project)
            (base / 'serving').write_text(str(os.getpid()))
            (base / 'serving').replace(base / 'served')
            if (base / 'exit-75').exists():
                while not (base / 'exit-now').exists():
                    time.sleep(.01)
                os._exit(75)
        threading.Thread(target=joins, daemon=True).start()
        return serve(service, *args, **kwargs)

    with ExitStack() as stack:
        stack.enter_context(patch.object(api_service.ApiService, 'serve_forever', serving))
        stack.enter_context(patch.object(Guard, 'retire', timed))
        if (base / 'cut-arm').exists():
            stack.enter_context(patch.object(Guard, 'arm', arm_then_exit))
        if kind == 'production':
            stack.enter_context(owner_home.selected(base))
            key = signed.installed_key(Path(pub), None)
            stack.enter_context(patch.object(layout, 'production_root', return_value=base / '.adt' / 'store'))
            stack.enter_context(patch.object(approval_seal, 'production_root', return_value=base / 'seal'))
            stack.enter_context(patch.object(operator_terminal, '_installed_key', return_value=key))
        if '--bridge-port' in command:
            import runpy

            setup = runpy.run_path(str(Path(__file__).resolve().parents[2] / 'adt'))['_queue_notifier']
            if (base / 'no-host').exists():
                stack.enter_context(patch.dict(setup.__globals__, _notifier_eligible=lambda *_: False))
            return adt_cli.main(command, queue_notifier=setup)
        return adt_cli.main(command)


class Restart(unittest.TestCase):
    setUpClass = classmethod(signed.OwnerStartTests.setUpClass.__func__)
    sign = signed.OwnerStartTests.sign

    def setUp(self):
        home, _ = service_tests.runtime_home(self)
        owner_home.fixture(self, home)
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory(dir='/tmp'))).resolve()
        self.enterContext(patch.dict(os.environ, TMPDIR=str(self.folder)))
        self.select_root(self.folder / 'store')
        with owner._receipt_directory(self.root, create=True):
            pass
        self.seal = self.folder / 'seal'
        self.served = self.folder / 'served'
        self.retired = self.folder / 'retired'
        self.children = []
        self.retained = None
        self.recovery_retained = None
        retain = owner._retain_selected_receipt
        publish = Guard._publish_idle_frame

        def timed_retain(*args, **kwargs):
            retain(*args, **kwargs)
            self.retained = time.monotonic_ns()
            if layout._decode_idle_receipt(args[2])[1].kind == 'recovery':
                self.recovery_retained = self.retained

        def timed_publish(guard, expected, idle):
            result = publish(guard, expected, idle)
            if idle.disposition.kind == 'recovery' and self.recovery_retained is not None:
                print('retention to idle ns', time.monotonic_ns() - self.recovery_retained, flush=True)
            return result

        self.enterContext(patch.object(owner, '_retain_selected_receipt', timed_retain))
        self.enterContext(patch.object(Guard, '_publish_idle_frame', timed_publish))
        self.production = False
        self.projects = [P]
        self.enterContext(patch.object(operator_terminal, '_installed_key', return_value=self.raw_key))

    def select_root(self, root):
        self.root = root
        self.receipt = self.folder / '.adt-owner' / 'receipts' / owner._receipt_name(root, P)
        self.pending = self.receipt.with_suffix('.receipt.pending')

    def birth(self, selection, consume):
        frame = signed.synthetic_birth(selection, consume)
        with closing(layout.open_ledger(self.root, Q, create=True)) as db, db:
            db.execute('INSERT INTO projects(id,name,created_at) VALUES (?,?,1)', (Q, 'Second')).close()
        layout.ledger_path(self.root, Q).chmod(0o600)
        with closing(layout.open_catalogue(self.root)) as db, db:
            layout.reserve_project(db, Q, 'Second', 2)
            layout.activate_project(db, Q)
        service_tests._bind_serve_ledgers(self.root, self.seal)
        return frame

    def files(self):
        return [layout.catalogue_path(self.root), *(layout.ledger_path(self.root, p) for p in self.projects)]

    def check_files(self, killed):
        for path in self.files():
            suffixes = [s for s in ('-wal', '-shm', '-journal') if Path(str(path) + s).exists()]
            print(path, suffixes, flush=True)
            self.assertEqual(suffixes, ['-wal', '-shm'] if killed else [])

    def authorize(self, selection):
        return owner.authorize_owner_start(selection, owner.NativeIdentity.current(),
                                           prove=self.sign, show=lambda _: None)

    def start(self, *, initialize=False, kill=False, bridge_port=None):
        self.served.unlink(missing_ok=True)
        self.retired.unlink(missing_ok=True)
        observers = []

        def finish(process):
            try:
                end = time.monotonic() + 20
                while not self.served.exists() and time.monotonic() < end and process.poll() is None:
                    time.sleep(.01)
                self.assertEqual(self.served.read_text(), str(process.pid))
                print('served', self.projects, process.pid, flush=True)
                if kill == 75:
                    (self.folder / 'exit-now').touch()
                elif kill:
                    process.kill()
                else:
                    process.terminate()
            except BaseException:
                if process.poll() is None:
                    process.kill()
                raise

        def launch(command, **options):
            if not initialize:
                self.check_files(False)
            mode = 'production' if self.production else 'isolated'
            script = 'from relay_engine.tests.test_arm_recovery import child; raise SystemExit(child())'
            process = subprocess.Popen([sys.executable, '-B', '-c', script, str(self.folder),
                                        str(self.pub), mode, *command], **options)
            self.children.append(process)
            if self.production:
                observers.append(pool.submit(finish, process))
            return process

        def show(line):
            if Path(line).name == 'ready.json':
                finish(self.children[-1])

        options = dict(initialize=initialize, project_name='example' if initialize else None,
                       launch=launch, show=show, bridge_port=bridge_port)
        with ThreadPoolExecutor(max_workers=1) as pool:
            try:
                if self.production:
                    status = owner.run_owner(self.root, P, authorize=self.authorize,
                                             birth_provider=self.birth, **options)
                else:
                    status = owner.run_isolated(self.root, P, seal_root=self.seal, **options)
                self.assertEqual(status, 0)
                print('retire to retention ns', self.retained - int(self.retired.read_text()), flush=True)
            finally:
                for observation in observers:
                    observation.result()

    def fence(self, production=False, exit75=False):
        if exit75:
            (self.folder / 'exit-75').touch()
        if production:
            self.production = True
            self.projects.append(Q)
            self.select_root(self.folder / '.adt' / 'store')
            owner_home.fixture(self, self.folder)
            self.enterContext(patch.object(layout, 'production_root', return_value=self.root))
            self.enterContext(patch.object(approval_seal, 'production_root', return_value=self.seal))
        with self.assertRaisesRegex(owner.StartupRefused, '^retirement-incomplete$'):
            self.start(initialize=True, kill=75 if exit75 else True)
        self.assertEqual(self.children[-1].returncode, 75 if exit75 else -signal.SIGKILL)
        (self.folder / 'exit-75').unlink(missing_ok=True)
        self.check_files(True)
        with Guard.acquire(self.root) as guard:
            self.arm = guard.read()
        self.assertEqual(self.arm.phase, 'armed')
        self.assertEqual(self.arm.owner.purpose, 'engine')
        self.assertEqual(self.arm.owner.view, paths.native_view())
        self.frame = owner._read_selected_receipt(self.root, P)

    def restart(self):
        self.start()
        self.check_files(False)
        with closing(layout._immutable_incumbent_read(layout.catalogue_path(self.root))) as db:
            self.assertEqual({row[0] for row in db.execute('SELECT project_id FROM project_routes')},
                             set(self.projects))
        for project in self.projects:
            with closing(layout._immutable_incumbent_read(layout.ledger_path(self.root, project))) as db:
                self.assertEqual(db.execute('SELECT id FROM projects').fetchall(), [(project,)])
        self.start()

    def test_hard_stop_after_identity_recovers(self):
        # Cut the service immediately after it writes its engine identity.
        (self.folder / 'cut-arm').touch()
        with self.assertRaisesRegex(owner.StartupRefused, 'retirement-incomplete'):
            self.start(initialize=True)
        self.assertEqual(self.children[0].returncode, 75)
        with Guard.acquire(self.root) as guard:
            self.assertEqual(guard.read().owner.purpose, 'engine')
        (self.folder / 'cut-arm').unlink()
        self.start()

    def test_builtin_arm_clears_after_owner_death(self):
        with self.assertRaisesRegex(owner.StartupRefused, '^retirement-incomplete$'):
            self.start(initialize=True, bridge_port=0, kill=True)
        self.assertEqual(self.children[-1].returncode, -signal.SIGKILL)
        with Guard.acquire(self.root) as guard:
            armed = guard.read()
        self.assertEqual(armed.phase, 'armed')
        self.assertEqual(armed.owner.notifier, 'builtin')
        self.start(bridge_port=0)
        self.assertIsNotNone(self.recovery_retained)
        self.check_files(False)

    def test_bridge_without_custodian_records_off(self):
        (self.folder / 'no-host').touch()
        self.start(initialize=True, bridge_port=0)
        _, proof = layout._decode_idle_receipt(self.receipt.read_bytes())
        self.assertEqual(proof.kind, 'retirement')
        self.assertEqual(json.loads(proof.evidence)['arm']['owner']['notifier'], 'off')

    def test_isolated_kill(self):
        self.fence()
        self.restart()

    def test_production_kill_two_projects(self):
        self.fence(True)
        self.restart()

    def direct_clear(self, retain):
        with Guard.acquire(self.root) as guard:
            seen = layout.AbandonedOwnerObservation(guard.acquisition_token(self.arm),
                                                    'absent', sha256(self.frame).hexdigest())
            return guard.clear_abandoned(self.arm, seen, retain=retain)

    def unchanged(self):
        with Guard.acquire(self.root) as guard:
            self.assertEqual(guard.read(), self.arm)
        self.assertEqual(owner._read_selected_receipt(self.root, P), self.frame)

    def test_idle_without_delivery(self):
        self.production = True
        self.projects.append(Q)
        self.select_root(self.folder / '.adt' / 'store')
        owner_home.fixture(self, self.folder)
        self.enterContext(patch.object(layout, 'production_root', return_value=self.root))
        self.enterContext(patch.object(approval_seal, 'production_root', return_value=self.seal))
        (self.folder / 'drop').touch()
        with self.assertRaisesRegex(owner.StartupRefused, 'retirement-incomplete'):
            self.start(initialize=True)
        self.assertTrue(self.retired.exists())
        previous = self.receipt.read_bytes()
        with Guard.acquire(self.root) as guard:
            idle = guard.read()
        self.assertEqual(idle.phase, 'idle')
        self.assertNotEqual(layout._decode_idle_receipt(previous)[0], idle)
        # Supply only the fixture account directory. The CLI performs real intake.
        script = """
import os, pwd, runpy, sys
home = sys.argv.pop(1)
lookup = pwd.getpwuid
def fixture(uid):
    row = lookup(uid)
    return pwd.struct_passwd((*row[:5], home, row.pw_shell)) if uid == os.getuid() else row
pwd.getpwuid = fixture
from relay_engine import account_paths
account_paths.account_home = lambda: home
sys.argv.pop(0)
runpy.run_path(sys.argv[0], run_name='__main__')
"""
        adt = Path(__file__).resolve().parents[2] / 'adt'
        result = subprocess.run([sys.executable, '-B', '-c', script, str(self.folder), str(adt),
                                 'engine', 'run', '--store-root', str(self.root), '--project-id', P],
                                capture_output=True, text=True, timeout=15)
        print('L31', result.returncode, result.stderr, flush=True)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stderr, 'adt engine run: The selected Store could not be served (incumbent-changed).\n')
        self.assertEqual(self.receipt.read_bytes(), previous)
        with Guard.acquire(self.root) as guard:
            self.assertEqual(guard.read(), idle)

    def test_restart_different_linux_view(self):
        self.fence()
        self.assertTrue(self.arm.owner.view)
        self.assertEqual(self.children[-1].returncode, -signal.SIGKILL)
        record = self.root / layout._INCUMBENT
        before = record.read_bytes(), self.receipt.read_bytes()
        observe = paths.observe_owner

        def different_reader(stopped):
            self.assertEqual(stopped, self.arm.owner)
            with (patch.object(sys, 'platform', 'linux'),
                  patch.object(paths, '_native_boot', return_value=stopped.boot),
                  patch.object(paths, 'native_view', return_value='different') as view,
                  patch.object(os, 'kill', side_effect=AssertionError('probed another view')) as probe):
                result = observe(stopped)
                view.assert_called_once_with()
                probe.assert_not_called()
                return result

        with patch.object(paths, 'observe_owner', side_effect=different_reader) as called:
            with self.assertRaisesRegex(layout.LayoutFault, '^owner-unknown$'):
                self.start()
            called.assert_called_once_with(self.arm.owner)
        self.assertEqual((record.read_bytes(), self.receipt.read_bytes()), before)

    def test_live_owner_keeps_its_arm(self):
        self.fence()
        self.arm = replace(self.arm, owner=replace(self.arm.owner, pid=os.getpid(),
                           birth=owner.NativeIdentity.current().birth))
        (self.root / layout._INCUMBENT).write_bytes(layout._canonical_frame(layout.asdict(self.arm)))
        with self.assertRaisesRegex(layout.LayoutFault, 'owner-live'):
            self.start()
        self.unchanged()
        with Guard.acquire(self.root):
            with self.assertRaisesRegex(owner.StartupRefused, '^receipt-unproved$') as blocked:
                self.start()
            self.assertIsInstance(blocked.exception.__cause__, layout.LayoutFault)
            self.assertEqual(blocked.exception.__cause__.cause, 'store-locked')
        self.unchanged()

    def test_no_sidecars_read_only(self):
        self.fence()
        for path in self.files():
            with closing(sqlite3.connect(path)) as db:
                db.execute('PRAGMA wal_checkpoint(TRUNCATE)').close()
        self.check_files(False)
        connect = sqlite3.connect

        def check(database, **kwargs):
            self.assertIn('mode=ro', database)
            return connect(database, **kwargs)

        with patch.object(sqlite3, 'connect', check):
            self.assertEqual(self.direct_clear(lambda *_: None)[0].phase, 'idle')

    def test_direct_clear_all_ledgers(self):
        self.fence(True)
        self.direct_clear(lambda *_: self.check_files(False))

    def locator_refusal(self, kind):
        self.fence()
        path = self.root / paths._LIVE_LOCATOR
        other = self.folder / 'other'
        if kind == 'payload':
            data = json.loads(path.read_bytes())
            data['arm']['owner']['pid'] += 1
            path.write_bytes(layout._canonical_frame(data))
        elif kind == 'legacy':
            record = self.root / layout._INCUMBENT
            data = json.loads(record.read_bytes())
            del data['owner']['purpose'], data['owner']['view']
            record.write_bytes(layout._canonical_frame(data))
            self.arm = Guard._parse_record(record.read_bytes())
        elif kind == 'symlink':
            path.rename(other)
            path.symlink_to(other)
        elif kind == 'hardlink':
            os.link(path, other)
        elif kind == 'replacement':
            other.touch(mode=0o600)
            other.write_bytes(path.read_bytes())
        original = path.lstat().st_ino
        expected = other.stat().st_ino if kind == 'replacement' else original
        frame = path.read_bytes()
        fstat = os.fstat

        def replace_open_file(fd):
            info = fstat(fd)
            if kind == 'replacement' and info.st_ino == original and other.exists():
                other.replace(path)
            return info

        with patch.object(os, 'fstat', replace_open_file):
            with self.assertRaisesRegex(layout.LayoutFault, 'locator-mismatch') as caught:
                self.direct_clear(lambda *_: self.fail('retained'))
        self.assertEqual(caught.exception.path, path)
        self.assertEqual(path.lstat().st_ino, expected)
        self.assertEqual(path.read_bytes(), frame)
        self.unchanged()

    def test_locator_legacy_divergence(self):
        self.locator_refusal('legacy')

    def test_locator_payload(self):
        self.locator_refusal('payload')

    def test_locator_replacement(self):
        self.locator_refusal('replacement')

    def test_locator_symlink(self):
        self.locator_refusal('symlink')

    def test_locator_hardlink(self):
        self.locator_refusal('hardlink')

    def test_busy_reader(self):
        self.fence()
        script = """
import sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute("BEGIN")
db.execute("SELECT * FROM projects").fetchall()
print("reading", flush=True)
sys.stdin.read()
db.close()
"""
        with subprocess.Popen([sys.executable, '-B', '-c', script, str(self.files()[1])],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE) as reader:
            try:
                self.assertEqual(reader.stdout.readline(), b'reading\n')
                # Pin an earlier snapshot across a committed write, even on
                # a newly opened WAL with no outstanding frames.
                with closing(sqlite3.connect(self.files()[1])) as db, db:
                    db.execute("UPDATE projects SET name='busy' WHERE id=?", (P,)).close()
                with self.assertRaisesRegex(layout.LayoutFault, 'sidecar-busy'):
                    self.direct_clear(lambda *_: self.fail('retained'))
                self.unchanged()
            finally:
                reader.stdin.close()

    def test_damaged_page(self):
        self.fence()
        # Force a page-header fault in the main file, not a WAL-shadowed page.
        with closing(sqlite3.connect(self.files()[1])) as db:
            db.execute('PRAGMA wal_checkpoint(TRUNCATE)').close()
        with self.files()[1].open('r+b') as ledger:
            ledger.write(b'bad header')
        self.files()[1].with_name('ledger.sqlite3-wal').touch(mode=0o600)
        with self.assertRaisesRegex(layout.LayoutFault, 'integrity-failed'):
            self.direct_clear(lambda *_: self.fail('retained'))
        self.unchanged()

    def test_sidecar_unrecovered(self):
        self.fence()
        journal = Path(str(self.files()[1]) + '-journal')
        journal.touch(mode=0o600)
        with self.assertRaisesRegex(layout.LayoutFault, 'sidecar-unrecovered') as caught:
            self.direct_clear(lambda *_: self.fail('retained'))
        self.assertEqual(caught.exception.path, self.files()[1])
        self.assertTrue(journal.exists())
        self.unchanged()

    def test_isolated_recovery_refuses_production_root(self):
        self.fence(True)
        with self.assertRaisesRegex(owner.StartupRefused, 'wrong-kind'):
            owner.run_isolated(self.root, P, initialize=False, project_name=None,
                               seal_root=self.seal, launch=self.fail, show=self.fail)
        self.unchanged()

    def signed_controls(self):
        original = owner.SignedStartup.consume_recovery
        for reason in ('startup_expired', 'startup_owner', 'startup_selection', 'startup-stopped', 'startup_used'):
            def inject(attempt, arm, token, write):
                with ExitStack() as stack:
                    if reason == 'startup_expired':
                        stack.enter_context(patch.object(owner, '_clock_ns', return_value=2**63))
                    elif reason == 'startup_owner':
                        stack.enter_context(patch.object(owner.NativeIdentity, 'current', return_value=None))
                    elif reason == 'startup_selection':
                        stack.enter_context(patch.object(owner, '_selection_identity', return_value=(0, 1)))
                    elif reason == 'startup-stopped':
                        os.kill(os.getpid(), signal.SIGTERM)
                    else:
                        original(attempt, arm, token, self.receipt.read_bytes)
                    return original(attempt, arm, token, write)

            record = self.root / layout._INCUMBENT
            snapshot = lambda: (record.read_bytes(), self.receipt.read_bytes(),
                                self.pending.read_bytes() if self.pending.exists() else None)
            before = snapshot()
            with patch.object(owner.SignedStartup, 'consume_recovery', inject):
                with self.assertRaisesRegex(owner.StartupRefused, reason):
                    self.start()
            self.assertEqual(snapshot(), before)

    def test_clear_abandoned_after_exit_75(self):
        self.fence(exit75=True)
        self.start()

    def test_production_recovery_after_exit_75(self):
        self.fence(True, exit75=True)
        self.signed_controls()
        self.start()

    def interrupt(self, after):
        publish = Guard._publish_idle_frame

        def crash(guard, *args):
            if after:
                publish(guard, *args)
            raise InterruptedError('publication')

        with patch.object(Guard, '_publish_idle_frame', crash):
            with self.assertRaisesRegex(InterruptedError, 'publication'):
                self.start()

    def marker(self, data):
        self.pending.touch(mode=0o600)
        self.pending.write_bytes(data)

    def test_recovery_crash_before_publish(self):
        self.fence(True)
        self.interrupt(False)
        self.start()

    def test_recovery_crash_after_publish(self):
        self.fence(True)
        self.interrupt(True)
        self.start()

    def interrupt_replacement(self, after):
        replace_file = os.replace

        class LostPower(BaseException):
            pass

        replaced = False
        sync = os.fsync

        def interrupt(source, dest, **kwargs):
            nonlocal replaced
            if dest == self.receipt.name:
                if not after:
                    raise LostPower()
                replaced = True
            return replace_file(source, dest, **kwargs)

        def interrupt_sync(fd):
            if replaced:
                raise LostPower()
            return sync(fd)

        with patch.object(os, 'replace', interrupt), patch.object(os, 'fsync', interrupt_sync):
            with self.assertRaises(LostPower):
                self.start()
        self.assertEqual(self.pending.read_bytes(), self.frame)
        self.assertEqual(self.receipt.read_bytes() != self.frame, after)

    def test_pending_before_replacement(self):
        self.fence(True)
        self.interrupt_replacement(False)
        self.start()
        self.assertFalse(self.pending.exists())

    def test_unrelated_pending_refuses(self):
        self.fence(True)
        self.interrupt(False)
        # A valid receipt for this same store that is not the predecessor.
        idle, proof = layout._decode_idle_receipt(self.frame)
        unrelated = replace(proof, evidence=proof.evidence + b' ')
        other = layout._encode_idle_receipt(replace(idle, disposition=unrelated.summary()), unrelated)
        self.marker(other)
        with self.assertRaisesRegex(owner.StartupRefused, 'receipt-retention-unproved'):
            self.start()
        self.assertEqual(self.pending.read_bytes(), other)

    def test_pending_after_replacement(self):
        self.fence(True)
        self.interrupt_replacement(True)
        self.start()
        self.assertFalse(self.pending.exists())

    def test_pending_idle_after_recovery_restarts(self):
        self.fence(True)
        self.interrupt(True)
        self.marker(self.receipt.read_bytes())
        with self.assertRaisesRegex(owner.StartupRefused, 'receipt-retention-unproved'):
            self.start()
        self.assertEqual(self.pending.read_bytes(), self.receipt.read_bytes())
        self.marker(self.frame)
        self.signed_controls()
        self.start()
        self.assertFalse(self.pending.exists())

    def test_ambiguous_pending_refuses(self):
        self.fence()
        self.marker(b'bad')
        with self.assertRaisesRegex(owner.StartupRefused, 'receipt-retention-unproved'):
            self.start()
        self.assertEqual(self.pending.read_bytes(), b'bad')
        self.assertEqual(self.receipt.read_bytes(), self.frame)

    def test_child_refusal_after_clear(self):
        self.fence(True)
        with patch.object(owner, '_run_child', side_effect=owner.StartupRefused('child-refused')):
            with self.assertRaisesRegex(owner.StartupRefused, 'child-refused'):
                self.start()
        self.start()

    def test_each_fenced_path_recovers(self):
        self.fence()
        for failure in ('live', 'unknown'):
            with patch.object(paths, 'observe_owner', return_value=failure):
                with self.assertRaisesRegex(layout.LayoutFault, 'owner-' + failure):
                    self.start()
            self.unchanged()
        self.start()

    def test_legacy_engine_arm_clears(self):
        self.fence()
        file = self.root / layout._INCUMBENT
        raw = json.loads(file.read_bytes())
        del raw['owner']['purpose'], raw['owner']['view']
        locator = self.root / paths._LIVE_LOCATOR
        data = json.loads(locator.read_bytes())
        data['arm'] = raw
        locator.write_bytes(layout._canonical_frame(data))
        file.write_bytes(layout._canonical_frame(raw))
        if sys.platform == 'linux':
            with self.assertRaisesRegex(layout.LayoutFault, 'owner-unknown'):
                self.start()
            self.assertEqual(file.read_bytes(), layout._canonical_frame(raw))
            self.assertEqual(self.receipt.read_bytes(), self.frame)
            raw['owner']['boot'] = Q
            locator.write_bytes(layout._canonical_frame(data))
            file.write_bytes(layout._canonical_frame(raw))
        self.start()

    def test_launch_must_match_recovery(self):
        self.fence(True)
        selection = owner.StartSelection.checked(self.root, self.arm.store, P, initialize=False,
                                                 project_name=None, bridge_port=None)
        attempt = self.authorize(selection)
        with Guard.acquire(self.root) as guard:
            token = guard.acquisition_token(self.arm)
            attempt.consume_recovery(self.arm, token, self.receipt.read_bytes)
        with self.assertRaisesRegex(owner.StartupRefused, 'receipt-unproved'):
            attempt.spawn(self.fail, receipt=b'other')

    def test_supplied_notifier_arm_refused(self):
        self.fence()
        for mode in ('configured', 'supplied', 'unknown'):
            self.arm = replace(self.arm, owner=replace(self.arm.owner, notifier=mode))
            (self.root / layout._INCUMBENT).write_bytes(layout._canonical_frame(layout.asdict(self.arm)))
            with self.assertRaisesRegex(layout.LayoutFault, 'notifier-unresolved'):
                self.start()
            self.unchanged()


class CustodyAfterDeath(unittest.TestCase):
    """Keep the control peer for observation while the sole gate writer dies."""

    def test_dead_engine_gate_refuses_new_claim(self):
        self.exercise('after')

    def test_won_continuation_posts_once(self):
        self.exercise('won')

    def test_dead_engine_custodian_ends_child(self):
        self.exercise('running')

    def exercise(self, phase):
        import runpy
        import socket

        tool = Path(__file__).resolve().parents[2] / 'adt'
        adt = runpy.run_path(str(tool))
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        store = base / 'store'
        store.mkdir()
        (store / 'marker').write_bytes(b'unchanged')
        reader, writer = os.pipe()
        os.set_blocking(reader, False)
        left, right = socket.socketpair()
        self.addCleanup(left.close)
        self.addCleanup(right.close)
        left.settimeout(20)
        control = adt['_Control'](left)
        self.addCleanup(control.close)

        def reap(proc):
            if proc.poll() is None:
                proc.kill()
            proc.wait()

        # Use real pipe EOF, SIGKILL and custodian code. Only the display
        # operation is controlled. A stalled gate watcher cannot permit issue.
        script = """
from pathlib import Path
import runpy, sys, time
tool, phase, gate, peer = sys.argv[1:]
sys.path.insert(0, str(Path(tool).parent))
adt = runpy.run_path(tool)
g = adt['_custody_loop'].__globals__
claim = g['_claimed_call']
def display(argv):
    if phase == 'won':
        Path('claimed').touch()
        while not Path('resume').exists():
            time.sleep(.01)
    with open('posts', 'a') as log:
        print(argv[1], file=log)
    return 'delivered'
def observed(fd, cancelled, argv, issue):
    if phase == 'running':
        code = "import os,time,pathlib; pathlib.Path('pid').write_text(str(os.getpid())); time.sleep(60)"
        child = claim(fd, cancelled, [sys.executable, '-c', code], issue)
        return child
    return claim(fd, cancelled, argv, display)
g['_claimed_call'] = observed
raise SystemExit(adt['_custodian'](int(gate), int(peer), 'old', None))
"""
        try:
            engine = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(90)'],
                                      pass_fds=(writer,))
            self.addCleanup(reap, engine)
            worker = subprocess.Popen([sys.executable, '-B', '-c', script, str(tool),
                                       phase, str(reader), str(right.fileno())],
                                      cwd=base, pass_fds=(reader, right.fileno()))
            self.addCleanup(reap, worker)
        finally:
            os.close(writer)
            os.close(reader)
            right.close()
        self.assertEqual(control.receive()['kind'], 'ready')

        def offer(number):
            ticket = [number, 'fixture', 1]
            control.send({'kind': 'offer', 'epoch': 'old', 'ticket': ticket,
                          'argv': [adt['_builtin_notifier'](), 'one']})
            return ticket

        def result(ticket, outcome):
            message = control.receive()
            self.assertEqual(message, {'ticket': ticket, 'epoch': 'old', 'outcome': outcome})
            if outcome != 'unknown':
                control.send({'kind': 'settled', 'epoch': 'old', 'ticket': ticket})
            return message

        if phase != 'after':
            first = offer(1)
            marker = base / ('pid' if phase == 'running' else 'claimed')
            limit = time.monotonic() + 20
            while not marker.exists() or (phase == 'running' and not marker.stat().st_size):
                self.assertIsNone(worker.poll())
                self.assertLess(time.monotonic(), limit, phase)
                time.sleep(.01)
        engine.kill()
        self.assertEqual(engine.wait(), -signal.SIGKILL)
        if phase == 'running':
            result(first, 'unknown')
            with self.assertRaises(ProcessLookupError):
                os.kill(int(marker.read_text()), 0)
        else:
            if phase == 'won':
                (base / 'resume').touch()
                message = result(first, 'delivered')
                # Even a misrouted old result with the same ticket cannot
                # settle an offer in a new epoch.
                from unittest.mock import Mock
                successor = object.__new__(adt['_NotifierCustodian'])
                successor._epoch = 'new'
                successor._number = 0
                successor._ticket = None
                successor._disabled = False
                successor._stopping = lambda: False
                successor._channel = Mock()
                successor._channel.receive.return_value = message
                with self.assertRaises(adt['NotifierIssueUnavailable']):
                    successor.offer(Mock(item_id='fixture', revision=1), ['one'])
                self.assertTrue(successor._disabled)
            result(offer(2), 'refused')
        left.shutdown(socket.SHUT_WR)
        self.assertEqual(worker.wait(timeout=20), 75 if phase == 'running' else 0)
        posts = base / 'posts'
        self.assertEqual(posts.read_text().splitlines() if posts.exists() else [],
                         ['one'] if phase == 'won' else [])
        self.assertEqual({p.name: p.read_bytes() for p in store.iterdir()}, {'marker': b'unchanged'})


class StartupNotifier(unittest.TestCase):
    def test_epoch_checked_before_ack(self):
        native = owner.NativeIdentity.current()
        for port, program, allowed in ((None, None, {'off'}), (0, None, {'off', 'builtin'}),
                                       (1, '/test/terminal-notifier', {'off', 'supplied'})):
            for kind in ('off', 'builtin', 'supplied', 'configured', 'unknown'):
                identity = layout._IncumbentOwner(P, *native, '/runtime', kind, 'engine', paths.native_view())
                witness = owner.ChildEpochWitness((1, 2), (1, 3), P, Q, identity)
                frame = owner._epoch_frame(witness)
                with (self.subTest(port=port, program=program, kind=kind),
                      patch.object(owner, '_require_child', return_value=native),
                      patch.object(owner, '_read_frame', return_value=frame),
                      patch.object(owner, '_send_frame') as send):
                    def read():
                        return owner.read_child_epoch(None, None, deadline=time.monotonic() + 5,
                                                      bridge_port=port, terminal_notifier=program)

                    if kind in allowed:
                        self.assertEqual(read(), witness)
                        send.assert_called_once()
                    else:
                        with self.assertRaisesRegex(owner.StartupRefused, '^startup_witness$'):
                            read()
                        send.assert_not_called()


class Observation(unittest.TestCase):
    def test_native_observation(self):
        pid, birth, boot = owner.NativeIdentity.current()
        arm = layout._IncumbentOwner(P, pid, birth, boot, '/runtime', 'off', 'engine', paths.native_view())
        self.assertIsNotNone(arm.view)
        self.assertEqual(paths.observe_owner(arm), 'live')
        self.assertEqual(paths.observe_owner(replace(arm, birth='1')), 'birth_differs')
        self.assertEqual(paths.observe_owner(replace(arm, boot=Q)), 'boot_differs')
        child_process = subprocess.run([sys.executable, '-B', '-c', 'import os;print(os.getpid())'],
                                       capture_output=True, check=True)
        self.assertEqual(paths.observe_owner(replace(arm, pid=int(child_process.stdout))), 'absent')

    def test_owner_observation_linux(self):
        arm = layout._IncumbentOwner(P, 123, '1', P, '/r', 'off', 'engine', 'view')
        with (patch.object(sys, 'platform', 'linux'), patch.object(paths, '_native_boot', return_value=P),
              patch.object(paths, 'native_view', return_value='view'),
              patch.object(os, 'kill', side_effect=PermissionError(1, 'not permitted')),
              patch.object(paths, '_linux_birth', side_effect=FileNotFoundError()) as birth):
            self.assertEqual(paths.observe_owner(arm), 'unknown')
            birth.assert_called_once_with(arm.pid)
            self.assertEqual(paths.observe_owner(replace(arm, view=None)), 'unknown')
            birth.assert_called_once_with(arm.pid)

    def test_mismatched_proc_view_refuses(self):
        # Provide a real directory descriptor on hosts without procfs.
        def link(name, *, dir_fd):
            return {'self': '0', 'self/ns/pid': 'pid:[123]'}[name]

        directory = os.open('/', os.O_RDONLY | os.O_DIRECTORY)
        with (patch.object(sys, 'platform', 'linux'), patch.object(os, 'open', return_value=directory),
              patch.object(os, 'readlink', side_effect=link) as read):
            self.assertIsNone(paths.native_view())
            read.assert_any_call('self', dir_fd=directory)

    def test_owner_observation_darwin(self):
        arm = layout._IncumbentOwner(P, 123, '1', P, '/r', 'off')
        with (patch.object(sys, 'platform', 'darwin'), patch.object(paths, '_native_boot', return_value=P),
              patch.object(paths, '_darwin_birth') as birth):
            for error, result in ((ProcessLookupError(), 'absent'), (ValueError(), 'unknown'),
                                  (PermissionError(), 'unknown')):
                birth.side_effect = error
                self.assertEqual(paths.observe_owner(arm), result)


class RecoveryLines(unittest.TestCase):
    def test_whole_lines(self):
        import io
        import runpy
        from contextlib import redirect_stderr
        from types import SimpleNamespace

        root = Path('/tmp/a store')
        args = SimpleNamespace(store_root=root, project_id=P, initialize=False,
                               project_name=None, bridge_port=None)
        run = runpy.run_path(str(Path(__file__).resolve().parents[2] / 'adt'))['_run_selected_owner']
        messages = {
            'owner-live': 'The previous engine for this store is still running.',
            'owner-unknown': 'This engine cannot confirm that the previous engine for this store stopped.',
            'not-engine-arm': "The store's previous start record was left by store creation, not by an engine.",
            'notifier-unresolved': 'The previous owner used a supplied notifier, or the record does not identify '
                                   'the notifier type. This release cannot recover the store in either case.',
            'locator-mismatch': "This engine cannot verify the stopped engine's live record at '/tmp/a store/db'.",
            'sidecar-busy': "The database at '/tmp/a store/db' is busy.",
            'integrity-failed': "The database at '/tmp/a store/db' failed its integrity check.",
            'sidecar-unrecovered': "The database at '/tmp/a store/db' still has a leftover file.",
        }
        for reason, message in messages.items():
            for legacy in ((True, False) if reason == 'owner-unknown' else (False,)):
                error = layout.LayoutFault(reason)
                error.path = root / 'db'
                error.legacy = legacy
                expected = f"({reason}) {message} This engine will not clear the store's previous start record by itself. "
                if legacy:
                    expected += "This engine can clear the store's previous start record after the host reboots. "
                expected += "Run adt engine status --store-root '/tmp/a store'"
                with (self.subTest(reason=reason, legacy=legacy), patch.object(sys, 'platform', 'linux'),
                      patch.object(owner, 'run_owner', side_effect=error), redirect_stderr(io.StringIO()) as stderr):
                    self.assertEqual(run(args), 1)
                    self.assertEqual(stderr.getvalue(), 'adt engine run: ' + expected + '\n')
                    self.assertEqual(owner.recovery_line(error, root), expected)
