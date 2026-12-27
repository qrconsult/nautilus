from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from scheduler_safety.lease import SQLiteLeaseBackend
from scheduler_safety.process import get_default_inspector, probe_process
from scheduler_safety.resolver import (
    EffectiveStateResolver,
    HeartbeatSnapshot,
    StateInputs,
    detect_legacy_evidence,
)
from scheduler_safety.types import SchedulerState

ROOT = Path(__file__).resolve().parents[2]
HELPER = Path(__file__).with_name('lease_child.py')


class SeparateProcessLeaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.db = root / 'lease.sqlite3'
        self.lock = root / 'scheduler_lease.lock'
        self.backend = SQLiteLeaseBackend(self.db, self.lock, create_schema=True)
        self.procs = []

    def tearDown(self):
        for proc in self.procs:
            try:
                if proc.poll() is None:
                    proc.kill()
                proc.wait(timeout=5)
            except Exception:
                pass
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass

    def _spawn(self, mode, *, wait_until=None, hold_sec=0.0):
        args = [sys.executable, str(HELPER), str(self.db), str(self.lock), mode]
        if wait_until is not None:
            args.extend(['--wait-until', str(wait_until)])
        if hold_sec:
            args.extend(['--hold-sec', str(hold_sec)])
        env = os.environ.copy()
        env['PYTHONPATH'] = str(ROOT) + os.pathsep + env.get('PYTHONPATH', '')
        proc = subprocess.Popen(
            args,
            cwd=str(ROOT),
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.procs.append(proc)
        return proc

    def _read_json_line(self, proc):
        line = proc.stdout.readline().strip()
        if not line:
            stderr = proc.stderr.read()
            raise AssertionError(f'child produced no output; stderr={stderr!r}')
        return json.loads(line)

    def test_two_simultaneous_starts_create_only_one_lease(self):
        start_at = time.time() + 0.8
        first = self._spawn('try', wait_until=start_at, hold_sec=0.6)
        second = self._spawn('try', wait_until=start_at, hold_sec=0.6)
        out1, err1 = first.communicate(timeout=15)
        out2, err2 = second.communicate(timeout=15)
        results = [json.loads(out1.strip().splitlines()[-1]), json.loads(out2.strip().splitlines()[-1])]
        successes = [r for r in results if r.get('ok')]
        self.assertEqual(len(successes), 1, results)
        loser = next(r for r in results if not r.get('ok'))
        self.assertIn('LeaseAlreadyHeld', loser.get('error', ''))

    def test_split_brain_one_holder_and_crash_recovery_increments_fencing(self):
        holder = self._spawn('hold')
        holder_info = self._read_json_line(holder)
        self.assertTrue(holder_info['ok'], holder_info)

        probe = self.backend.probe()
        self.assertTrue(probe.lock_held)
        self.assertEqual(probe.row.owner_instance_id, holder_info['instance_id'])
        self.assertEqual(probe.row.fencing_token, holder_info['fencing_token'])

        contender = self._spawn('try')
        out, _ = contender.communicate(timeout=10)
        contender_info = json.loads(out.strip().splitlines()[-1])
        self.assertFalse(contender_info['ok'])
        self.assertIn('LeaseAlreadyHeld', contender_info['error'])

        holder.kill()
        holder.wait(timeout=10)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and self.backend.probe().lock_held:
            time.sleep(0.05)
        crashed_probe = self.backend.probe()
        self.assertTrue(crashed_probe.authority_available)
        self.assertFalse(crashed_probe.lock_held)
        self.assertEqual(crashed_probe.row.status.value, 'ACTIVE')

        inspector = get_default_inspector()
        process_probe = probe_process(
            holder_info['pid'],
            holder_info['process_identity'],
            holder_info.get('host_id'),
            inspector=inspector,
        )
        evidence = detect_legacy_evidence(heartbeat=None, lease_probe=crashed_probe)
        state = EffectiveStateResolver().resolve(
            StateInputs(
                heartbeat=None,
                lease_probe=crashed_probe,
                process_probe=process_probe,
                enrollment_complete=True,
                legacy_evidence=evidence,
            )
        )
        self.assertEqual(state.state, SchedulerState.STOPPED, state)
        self.assertTrue(state.can_start, state)

        next_proc = self._spawn('try')
        out, _ = next_proc.communicate(timeout=10)
        next_info = json.loads(out.strip().splitlines()[-1])
        self.assertTrue(next_info['ok'], next_info)
        self.assertEqual(next_info['fencing_token'], holder_info['fencing_token'] + 1)
        self.assertGreater(next_info['fencing_token'], 1)

        after = self.backend.probe()
        self.assertFalse(after.lock_held)
        self.assertEqual(after.row.status.value, 'RELEASED')
        self.assertEqual(after.row.fencing_token, next_info['fencing_token'])


if __name__ == '__main__':
    unittest.main()
