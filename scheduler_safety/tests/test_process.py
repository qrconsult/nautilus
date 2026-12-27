from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from scheduler_safety.process import (
    DockerProcessInspector,
    LinuxProcessInspector,
    ProcessState,
    WindowsProcessInspector,
    parse_linux_stat,
    probe_process,
)
from scheduler_safety.types import ReasonCode


def _linux_stat(pid: int, *, state: str = 'S', starttime: int = 4242, comm: str = 'python') -> str:
    rest = [state] + ['0'] * 18 + [str(starttime)] + ['0'] * 30
    return f'{pid} ({comm}) ' + ' '.join(rest)


class _FakeWinApi:
    STILL_ACTIVE = 259
    ERROR_INVALID_PARAMETER = 87
    ERROR_ACCESS_DENIED = 5

    def __init__(self, *, open_result=None, creation=132000000000000000, exit_code=259,
                 open_error=0, times_error=0, exit_error=0, raises=None):
        self._open_result = open_result
        self._creation = creation
        self._exit_code = exit_code
        self._open_error = open_error
        self._times_error = times_error
        self._exit_error = exit_error
        self._raises = raises or {}
        self.closed = []

    def open_process(self, pid):
        if 'open' in self._raises:
            raise self._raises['open']
        return self._open_result, self._open_error

    def get_creation_filetime(self, handle):
        if 'times' in self._raises:
            raise self._raises['times']
        if self._times_error:
            return None, self._times_error
        return self._creation, 0

    def get_exit_code(self, handle):
        if 'exit' in self._raises:
            raise self._raises['exit']
        if self._exit_error:
            return None, self._exit_error
        return self._exit_code, 0

    def close_handle(self, handle):
        self.closed.append(handle)


class WindowsProcessInspectorTests(unittest.TestCase):
    def _inspector(self, api, host_id='win:test-machine'):
        return WindowsProcessInspector(api=api, host_id_provider=lambda: host_id)

    def test_windows_alive_with_matching_filetime_identity(self):
        api = _FakeWinApi(open_result=123, creation=132000000000000000)
        inspector = self._inspector(api)
        expected = 'win:filetime:132000000000000000'

        result = inspector.probe(4242, expected_identity=expected, expected_host_id='win:test-machine')

        self.assertEqual(result.state, ProcessState.ALIVE)
        self.assertEqual(result.observed_identity, expected)
        self.assertEqual(api.closed, [123])
        self.assertIsInstance(result.observed_started_at, datetime)
        self.assertEqual(result.observed_started_at.tzinfo, timezone.utc)

    def test_windows_pid_reuse_is_dead_identity_mismatch(self):
        api = _FakeWinApi(open_result=123, creation=132000000000000001)
        inspector = self._inspector(api)

        result = inspector.probe(4242, expected_identity='win:filetime:132000000000000000')

        self.assertEqual(result.state, ProcessState.DEAD)
        self.assertEqual(result.reason_code, ReasonCode.IDENTITY_MISMATCH)

    def test_windows_missing_process_is_dead(self):
        api = _FakeWinApi(open_result=None, open_error=_FakeWinApi.ERROR_INVALID_PARAMETER)
        inspector = self._inspector(api)

        result = inspector.probe(999999, expected_identity='win:filetime:1')

        self.assertEqual(result.state, ProcessState.DEAD)
        self.assertEqual(result.reason_code, ReasonCode.NO_SUCH_PROCESS)

    def test_windows_access_denied_is_unknown_not_dead(self):
        api = _FakeWinApi(open_result=None, open_error=_FakeWinApi.ERROR_ACCESS_DENIED)
        inspector = self._inspector(api)

        result = inspector.probe(4242, expected_identity='win:filetime:1')

        self.assertEqual(result.state, ProcessState.UNKNOWN)
        self.assertEqual(result.reason_code, ReasonCode.PERMISSION_DENIED)

    def test_windows_exited_process_is_dead(self):
        api = _FakeWinApi(open_result=123, creation=132000000000000000, exit_code=0)
        inspector = self._inspector(api)

        result = inspector.probe(4242, expected_identity='win:filetime:132000000000000000')

        self.assertEqual(result.state, ProcessState.DEAD)
        self.assertEqual(result.reason_code, ReasonCode.EXITED)

    def test_windows_times_error_is_unknown(self):
        api = _FakeWinApi(open_result=123, times_error=6)
        inspector = self._inspector(api)

        result = inspector.probe(4242, expected_identity='win:filetime:1')

        self.assertEqual(result.state, ProcessState.UNKNOWN)
        self.assertEqual(result.reason_code, ReasonCode.OS_ERROR)

    def test_windows_timeout_is_unknown(self):
        api = _FakeWinApi(open_result=123, raises={'times': TimeoutError('slow')})
        inspector = self._inspector(api)

        result = inspector.probe(4242, expected_identity='win:filetime:1')

        self.assertEqual(result.state, ProcessState.UNKNOWN)
        self.assertEqual(result.reason_code, ReasonCode.TIMEOUT)

    def test_windows_missing_expected_identity_is_unknown(self):
        inspector = self._inspector(_FakeWinApi(open_result=123))

        result = inspector.probe(4242, expected_identity=None)

        self.assertEqual(result.state, ProcessState.UNKNOWN)
        self.assertEqual(result.reason_code, ReasonCode.IDENTITY_UNVERIFIED)

    def test_windows_host_mismatch_is_unknown(self):
        inspector = self._inspector(_FakeWinApi(open_result=123), host_id='win:other')

        result = inspector.probe(
            4242,
            expected_identity='win:filetime:132000000000000000',
            expected_host_id='win:test-machine',
        )

        self.assertEqual(result.state, ProcessState.UNKNOWN)
        self.assertEqual(result.reason_code, ReasonCode.HOST_MISMATCH)

    def test_windows_missing_host_id_makes_identity_unknown(self):
        inspector = self._inspector(_FakeWinApi(open_result=123), host_id=None)

        result = inspector.probe(4242, expected_identity='win:filetime:132000000000000000')

        self.assertEqual(result.state, ProcessState.UNKNOWN)
        self.assertEqual(result.reason_code, ReasonCode.IDENTITY_UNVERIFIED)


class LinuxProcessInspectorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.proc = root / 'proc'
        self.proc.mkdir()
        (self.proc / 'sys' / 'kernel' / 'random').mkdir(parents=True)
        self.boot_id = '11111111-2222-3333-4444-555555555555'
        (self.proc / 'sys' / 'kernel' / 'random' / 'boot_id').write_text(self.boot_id + '\n', encoding='utf-8')
        self.machine_id = root / 'machine-id'
        self.machine_id.write_text('aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee\n', encoding='utf-8')
        self.inspector = LinuxProcessInspector(
            proc_root=self.proc,
            machine_id_path=self.machine_id,
            boot_id_path=self.proc / 'sys' / 'kernel' / 'random' / 'boot_id',
        )

    def _write_stat(self, pid=1234, **kwargs):
        d = self.proc / str(pid)
        d.mkdir(exist_ok=True)
        (d / 'stat').write_text(_linux_stat(pid, **kwargs), encoding='utf-8')

    def test_linux_identity_and_alive(self):
        self._write_stat()
        identity = self.inspector.identity_for_pid(1234)
        self.assertEqual(identity.process_identity, f'linux:{self.boot_id}:4242')
        self.assertEqual(identity.host_id, 'linux:aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee')

        result = self.inspector.probe(
            1234,
            expected_identity=identity.process_identity,
            expected_host_id=identity.host_id,
        )

        self.assertEqual(result.state, ProcessState.ALIVE)

    def test_linux_pid_reuse_is_dead_identity_mismatch(self):
        self._write_stat(starttime=9999)

        result = self.inspector.probe(1234, expected_identity=f'linux:{self.boot_id}:4242')

        self.assertEqual(result.state, ProcessState.DEAD)
        self.assertEqual(result.reason_code, ReasonCode.IDENTITY_MISMATCH)

    def test_linux_missing_process_is_dead(self):
        result = self.inspector.probe(
            777,
            expected_identity=f'linux:{self.boot_id}:4242',
        )

        self.assertEqual(result.state, ProcessState.DEAD)
        self.assertEqual(result.reason_code, ReasonCode.NO_SUCH_PROCESS)

    def test_linux_zombie_is_dead(self):
        self._write_stat(state='Z')

        result = self.inspector.probe(
            1234,
            expected_identity=f'linux:{self.boot_id}:4242',
        )

        self.assertEqual(result.state, ProcessState.DEAD)
        self.assertEqual(result.reason_code, ReasonCode.ZOMBIE)

    def test_linux_permission_denied_is_unknown(self):
        self._write_stat()
        with patch.object(self.inspector, '_read_stat_text', side_effect=PermissionError('denied')):
            result = self.inspector.probe(
                1234,
                expected_identity=f'linux:{self.boot_id}:4242',
            )

        self.assertEqual(result.state, ProcessState.UNKNOWN)
        self.assertEqual(result.reason_code, ReasonCode.PERMISSION_DENIED)

    def test_linux_timeout_is_unknown(self):
        self._write_stat()
        with patch.object(self.inspector, '_read_stat_text', side_effect=TimeoutError('slow')):
            result = self.inspector.probe(
                1234,
                expected_identity=f'linux:{self.boot_id}:4242',
            )

        self.assertEqual(result.state, ProcessState.UNKNOWN)
        self.assertEqual(result.reason_code, ReasonCode.TIMEOUT)

    def test_linux_missing_boot_id_is_unknown(self):
        self._write_stat()
        (self.proc / 'sys' / 'kernel' / 'random' / 'boot_id').unlink()

        result = self.inspector.probe(1234, expected_identity='linux:any:4242')

        self.assertEqual(result.state, ProcessState.UNKNOWN)
        self.assertEqual(result.reason_code, ReasonCode.IDENTITY_UNVERIFIED)

    def test_linux_missing_expected_identity_is_unknown(self):
        self._write_stat()

        result = self.inspector.probe(1234, expected_identity=None)

        self.assertEqual(result.state, ProcessState.UNKNOWN)
        self.assertEqual(result.reason_code, ReasonCode.IDENTITY_UNVERIFIED)

    def test_linux_host_mismatch_is_unknown(self):
        self._write_stat()

        result = self.inspector.probe(
            1234,
            expected_identity=f'linux:{self.boot_id}:4242',
            expected_host_id='linux:other',
        )

        self.assertEqual(result.state, ProcessState.UNKNOWN)
        self.assertEqual(result.reason_code, ReasonCode.HOST_MISMATCH)

    def test_parse_linux_stat_handles_parentheses_in_comm(self):
        text = _linux_stat(1234, comm='python (worker) (x)', starttime=555)
        parsed = parse_linux_stat(text)
        self.assertEqual(parsed.pid, 1234)
        self.assertEqual(parsed.state, 'S')
        self.assertEqual(parsed.starttime, 555)


