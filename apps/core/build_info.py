"""Сведения о сборке: какой коммит и из какой папки работает процесс.

Нужны, чтобы отличить дефект кода от устаревшего процесса. Долгоживущий
воркер держит код в памяти с момента старта: если репозиторий ушёл вперёд,
он продолжает работать по старой версии, и это выглядит как ошибка, которой
в коде уже нет.

Чтение сделано через файлы `.git`, без вызова git: команда нужна в каждом
цикле и на каждой загрузке страницы, а внешний процесс ради двух строк
слишком дорог. Если разобрать `.git` не удалось, пробуем git, и только
потом сдаёмся.
"""
from __future__ import annotations

import subprocess
from functools import lru_cache
from pathlib import Path

from django.conf import settings

SHORT_LEN = 12


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding='utf-8', errors='replace').strip()
    except OSError:
        return None


def _resolve_git_dir(repo: Path) -> Path | None:
    """Возвращает каталог `.git`, учитывая worktree (там `.git` — файл)."""
    marker = repo / '.git'
    if marker.is_dir():
        return marker
    if not marker.is_file():
        return None
    content = _read_text(marker) or ''
    if not content.startswith('gitdir:'):
        return None
    target = Path(content.split(':', 1)[1].strip())
    if not target.is_absolute():
        target = (repo / target).resolve()
    return target if target.is_dir() else None


def _commit_from_files(git_dir: Path) -> str | None:
    head = _read_text(git_dir / 'HEAD')
    if not head:
        return None
    if not head.startswith('ref:'):
        # Detached HEAD: в файле уже лежит хеш.
        return head[:SHORT_LEN]
    ref = head.split(':', 1)[1].strip()
    direct = _read_text(git_dir / ref)
    if direct:
        return direct[:SHORT_LEN]
    # Ссылка могла попасть в packed-refs после gc.
    packed = _read_text(git_dir / 'packed-refs') or ''
    for line in packed.splitlines():
        if line.startswith('#') or line.startswith('^'):
            continue
        parts = line.split()
        if len(parts) == 2 and parts[1] == ref:
            return parts[0][:SHORT_LEN]
    return None


def _commit_from_git(repo: Path) -> str | None:
    try:
        result = subprocess.run(
            ['git', 'rev-parse', f'--short={SHORT_LEN}', 'HEAD'],
            cwd=str(repo), capture_output=True, text=True, timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    value = (result.stdout or '').strip()
    return value or None


def _read_commit(repo: Path) -> str | None:
    git_dir = _resolve_git_dir(repo)
    if git_dir is not None:
        commit = _commit_from_files(git_dir)
        if commit:
            return commit
    return _commit_from_git(repo)


@lru_cache(maxsize=1)
def process_commit() -> str | None:
    """Коммит, с которым стартовал процесс. Считается один раз за жизнь."""
    return _read_commit(Path(settings.BASE_DIR))


def current_commit() -> str | None:
    """Коммит репозитория прямо сейчас, без кэша."""
    return _read_commit(Path(settings.BASE_DIR))


def build_details() -> dict:
    """Поля для heartbeat: что за версия и из какой папки работает процесс."""
    return {
        'git_commit': process_commit(),
        'workdir': str(Path(settings.BASE_DIR)),
    }


def _process_is_alive(details: dict) -> bool:
    """Существует ли ещё процесс, записавший heartbeat.

    Свежести метки недостаточно: остановленный или упавший воркер оставляет
    последнюю запись, и она выглядит «живой» ещё четверть часа. Если PID в
    метке нет (например, контейнер), доверяем свежести.
    """
    pid = details.get('pid')
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return True
    from apps.core.scheduler_worker import pid_alive

    return pid_alive(pid)


def describe_stale_process(details: dict | None, last_seen=None) -> dict | None:
    """Сравнивает версию процесса с репозиторием.

    Возвращает словарь для предупреждения на экране или None, если версии
    совпадают, сравнивать нечего или процесс уже не работает.

    Проверка живости обязательна: остановленный воркер оставляет в базе
    последнюю запись с прежним коммитом. Без неё экран сообщал бы
    «работает на старой версии» при полностью выключенной системе, и
    сообщение нельзя было бы отличить от настоящего рассинхрона.
    """
    details = details or {}
    running = details.get('git_commit')
    if not running:
        return None
    if not _heartbeat_is_fresh(last_seen):
        return None
    if not _process_is_alive(details):
        return None
    actual = current_commit()
    if not actual or actual == running:
        return None
    return {
        'running_commit': running,
        'repo_commit': actual,
        'workdir': details.get('workdir') or str(Path(settings.BASE_DIR)),
    }


def _heartbeat_is_fresh(last_seen, limit_minutes: int = 15) -> bool:
    """Жив ли процесс по метке heartbeat."""
    if last_seen is None:
        return False
    from django.utils import timezone

    age_minutes = (timezone.now() - last_seen).total_seconds() / 60.0
    return age_minutes <= limit_minutes
