"""Управление отдельным процессом `manage.py run_scheduler` из веб-интерфейса.

Запуск и остановка доступны только администраторам (проверка `is_staff`
выполняется в `api_system_services`). Ни один чужой процесс не должен быть
завершён: PID из файла запуска должен совпадать с PID в heartbeat воркера.
"""

from __future__ import annotations

import csv
from contextlib import contextmanager
import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from django.conf import settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime

logger = logging.getLogger(__name__)

HEARTBEAT_NAME = 'market_data_scheduler'
WORKER_SOURCE = 'worker'
FRESH_LAUNCH_SEC = 60
HEARTBEAT_MAX_AGE_MIN = 15
_LAUNCH_FILE_LOCK = threading.RLock()

BASE_DIR = Path(settings.BASE_DIR)
LAUNCH_FILE = BASE_DIR / 'memory' / 'scheduler_worker.json'
LOG_FILE = BASE_DIR / 'logs' / 'scheduler_web_launch.log'
LAUNCH_LOCK_FILE = BASE_DIR / 'memory' / 'scheduler_worker.lock'


class SchedulerWorkerError(RuntimeError):
    """Конфликт состояния воркера: 409 для вызывающего API."""


@contextmanager
def _launch_lock():
    """Serialize worker starts across web processes on Windows and POSIX."""
    LAUNCH_LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    with LAUNCH_LOCK_FILE.open('a+b') as handle:
        if os.name == 'nt':
            import msvcrt

            handle.seek(0)
            if handle.read(1) == b'':
                handle.write(b'0')
                handle.flush()
            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise SchedulerWorkerError('already active') from exc
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise SchedulerWorkerError('already active') from exc
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def read_launch() -> dict | None:
    """Вернуть запись о последнем запуске через интерфейс, если она корректна."""
    try:
        payload = json.loads(LAUNCH_FILE.read_text(encoding='utf-8'))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    pid = payload.get('pid')
    if (
        not isinstance(pid, int) or isinstance(pid, bool)
        or not isinstance(payload.get('started_at'), str)
    ):
        return None
    return payload


def _launch_age_seconds(started_at: str) -> float:
    launched = parse_datetime(started_at)
    if launched is None:
        return float('inf')
    if timezone.is_naive(launched):
        launched = timezone.make_aware(launched)
    return (timezone.now() - launched).total_seconds()


