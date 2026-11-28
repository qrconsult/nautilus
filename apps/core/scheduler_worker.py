"""Управление отдельным процессом `manage.py run_scheduler` из веб-интерфейса.

Запуск и остановка доступны только администраторам (проверка `is_staff`
выполняется в `api_system_services`). Ни один чужой процесс не должен быть
завершён: PID из файла запуска должен совпадать с PID в heartbeat воркера.
"""

from __future__ import annotations

import csv
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from django.conf import settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime

HEARTBEAT_NAME = 'market_data_scheduler'
WORKER_SOURCE = 'worker'
FRESH_LAUNCH_SEC = 60
HEARTBEAT_MAX_AGE_MIN = 15

BASE_DIR = Path(settings.BASE_DIR)
LAUNCH_FILE = BASE_DIR / 'memory' / 'scheduler_worker.json'
LOG_FILE = BASE_DIR / 'logs' / 'scheduler_web_launch.log'


class SchedulerWorkerError(RuntimeError):
    """Конфликт состояния воркера: 409 для вызывающего API."""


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


def register_worker_pid(pid: int | None = None, timeout_sec: float = 5.0) -> int | None:
    """Записать в файл запуска фактический PID воркера.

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
    if launch.get('pid') == worker_pid:
        return worker_pid
    payload = dict(launch)
    payload['launcher_pid'] = payload.get('pid')
    payload['pid'] = worker_pid
    try:
        LAUNCH_FILE.write_text(json.dumps(payload), encoding='utf-8')
    except OSError:
        return None
    return worker_pid


def spawn_worker() -> dict:
    """Запустить отдельный воркер; вернуть ``pid``, ``started_at``, ``status``."""
    from apps.core.runtime_manager import RuntimeServiceManager

    launch = read_launch()
    if launch and _launch_age_seconds(launch['started_at']) < FRESH_LAUNCH_SEC:
        raise SchedulerWorkerError('already active')
    if RuntimeServiceManager.external_scheduler_active() and external_scheduler_alive():
        raise SchedulerWorkerError('already active')
    hb_pid = _heartbeat_pid()
    if hb_pid is not None and pid_alive(hb_pid):
        raise SchedulerWorkerError('already active')

    LAUNCH_FILE.parent.mkdir(parents=True, exist_ok=True)
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    started_at = timezone.now().isoformat()
    try:
        with LOG_FILE.open('ab') as log_file:
            process = subprocess.Popen(
                [sys.executable, 'manage.py', 'run_scheduler'],
                cwd=str(BASE_DIR),
                env={**os.environ, 'NAUTILUS_SCHEDULER_SOURCE': WORKER_SOURCE},
                stdout=log_file,
                stderr=subprocess.STDOUT,
                **_detached_kwargs(),
            )
    except OSError as exc:
        raise SchedulerWorkerError(f'Не удалось запустить воркер: {exc}') from exc
    payload = {'pid': int(process.pid), 'started_at': started_at}
    LAUNCH_FILE.write_text(json.dumps(payload), encoding='utf-8')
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


def _mark_stopped() -> None:
    from apps.core.models import SystemHeartbeat

    SystemHeartbeat.objects.update_or_create(
        name=HEARTBEAT_NAME,
        defaults={'last_seen': timezone.now(), 'details': {
            'state': 'stopped', 'source': 'stopped', 'pid': None,
        }},
    )


def stop_worker() -> dict:
    """Остановить воркер, запущенный через интерфейс, и снять его heartbeat."""
    from apps.core.models import SystemHeartbeat

    launch = read_launch()
    if launch is None:
        raise SchedulerWorkerError(
            'Нет записи о запуске воркера через интерфейс; остановка заблокирована.'
        )
    pid = launch['pid']
    hb = SystemHeartbeat.objects.filter(name=HEARTBEAT_NAME).first()
    details = (hb.details or {}) if hb else {}
    if details.get('source') != WORKER_SOURCE or details.get('pid') != pid:
        raise SchedulerWorkerError(
            'Heartbeat воркера не совпадает с записью запуска; остановка заблокирована.'
        )
    if _heartbeat_age_minutes(hb) > HEARTBEAT_MAX_AGE_MIN:
        raise SchedulerWorkerError(
            'Heartbeat воркера устарел; остановка заблокирована, чтобы не задеть чужой процесс.'
        )

    if pid_alive(pid):
        _terminate_pid(pid)
        if pid_alive(pid):
            raise SchedulerWorkerError(
                f'Процесс воркера {pid} всё ещё активен после попытки остановки; '
                'состояние воркера не изменено.'
            )
    _mark_stopped()
    try:
        LAUNCH_FILE.unlink()
    except FileNotFoundError:
        pass
    return {'stopped': True, 'pid': pid}
