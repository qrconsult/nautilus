"""Опрос очереди лабораторных задач и постановка задач в очередь."""

import json
import uuid

from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.views.decorators.http import require_http_methods

from apps.core.runtime_manager import RuntimeServiceManager
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.strategies.lab_jobs import KINDS, LabJobManager
from apps.strategies.models import LabJob


def _error(message: str, status: int = 400) -> JsonResponse:
    return JsonResponse({'ok': False, 'error': str(message)}, status=status)


def _as_id(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


@login_required
@require_http_methods(['GET', 'POST'])
def api_lab_jobs(request):
    """GET ?job_id=… — статус одной задачи; POST action=enqueue — новая задача."""
    if request.method == 'GET':
        job_id = str(request.GET.get('job_id') or '').strip()
        if job_id:
            try:
                parsed_id = uuid.UUID(job_id)
            except (ValueError, AttributeError, TypeError):
                return _error("Задача не найдена.", 404)
            job = LabJob.objects.filter(id=parsed_id).first()
            if job is None or job.created_by_id != request.user.id:
                return _error("Задача не найдена.", 404)
            return JsonResponse({'ok': True, 'job': LabJobManager.serialize(job)})
        return JsonResponse({
            'ok': True,
            'jobs': LabJobManager.list_recent(limit=5, user_id=request.user.id),
        })

    try:
        data = json.loads(request.body.decode('utf-8')) if request.body else {}
    except (ValueError, UnicodeDecodeError):
        return _error("Некорректный JSON в теле запроса.")
    if not isinstance(data, dict):
        return _error("Тело запроса должно быть JSON-объектом.")
    if str(data.get('action') or '') != 'enqueue':
        return _error(f"Неизвестное действие: {data.get('action') or ''}")

    kind = str(data.get('kind') or '').strip()
    if kind not in KINDS:
        return _error("Неизвестный тип задачи.")
    if kind == 'scheduler_once':
        if not request.user.is_staff:
            return _error(
                "Разовый цикл планировщика доступен только администратору.", 403,
            )
        if RuntimeServiceManager.external_scheduler_active():
            return _error(
                "Внешний планировщик активен: разовый цикл недоступен.", 409,
            )

    account_id = _as_id(data.get('account_id'))
    if account_id is None:
        return _error("Не указан аккаунт.")
    account = ExchangeAccount.objects.filter(user=request.user, id=account_id).first()
    if account is None:
        return _error("Аккаунт не найден.", 404)

    pair = None
    pair_id = _as_id(data.get('pair_id'))
    if pair_id is not None:
        pair = TradingPair.objects.filter(id=pair_id, exchange=account).first()
        if pair is None:
            return _error("Пара не найдена.", 404)

    params = data.get('params') or {}
    if not isinstance(params, dict):
        return _error("Параметры задачи должны быть объектом.")

    try:
        job, reused = LabJobManager.enqueue_or_reuse(
            kind=kind, account=account, pair=pair, params=params,
            user_id=request.user.id,
        )
    except PermissionError as exc:
        return _error(str(exc), 403)
    except ValueError as exc:
        return _error(str(exc))

    return JsonResponse({
        'ok': True,
        'reused': reused,
        'job_id': str(job.id),
        'job': LabJobManager.serialize(job),
    }, status=200 if reused else 202)
