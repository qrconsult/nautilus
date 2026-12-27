"""Process identity and tri-state process probing for scheduler safety."""

from __future__ import annotations

import ctypes
import os
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .types import ProcessIdentity, ProcessProbe, ProcessState, ReasonCode


class ProcessIdentityError(RuntimeError):
    """Raised when the current process identity cannot be obtained."""


@dataclass(frozen=True)
class LinuxStat:
    pid: int
    state: str
    starttime: int


def parse_linux_stat(text: str) -> LinuxStat:
    """Parse the fields needed from /proc/<pid>/stat.

    The ``comm`` field can contain spaces and parentheses, so fields after it
    must be split after the last closing parenthesis. State is field 3 and
    starttime is field 22 in proc(5); after removing comm they are indices 0
    and 19 respectively.
    """
    close = text.rfind(')')
    if close < 0:
        raise ValueError('malformed /proc stat: missing comm terminator')
    head = text[:close]
    open_paren = head.find('(')
    if open_paren < 0:
        raise ValueError('malformed /proc stat: missing comm start')
    pid_raw = head[:open_paren].strip()
    rest = text[close + 1:].split()
    if len(rest) <= 19:
        raise ValueError('malformed /proc stat: insufficient fields')
    return LinuxStat(pid=int(pid_raw), state=rest[0], starttime=int(rest[19]))


def _filetime_to_datetime(filetime: int) -> datetime:
    # Windows FILETIME is 100 ns intervals since 1601-01-01 UTC.
    unix_seconds = (filetime - 116444736000000000) / 10_000_000
    return datetime.fromtimestamp(unix_seconds, tz=timezone.utc)


def _elapsed_ms(started: float) -> int:
    return max(0, int((time.monotonic() - started) * 1000))


def _current_host_id_windows() -> str | None:
    if sys.platform != 'win32':
        return None
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r'SOFTWARE\Microsoft\Cryptography') as key:
            value, _ = winreg.QueryValueEx(key, 'MachineGuid')
        if value:
            return f'win:{str(value).strip().lower()}'
    except Exception:
        return None
    return None


def _current_boot_id_windows() -> str | None:
    if sys.platform != 'win32':
        return None
    try:
        kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel32.GetTickCount64.restype = ctypes.c_ulonglong
        uptime_ms = int(kernel32.GetTickCount64())
        boot = datetime.now(timezone.utc) - timedelta(milliseconds=uptime_ms)
        return f"win-boot:{boot.replace(microsecond=0).isoformat().replace('+00:00', 'Z')}"
    except Exception:
        return None