class DockerProcessInspectorTests(unittest.TestCase):
    def test_docker_probe_is_not_applicable(self):
        result = DockerProcessInspector().probe(1, expected_identity='linux:any:1')
        self.assertEqual(result.state, ProcessState.NOT_APPLICABLE)
        self.assertEqual(result.reason_code, ReasonCode.NOT_OBSERVABLE)


class DefaultProbeTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == 'win32', 'Windows-only real process probe')
    def test_real_current_process_probe_is_alive(self):
        inspector = WindowsProcessInspector()
        identity = inspector.identity_for_pid(0)
        self.assertIsNotNone(identity)
        result = inspector.probe(identity.pid, expected_identity=identity.process_identity)
        self.assertEqual(result.state, ProcessState.ALIVE)

    @unittest.skipUnless(sys.platform == 'win32', 'Windows-only real process probe')
    def test_real_missing_pid_is_dead(self):
        inspector = WindowsProcessInspector()
        result = inspector.probe(4_000_000, expected_identity='win:filetime:1')
        self.assertEqual(result.state, ProcessState.DEAD)

    def test_probe_process_dispatch_with_injected_inspector(self):
        class Inspector:
            def probe(self, *args, **kwargs):
                from scheduler_safety.types import ProcessProbe
                return ProcessProbe(state=ProcessState.ALIVE, reason_code=ReasonCode.ALIVE_VERIFIED)

        result = probe_process(1, 'win:filetime:1', inspector=Inspector())
        self.assertEqual(result.state, ProcessState.ALIVE)


if __name__ == '__main__':
    unittest.main()
