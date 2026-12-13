"""Check the order of hook removal and registration in scratch Git repositories."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext, redirect_stdout
import io
import multiprocessing
import os
from pathlib import Path
import runpy
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

from adapters import hook_files, hooks_cli
from relay_engine import api_checkout, checkout_lock
from relay_engine.tests import test_checkout_acts as acts


def _remove(pipe, scratch, control):
    """Run the public command in a fresh interpreter. The fixture supplies checkout.route."""
    checkout = scratch / ('control' if control else 'ordered')
    common = str((checkout / '.git').resolve())

    def route(path):
        pipe.send(path)
        answer = pipe.recv()
        pipe.send('answered')
        if pipe.recv() != 'resume':
            raise AssertionError('unexpected barrier message')
        return answer

    # The negative control has a directory descriptor but no mutual exclusion.
    def fixture_hold(path, *, timeout_ns):
        if path != common:
            raise AssertionError(path)
        fd = os.open(common, os.O_RDONLY | os.O_DIRECTORY)
        info = os.fstat(fd)
        return checkout_lock.HeldCheckout(fd, info.st_dev, info.st_ino)

    adt = Path(__file__).resolve().parents[2] / 'adt'
    args = [str(adt), 'hooks', 'remove', '--checkout', str(checkout)]
    lock = patch.object(checkout_lock, 'hold', fixture_hold) if control else nullcontext()
    with pipe, patch.object(sys, 'argv', args), redirect_stdout(io.StringIO()):
        with patch.object(hooks_cli, '_read_route', route), lock:
            runpy.run_path(str(adt), run_name='__main__')


class CheckoutRaceTests(acts.CheckoutActFixture):
    def route(self, common):
        component = api_checkout.checkout_component()
        port = component.port_factory(SimpleNamespace(port=self.writer))
        return component.handlers['checkout.route']({'git_common_dir': common}, None, port)

    def register_during_removal(self, common, worktree, resume):
        # hold reads the clock to set a deadline, then again on the first busy flock.
        calls = 0

        def clock():
            nonlocal calls
            calls += 1
            if calls == 2:
                resume()
            return time.monotonic_ns()

        answer = self.register(common, worktree, ctx=self.ctx(monotonic_ns=clock))
        self.assertGreaterEqual(calls, 2, 'registration did not wait for removal')
        self.assertEqual((answer.status, answer.code), ('ok', 'registered'))

    def registered_hooks(self, common):
        route = self.route(common)
        self.assertEqual((route['registered'], route['open_on_inode']), ('true', 'true'))
        with checkout_lock.hold(common) as held:
            state = hook_files.inspect_hooks(held.fd)
        self.assertEqual(state.kind, 'hooks_state')
        self.assertEqual(state.not_current, ())
        self.assertEqual(state.missing, (), 'registered checkout has missing hooks')

    def public_removal(self, control):
        common, worktree = self.clone('control' if control else 'ordered')
        ctx = multiprocessing.get_context('spawn')
        parent, child = ctx.Pipe()
        process = ctx.Process(target=_remove, args=(child, self.base, control))
        with parent, child:
            process.start()
            child.close()
            try:
                self.assertTrue(parent.poll(15), 'no route request')
                self.assertEqual(parent.recv(), common)
                answer = self.route(common)
                self.assertEqual(answer['open_on_inode'], 'false')
                parent.send(answer)
                self.assertTrue(parent.poll(10), 'no route acknowledgement')
                self.assertEqual(parent.recv(), 'answered')
                if control:
                    result = self.register(common, worktree)
                    self.assertEqual((result.status, result.code), ('ok', 'registered'))
                    self.registered_hooks(common)
                    parent.send('resume')
                else:
                    self.register_during_removal(common, worktree, lambda: parent.send('resume'))
                process.join(15)
                self.assertEqual(process.exitcode, 0)
            finally:
                if process.is_alive():
                    process.kill()
                process.join()
                process.close()
        if control:
            with checkout_lock.hold(common) as held:
                self.assertEqual(hook_files.inspect_hooks(held.fd).missing, hook_files.HOOK_NAMES)
            with self.assertRaisesRegex(AssertionError, 'registered checkout has missing hooks'):
                self.registered_hooks(common)
        else:
            self.registered_hooks(common)

    def test_remove_race_ordered(self):
        self.public_removal(control=False)
        self.public_removal(control=True)

        common, worktree = self.clone('unregister')
        self.assertEqual(self.register(common, worktree).code, 'registered')
        entered, resume = threading.Event(), threading.Event()

        def paused_remove(fd):
            entered.set()
            self.assertTrue(resume.wait(15), 'registration never reached the lock')
            return hook_files.remove_hooks(fd)

        with ThreadPoolExecutor(max_workers=1) as pool:
            removal = pool.submit(self.unregister, common, worktree, ctx=self.ctx(remove_hooks=paused_remove))
            try:
                self.assertTrue(entered.wait(15), 'unregistration never reached hook removal')
                self.register_during_removal(common, worktree, resume.set)
            finally:
                resume.set()
            answer = removal.result()
            self.assertEqual((answer.status, answer.code), ('ok', 'unregistered'))
        self.registered_hooks(common)