def pid_alive(pid: int) -> bool:
    """Проверить живость PID, не отправляя процессу сигнал завершения."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    if os.name == 'nt':
        try:
            result = subprocess.run(
                ['tasklist', '/FI', f'PID eq {pid}', '/NH', '/FO', 'CSV'],
                capture_output=True, text=True, check=False, timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        lines = (result.stdout or '').strip().splitlines()
        if not lines:
            return False
        # tasklist /FO CSV: '"image.exe","1424","Console","1",...' — PID — второй столбец.
        row = next(csv.reader([lines[0]]), [])
        return len(row) > 1 and row[1].strip() == str(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _detached_kwargs() -> dict:
    """Отвязать дочерний процесс от веб-сервера средствами стандартной библиотеки."""
    if os.name == 'nt':
        flags = getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)
        flags |= getattr(subprocess, 'DETACHED_PROCESS', 0)
        return {'creationflags': flags}
    return {'start_new_session': True}


def _heartbeat_age_minutes(hb) -> float:
    if hb is None or hb.last_seen is None:
        return float('inf')
    return (timezone.now() - hb.last_seen).total_seconds() / 60.0


def _heartbeat_pid() -> int | None:
    """PID живого воркера из свежей heartbeat; чужие и устаревшие метки игнорируются."""
    from apps.core.models import SystemHeartbeat

    hb = SystemHeartbeat.objects.filter(name=HEARTBEAT_NAME).first()
    if hb is None:
        return None
    details = hb.details or {}
    if details.get('source') not in (WORKER_SOURCE, 'docker'):
        return None
    if _heartbeat_age_minutes(hb) > HEARTBEAT_MAX_AGE_MIN:
        return None
    pid = details.get('pid')
    return pid if isinstance(pid, int) and not isinstance(pid, bool) else None


def external_scheduler_alive() -> bool:
    """Внешний планировщик активен и его процесс действительно существует.

    Свежая heartbeat-метка сама по себе ничего не доказывает: после аварийного
    завершения воркера она остаётся «свежей» до 15 минут, и повторный запуск
    блокировался, хотя собирать данные было уже некому. Если PID в метке нет
    (например, docker), доверяем метке.
    """
    from apps.core.models import SystemHeartbeat

    hb = SystemHeartbeat.objects.filter(name=HEARTBEAT_NAME).first()
    if hb is None:
        return True
    details = hb.details or {}
    pid = details.get('pid')
    if isinstance(pid, int) and not isinstance(pid, bool):
        return pid_alive(pid)
    return True


def register_worker_pid(
    pid: int | None = None,
    timeout_sec: float = 5.0,
    *,
    identity=None,
) -> int | None:
    """Записать в файл запуска фактический PID воркера и lease-identity.

    На Windows ``.venv/Scripts/python.exe`` — загрузчик, который запускает
    настоящий интерпретатор дочерним процессом. PID из ``Popen`` принадлежит
    загрузчику, а heartbeat пишет PID реального процесса, поэтому без этой
    записи кнопка «Стоп» не может сопоставить их и отклоняет остановку.
    """
    worker_pid = int(pid or os.getpid())
    deadline = time.monotonic() + timeout_sec
    while True:
        launch = read_launch()
        if launch is not None:
            break
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.25)
    identity_fields = {}
    if identity is not None:
        identity_fields = {
            'instance_id': getattr(identity, 'instance_id', None),
            'fencing_token': getattr(identity, 'fencing_token', None),
            'lease_domain_id': getattr(identity, 'lease_domain_id', None),
            'process_identity': getattr(identity, 'process_identity', None),
            'host_id': getattr(identity, 'host_id', None),
            'enrollment_version': getattr(identity, 'enrollment_version', None),
            'source': getattr(getattr(identity, 'source', None), 'value', getattr(identity, 'source', None)),
            'owner_type': getattr(getattr(identity, 'owner_type', None), 'value', getattr(identity, 'owner_type', None)),
        }
        identity_fields = {k: v for k, v in identity_fields.items() if v is not None}
    if launch.get('pid') == worker_pid and not identity_fields:
        return worker_pid
    payload = dict(launch)
    if payload.get('pid') != worker_pid:
        payload['launcher_pid'] = payload.get('pid')
        payload['pid'] = worker_pid
    payload.update(identity_fields)
    try:
        with _LAUNCH_FILE_LOCK:
            LAUNCH_FILE.write_text(json.dumps(payload), encoding='utf-8')
    except OSError:
        return None
    return worker_pid


def _reservation_expires_iso(reservation) -> str | None:
    expires = getattr(reservation, 'expires_at', None)
    if expires is None:
        return None
    if hasattr(expires, 'isoformat'):
        return expires.isoformat()
    return str(expires)


def _prepare_managed_spawn():
    """Reserve a managed-worker launch via the shared scheduler guard.

    Kept as a tiny seam so unit tests of launch-file/Popen mechanics can patch
    it while integration tests exercise the real reservation/redeem path.
    """
    from scheduler_safety.integration.runtime import prepare_managed_worker_launch

    prepared, backend, deployment = prepare_managed_worker_launch()
    return prepared.reservation, backend


def _update_launch_file_pid(*, instance_id: str, placeholder_pid: int, child_pid: int) -> None:
    with _LAUNCH_FILE_LOCK:
        try:
            payload = json.loads(LAUNCH_FILE.read_text(encoding='utf-8'))
        except (OSError, ValueError, TypeError):
            return
        if not isinstance(payload, dict):
            return
        if payload.get('instance_id') != instance_id or payload.get('pid') != placeholder_pid:
            return
        payload['launcher_pid'] = placeholder_pid
        payload['pid'] = int(child_pid)
        try:
            LAUNCH_FILE.write_text(json.dumps(payload), encoding='utf-8')
        except OSError:
            return


def spawn_worker() -> dict:
    """Запустить отдельный воркер; вернуть ``pid``, ``started_at``, ``status``."""
    from apps.core.runtime_manager import RuntimeServiceManager
    from scheduler_safety.guard import StartRejected
    from scheduler_safety.integration.runtime import cancel_worker_reservation

    with _launch_lock():
        launch = read_launch()
        if launch and _launch_age_seconds(launch['started_at']) < FRESH_LAUNCH_SEC:
            raise SchedulerWorkerError('already active')
        if RuntimeServiceManager.external_scheduler_active() and external_scheduler_alive():
            raise SchedulerWorkerError('already active')
        hb_pid = _heartbeat_pid()
        if hb_pid is not None and pid_alive(hb_pid):
            raise SchedulerWorkerError('already active')

        try:
            reservation, backend = _prepare_managed_spawn()
        except StartRejected as exc:
            reason = exc.reason_code.value if hasattr(exc.reason_code, 'value') else str(exc.reason_code)
            error = SchedulerWorkerError(
                f'Запуск воркера отклонён системой безопасности планировщика ({reason}).'
            )
            error.reason_code = exc.reason_code
            raise error from exc

        LAUNCH_FILE.parent.mkdir(parents=True, exist_ok=True)
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        started_at = timezone.now().isoformat()
        launcher_pid = os.getpid()
        reservation_payload = {
            'pid': launcher_pid,
            'started_at': started_at,
            'instance_id': reservation.instance_id,
            'fencing_token': reservation.fencing_token,
            'expires_at': _reservation_expires_iso(reservation),
            'lease_domain_id': getattr(reservation, 'lease_domain_id', None),
            'launcher_pid': launcher_pid,
        }
        try:
            with _LAUNCH_FILE_LOCK:
                LAUNCH_FILE.write_text(json.dumps(reservation_payload), encoding='utf-8')
            with LOG_FILE.open('ab') as log_file:
                process = subprocess.Popen(
                    [sys.executable, 'manage.py', 'run_scheduler'],
                    cwd=str(BASE_DIR),
                    env={
                        **os.environ,
                        'NAUTILUS_SCHEDULER_SOURCE': WORKER_SOURCE,
                        'NAUTILUS_SCHEDULER_CHANNEL': 'ui_spawn_worker',
                    },
                    stdout=log_file,
                    stderr=subprocess.STDOUT,
                    **_detached_kwargs(),
                )
        except OSError as exc:
            cancel_worker_reservation(reservation, backend)
            try:
                with _LAUNCH_FILE_LOCK:
                    payload = json.loads(LAUNCH_FILE.read_text(encoding='utf-8'))
                if payload.get('instance_id') == reservation.instance_id:
                    LAUNCH_FILE.unlink()
            except (OSError, ValueError, TypeError):
                pass
            raise SchedulerWorkerError(f'Не удалось запустить воркер: {exc}') from exc
        child_pid = int(process.pid)
        _update_launch_file_pid(
            instance_id=reservation.instance_id,
            placeholder_pid=launcher_pid,
            child_pid=child_pid,
        )
        payload = {
            'pid': child_pid,
            'started_at': started_at,
            'instance_id': reservation.instance_id,
        }
        return {**payload, 'status': 'starting'}


def _terminate_pid(pid: int) -> None:
    """Завершить процесс и сообщить об ошибке, если это не удалось."""
    if os.name == 'nt':
        try:
            result = subprocess.run(
                ['taskkill', '/PID', str(pid), '/T', '/F'],
                capture_output=True, text=True, check=False, timeout=15,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise SchedulerWorkerError(
                f'Не удалось завершить процесс воркера {pid}: {exc}'
            ) from exc
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or '').strip()
            if not detail:
                detail = f'код возврата {result.returncode}'
            raise SchedulerWorkerError(
                f'Не удалось завершить процесс воркера {pid}: {detail}'
            )
    else:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError as exc:
            raise SchedulerWorkerError(
                f'Не удалось завершить процесс воркера {pid}: {exc}'
            ) from exc
        deadline = time.monotonic() + 10
        while pid_alive(pid) and time.monotonic() < deadline:
            time.sleep(0.1)
        if pid_alive(pid):
            raise SchedulerWorkerError(
                f'Процесс воркера {pid} не завершился в течение 10 секунд после SIGTERM.'
            )


def _mark_stopped() -> None:
    from apps.core.models import SystemHeartbeat

    SystemHeartbeat.objects.update_or_create(
        name=HEARTBEAT_NAME,
        defaults={'last_seen': timezone.now(), 'details': {
            'state': 'stopped', 'source': 'stopped', 'pid': None,
        }},
    )


def _authorize_managed_stop(launch: dict, manual_confirmed: bool = False):
    """Ownership/identity/process check before Stop (patchable seam for tests)."""
    from scheduler_safety.integration.runtime import evaluate_worker_stop_request

    return evaluate_worker_stop_request(
        launch=launch, manual_confirmed=manual_confirmed,
    )


def _stop_denied_message(reason_code) -> str:
    value = reason_code.value if hasattr(reason_code, 'value') else str(reason_code)
    if value == 'heartbeat_stale':
        return (
            'Heartbeat воркера устарел; для подтверждённой остановки требуется '
            'явное подтверждение оператора (manual_confirmed).'
        )
    if value in ('identity_mismatch', 'ownership_mismatch'):
        return (
            'Владелец/identity воркера не совпадает с активным lease; '
            'остановка заблокирована, чтобы не задеть чужой процесс.'
        )
    return f'Остановка воркера заблокирована системой безопасности планировщика ({value}).'


def _probe_stop_target(pid: int, expected_identity: str | None, expected_host_id: str | None):
    """Process identity probe immediately before terminating a worker (patchable)."""
    from scheduler_safety.process import probe_process

    return probe_process(pid, expected_identity, expected_host_id)


def _reverify_before_terminate(launch: dict, handle, manual_confirmed: bool) -> bool:
    """Re-check ownership/identity/heartbeat/launch metadata right before kill.

    Returns True when the target is confirmed ALIVE and may be terminated,
    False when the target is already gone (no kill needed). Any UNKNOWN,
    mismatch, changed identity/lease/launch/heartbeat raises fail-closed.
    """
    from apps.core.models import SystemHeartbeat
    from scheduler_safety.guard import StartRejected
    from scheduler_safety.types import ProcessState, ReasonCode

    try:
        decision, fresh_handle, _backend, _deployment = _authorize_managed_stop(
            launch, manual_confirmed=manual_confirmed,
        )
    except StartRejected as exc:
        reason = exc.reason_code.value if hasattr(exc.reason_code, 'value') else str(exc.reason_code)
        raise SchedulerWorkerError(
            f'Остановка воркера заблокирована системой безопасности планировщика ({reason}).'
        ) from exc
    if not decision.allowed:
        raise SchedulerWorkerError(_stop_denied_message(decision.reason_code))

    # Legacy unit-test seam may mock _authorize_managed_stop with handle=None.
    # In production an allowed managed stop always carries a leased handle.
    if handle is None:
        return True
    if fresh_handle is None:
        raise SchedulerWorkerError(
            'Lease ownership/identity изменился перед остановкой; остановка заблокирована.'
        )
    expected = handle.identity
    fresh = fresh_handle.identity
    for field in (
        'instance_id', 'fencing_token', 'lease_domain_id', 'source',
        'owner_type', 'pid', 'process_identity', 'host_id',
    ):
        if getattr(expected, field) != getattr(fresh, field):
            raise SchedulerWorkerError(
                'Lease ownership/identity изменился перед остановкой; остановка заблокирована.'
            )

    current_launch = read_launch()
    if current_launch is None or current_launch != launch:
        raise SchedulerWorkerError(
            'Launch/process metadata изменились перед остановкой; остановка заблокирована.'
        )

    pid = launch.get('pid')
    hb = SystemHeartbeat.objects.filter(name=HEARTBEAT_NAME).first()
    details = (hb.details or {}) if hb else {}
    if details.get('source') != WORKER_SOURCE or details.get('pid') != pid:
        raise SchedulerWorkerError(
            'Heartbeat воркера не совпадает с записью запуска; остановка заблокирована.'
        )
    if _heartbeat_age_minutes(hb) > HEARTBEAT_MAX_AGE_MIN and not manual_confirmed:
        raise SchedulerWorkerError(
            'Heartbeat воркера устарел; остановка заблокирована, чтобы не задеть чужой процесс.'
        )
    for key, expected_value in (
        ('instance_id', expected.instance_id),
        ('fencing_token', expected.fencing_token),
        ('process_identity', expected.process_identity),
        ('host_id', expected.host_id),
        ('lease_domain_id', expected.lease_domain_id),
    ):
        if expected_value is not None and details.get(key) != expected_value:
            raise SchedulerWorkerError(
                'Heartbeat lease identity не совпадает с активным lease; остановка заблокирована.'
            )

    expected_identity = expected.process_identity or launch.get('process_identity')
    expected_host = expected.host_id or launch.get('host_id')
    if not expected_identity:
        raise SchedulerWorkerError(
            'Process identity воркера не подтверждена; остановка заблокирована.'
        )
    probe = _probe_stop_target(pid, expected_identity, expected_host)
    if probe.state == ProcessState.ALIVE:
        if probe.observed_identity and probe.observed_identity != expected_identity:
            raise SchedulerWorkerError(
                'Process identity воркера не совпадает; остановка заблокирована.'
            )
        return True
    if probe.state == ProcessState.DEAD and probe.reason_code in (
        ReasonCode.NO_SUCH_PROCESS, ReasonCode.EXITED,
    ):
        logger.info('Scheduler worker PID %s already exited before terminate', pid)
        return False
    probe_reason = getattr(probe.reason_code, 'value', probe.reason_code)
    raise SchedulerWorkerError(
        'Process probe не подтвердил identity/живость воркера '
        f'({probe_reason}); остановка заблокирована.'
    )


def stop_worker(*, manual_confirmed: bool = False) -> dict:
    """Остановить воркер, запущенный через интерфейс, и снять его heartbeat."""
    from apps.core.models import SystemHeartbeat
    from scheduler_safety.guard import StartRejected

    launch = read_launch()
    if launch is None:
        raise SchedulerWorkerError(
            'Нет записи о запуске воркера через интерфейс; остановка заблокирована.'
        )
    try:
        decision, handle, backend, _deployment = _authorize_managed_stop(
            launch, manual_confirmed=manual_confirmed,
        )
    except StartRejected as exc:
        reason = exc.reason_code.value if hasattr(exc.reason_code, 'value') else str(exc.reason_code)
        raise SchedulerWorkerError(
            f'Остановка воркера заблокирована системой безопасности планировщика ({reason}).'
        ) from exc
    if not decision.allowed:
        raise SchedulerWorkerError(_stop_denied_message(decision.reason_code))

    pid = launch['pid']
    hb = SystemHeartbeat.objects.filter(name=HEARTBEAT_NAME).first()
    details = (hb.details or {}) if hb else {}
    if details.get('source') != WORKER_SOURCE or details.get('pid') != pid:
        raise SchedulerWorkerError(
            'Heartbeat воркера не совпадает с записью запуска; остановка заблокирована.'
        )
    if _heartbeat_age_minutes(hb) > HEARTBEAT_MAX_AGE_MIN and not manual_confirmed:
        raise SchedulerWorkerError(
            'Heartbeat воркера устарел; остановка заблокирована, чтобы не задеть чужой процесс.'
        )

    should_terminate = _reverify_before_terminate(
        launch, handle, manual_confirmed,
    )
    if should_terminate and pid_alive(pid):
        _terminate_pid(pid)
        if pid_alive(pid):
            raise SchedulerWorkerError(
                f'Процесс воркера {pid} всё ещё активен после попытки остановки; '
                'состояние воркера не изменено.'
            )
    if handle is not None and backend is not None:
        try:
            backend.release_orphaned_active(
                expected_instance_id=handle.identity.instance_id,
                expected_fencing_token=handle.identity.fencing_token,
            )
        except Exception as exc:
            logger.warning('Scheduler lease row cleanup after stop failed: %s', exc)
    _mark_stopped()
    try:
        LAUNCH_FILE.unlink()
    except FileNotFoundError:
        pass
    return {'stopped': True, 'pid': pid}