class _CtypesWinApi:
    STILL_ACTIVE = 259
    ERROR_INVALID_PARAMETER = 87
    ERROR_ACCESS_DENIED = 5
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

    def __init__(self):
        if sys.platform != 'win32':
            raise OSError('Windows API is unavailable on this platform')
        from ctypes import wintypes
        self._wintypes = wintypes
        self._kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
        self._kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        self._kernel32.OpenProcess.restype = wintypes.HANDLE
        self._kernel32.GetProcessTimes.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
        ]
        self._kernel32.GetProcessTimes.restype = wintypes.BOOL
        self._kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        self._kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        self._kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        self._kernel32.CloseHandle.restype = wintypes.BOOL

    def open_process(self, pid: int):
        handle = self._kernel32.OpenProcess(self.PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return None, int(ctypes.get_last_error())
        return handle, 0

    def get_creation_filetime(self, handle):
        creation = self._wintypes.FILETIME()
        exit_time = self._wintypes.FILETIME()
        kernel_time = self._wintypes.FILETIME()
        user_time = self._wintypes.FILETIME()
        ok = self._kernel32.GetProcessTimes(
            handle,
            ctypes.byref(creation),
            ctypes.byref(exit_time),
            ctypes.byref(kernel_time),
            ctypes.byref(user_time),
        )
        if not ok:
            return None, int(ctypes.get_last_error())
        value = (int(creation.dwHighDateTime) << 32) | int(creation.dwLowDateTime)
        return int(value), 0

    def get_exit_code(self, handle):
        code = self._wintypes.DWORD()
        ok = self._kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        if not ok:
            return None, int(ctypes.get_last_error())
        return int(code.value), 0

    def close_handle(self, handle) -> None:
        self._kernel32.CloseHandle(handle)


class WindowsProcessInspector:
    """Windows process identity via native WinAPI (create/creation FILETIME)."""

    STILL_ACTIVE = 259
    ERROR_INVALID_PARAMETER = 87
    ERROR_ACCESS_DENIED = 5

    def __init__(self, api=None, host_id_provider=None, boot_id_provider=None):
        self._api = api if api is not None else _CtypesWinApi()
        self._host_id_provider = host_id_provider or _current_host_id_windows
        self._boot_id_provider = boot_id_provider or _current_boot_id_windows

    def get_host_id(self) -> str | None:
        try:
            return self._host_id_provider()
        except Exception:
            return None

    def get_boot_id(self) -> str | None:
        try:
            return self._boot_id_provider()
        except Exception:
            return None

    def identity_for_pid(self, pid: int | None = None) -> ProcessIdentity:
        if pid is None or pid == 0:
            pid = os.getpid()
        host_id = self.get_host_id()
        if not host_id:
            raise ProcessIdentityError('Windows host_id is unavailable')
        try:
            handle, error = self._api.open_process(pid)
        except Exception as exc:
            raise ProcessIdentityError(f'OpenProcess failed: {exc}') from exc
        if not handle:
            raise ProcessIdentityError(f'OpenProcess failed with error {error}')
        try:
            creation, error = self._api.get_creation_filetime(handle)
            if creation is None:
                raise ProcessIdentityError(f'GetProcessTimes failed with error {error}')
            return ProcessIdentity(
                pid=pid,
                host_id=host_id,
                boot_id=self.get_boot_id(),
                process_identity=f'win:filetime:{int(creation)}',
                process_started_at=_filetime_to_datetime(int(creation)),
            )
        except ProcessIdentityError:
            raise
        except Exception as exc:
            raise ProcessIdentityError(f'GetProcessTimes failed: {exc}') from exc
        finally:
            try:
                self._api.close_handle(handle)
            except Exception:
                pass

    def probe(
        self,
        pid: int | None,
        expected_identity: str | None,
        expected_host_id: str | None = None,
    ) -> ProcessProbe:
        started = time.monotonic()
        host_id = self.get_host_id()
        if not host_id:
            return ProcessProbe(ProcessState.UNKNOWN, ReasonCode.IDENTITY_UNVERIFIED, observed_pid=pid)
        if expected_host_id and host_id != expected_host_id:
            return ProcessProbe(ProcessState.UNKNOWN, ReasonCode.HOST_MISMATCH, observed_pid=pid)
        if not expected_identity:
            return ProcessProbe(ProcessState.UNKNOWN, ReasonCode.IDENTITY_UNVERIFIED, observed_pid=pid)
        if pid is None or pid <= 0:
            return ProcessProbe(ProcessState.UNKNOWN, ReasonCode.IDENTITY_UNVERIFIED, observed_pid=pid)

        try:
            handle, error = self._api.open_process(pid)
        except TimeoutError:
            return ProcessProbe(ProcessState.UNKNOWN, ReasonCode.TIMEOUT, observed_pid=pid, probe_ms=_elapsed_ms(started))
        except PermissionError:
            return ProcessProbe(ProcessState.UNKNOWN, ReasonCode.PERMISSION_DENIED, observed_pid=pid, probe_ms=_elapsed_ms(started))
        except OSError:
            return ProcessProbe(ProcessState.UNKNOWN, ReasonCode.OS_ERROR, observed_pid=pid, probe_ms=_elapsed_ms(started))
        except Exception:
            return ProcessProbe(ProcessState.UNKNOWN, ReasonCode.OS_ERROR, observed_pid=pid, probe_ms=_elapsed_ms(started))

        if not handle:
            if error == self.ERROR_ACCESS_DENIED:
                state, reason = ProcessState.UNKNOWN, ReasonCode.PERMISSION_DENIED
            elif error == self.ERROR_INVALID_PARAMETER:
                state, reason = ProcessState.DEAD, ReasonCode.NO_SUCH_PROCESS
            else:
                state, reason = ProcessState.UNKNOWN, ReasonCode.OS_ERROR
            return ProcessProbe(state, reason, observed_pid=pid, probe_ms=_elapsed_ms(started))

        try:
            try:
                creation, error = self._api.get_creation_filetime(handle)
            except TimeoutError:
                return ProcessProbe(ProcessState.UNKNOWN, ReasonCode.TIMEOUT, observed_pid=pid, probe_ms=_elapsed_ms(started))
            except Exception:
                return ProcessProbe(ProcessState.UNKNOWN, ReasonCode.OS_ERROR, observed_pid=pid, probe_ms=_elapsed_ms(started))
            if creation is None:
                return ProcessProbe(ProcessState.UNKNOWN, ReasonCode.OS_ERROR, observed_pid=pid, probe_ms=_elapsed_ms(started))

            try:
                exit_code, error = self._api.get_exit_code(handle)
            except TimeoutError:
                return ProcessProbe(ProcessState.UNKNOWN, ReasonCode.TIMEOUT, observed_pid=pid, probe_ms=_elapsed_ms(started))
            except Exception:
                return ProcessProbe(ProcessState.UNKNOWN, ReasonCode.OS_ERROR, observed_pid=pid, probe_ms=_elapsed_ms(started))
            if exit_code is None:
                return ProcessProbe(ProcessState.UNKNOWN, ReasonCode.OS_ERROR, observed_pid=pid, probe_ms=_elapsed_ms(started))

            observed_identity = f'win:filetime:{int(creation)}'
            observed_at = _filetime_to_datetime(int(creation))
            if exit_code != self.STILL_ACTIVE:
                return ProcessProbe(
                    ProcessState.DEAD,
                    ReasonCode.EXITED,
                    observed_pid=pid,
                    observed_identity=observed_identity,
                    observed_started_at=observed_at,
                    probe_ms=_elapsed_ms(started),
                )
            if observed_identity != expected_identity:
                return ProcessProbe(
                    ProcessState.DEAD,
                    ReasonCode.IDENTITY_MISMATCH,
                    observed_pid=pid,
                    observed_identity=observed_identity,
                    observed_started_at=observed_at,
                    probe_ms=_elapsed_ms(started),
                )
            return ProcessProbe(
                ProcessState.ALIVE,
                ReasonCode.ALIVE_VERIFIED,
                observed_pid=pid,
                observed_identity=observed_identity,
                observed_started_at=observed_at,
                probe_ms=_elapsed_ms(started),
            )
        finally:
            try:
                self._api.close_handle(handle)
            except Exception:
                pass


class LinuxProcessInspector:
    """Linux process identity through /proc, boot_id and machine-id."""

    def __init__(
        self,
        proc_root: Path | str = '/proc',
        machine_id_path: Path | str | None = None,
        boot_id_path: Path | str | None = None,
    ):
        self.proc_root = Path(proc_root)
        self.machine_id_path = Path(machine_id_path) if machine_id_path else None
        self.boot_id_path = Path(boot_id_path) if boot_id_path else self.proc_root / 'sys' / 'kernel' / 'random' / 'boot_id'

    def _read_machine_id(self) -> str | None:
        candidates = []
        if self.machine_id_path is not None:
            candidates.append(self.machine_id_path)
        else:
            candidates.extend([Path('/etc/machine-id'), Path('/var/lib/dbus/machine-id')])
        for path in candidates:
            try:
                value = path.read_text(encoding='utf-8').strip().split()[0].lower()
                if value:
                    return f'linux:{value}'
            except Exception:
                continue
        return None

    def get_host_id(self) -> str | None:
        return self._read_machine_id()

    def get_boot_id(self) -> str | None:
        try:
            value = self.boot_id_path.read_text(encoding='utf-8').strip().split()[0]
            return value or None
        except Exception:
            return None

    def _read_stat_text(self, pid: int) -> str:
        return (self.proc_root / str(pid) / 'stat').read_text(encoding='utf-8')

    def identity_for_pid(self, pid: int | None = None) -> ProcessIdentity:
        if pid is None or pid <= 0:
            pid = os.getpid()
        boot_id = self.get_boot_id()
        host_id = self.get_host_id()
        if not boot_id:
            raise ProcessIdentityError('Linux boot_id is unavailable')
        if not host_id:
            raise ProcessIdentityError('Linux host_id is unavailable')
        try:
            stat = parse_linux_stat(self._read_stat_text(pid))
        except Exception as exc:
            raise ProcessIdentityError(f'Cannot read /proc stat for {pid}: {exc}') from exc
        return ProcessIdentity(
            pid=pid,
            host_id=host_id,
            boot_id=boot_id,
            process_identity=f'linux:{boot_id}:{stat.starttime}',
            process_started_at=None,
        )

    def probe(
        self,
        pid: int | None,
        expected_identity: str | None,
        expected_host_id: str | None = None,
    ) -> ProcessProbe:
        started = time.monotonic()
        host_id = self.get_host_id()
        if not host_id:
            return ProcessProbe(ProcessState.UNKNOWN, ReasonCode.IDENTITY_UNVERIFIED, observed_pid=pid)
        if expected_host_id and host_id != expected_host_id:
            return ProcessProbe(ProcessState.UNKNOWN, ReasonCode.HOST_MISMATCH, observed_pid=pid)
        if not expected_identity:
            return ProcessProbe(ProcessState.UNKNOWN, ReasonCode.IDENTITY_UNVERIFIED, observed_pid=pid)
        if pid is None or pid <= 0:
            return ProcessProbe(ProcessState.UNKNOWN, ReasonCode.IDENTITY_UNVERIFIED, observed_pid=pid)
        boot_id = self.get_boot_id()
        if not boot_id:
            return ProcessProbe(ProcessState.UNKNOWN, ReasonCode.IDENTITY_UNVERIFIED, observed_pid=pid)
        try:
            text = self._read_stat_text(pid)
        except FileNotFoundError:
            return ProcessProbe(ProcessState.DEAD, ReasonCode.NO_SUCH_PROCESS, observed_pid=pid, probe_ms=_elapsed_ms(started))
        except PermissionError:
            return ProcessProbe(ProcessState.UNKNOWN, ReasonCode.PERMISSION_DENIED, observed_pid=pid, probe_ms=_elapsed_ms(started))
        except TimeoutError:
            return ProcessProbe(ProcessState.UNKNOWN, ReasonCode.TIMEOUT, observed_pid=pid, probe_ms=_elapsed_ms(started))
        except OSError:
            return ProcessProbe(ProcessState.UNKNOWN, ReasonCode.OS_ERROR, observed_pid=pid, probe_ms=_elapsed_ms(started))
        try:
            stat = parse_linux_stat(text)
        except Exception:
            return ProcessProbe(ProcessState.UNKNOWN, ReasonCode.OS_ERROR, observed_pid=pid, probe_ms=_elapsed_ms(started))
        observed_identity = f'linux:{boot_id}:{stat.starttime}'
        if stat.state in ('Z', 'X'):
            reason = ReasonCode.ZOMBIE if stat.state == 'Z' else ReasonCode.EXITED
            return ProcessProbe(
                ProcessState.DEAD,
                reason,
                observed_pid=pid,
                observed_identity=observed_identity,
                probe_ms=_elapsed_ms(started),
            )
        if observed_identity != expected_identity:
            return ProcessProbe(
                ProcessState.DEAD,
                ReasonCode.IDENTITY_MISMATCH,
                observed_pid=pid,
                observed_identity=observed_identity,
                probe_ms=_elapsed_ms(started),
            )
        return ProcessProbe(
            ProcessState.ALIVE,
            ReasonCode.ALIVE_VERIFIED,
            observed_pid=pid,
            observed_identity=observed_identity,
            probe_ms=_elapsed_ms(started),
        )


class DockerProcessInspector:
    """Docker containers are governed by lease + heartbeat policy, not host PID."""

    def get_host_id(self) -> str | None:
        return None

    def identity_for_pid(self, pid: int | None = None) -> ProcessIdentity:
        raise ProcessIdentityError('Docker process identity is not observable from host')

    def probe(self, pid: int | None, expected_identity: str | None, expected_host_id: str | None = None) -> ProcessProbe:
        return ProcessProbe(
            ProcessState.NOT_APPLICABLE,
            ReasonCode.NOT_OBSERVABLE,
            observed_pid=pid,
        )


def get_default_inspector():
    if sys.platform == 'win32':
        return WindowsProcessInspector()
    if sys.platform.startswith('linux'):
        return LinuxProcessInspector()
    return DockerProcessInspector()


def probe_process(
    pid: int | None,
    expected_identity: str | None,
    expected_host_id: str | None = None,
    *,
    inspector=None,
) -> ProcessProbe:
    target = inspector if inspector is not None else get_default_inspector()
    try:
        return target.probe(pid, expected_identity, expected_host_id)
    except Exception:
        return ProcessProbe(ProcessState.UNKNOWN, ReasonCode.OS_ERROR, observed_pid=pid)
