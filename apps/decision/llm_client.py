"""Устойчивый вызов OpenAI-совместимых LLM с цепочкой фолбэков.

Каталог бесплатных облачных моделей (NVIDIA NIM) мигает: функция модели может
отдавать 404/503 несколько минут и оживать сама, а «рассуждающие» модели при
малом лимите токенов возвращают пустой контент. Профиль хранит одну модель,
поэтому без фолбэка любой сбой каталога роняет Советник, ИИ-вердикты и
LLM-разбор транскриптов. Здесь одна точка перебора: основная модель из
профиля, затем запасные из NAUTILUS_LLM_FALLBACK_MODELS.
"""

from __future__ import annotations

import json
import logging
import os
import urllib.error
import urllib.request

logger = logging.getLogger(__name__)

# Устойчиво работающая на бесплатном ключе небольшая модель: без «рассуждений»,
# отдаёт и текст, и строгий JSON. Используется как запасная, если запасные
# не заданы переменной окружения.
DEFAULT_FALLBACK_MODELS = 'nvidia/nemotron-3.5-bolt-e4b'


def fallback_models(primary: str | None) -> list[str]:
    """Цепочка перебора: основная модель, затем запасные из окружения.

    Дубликаты выкидываются, порядок сохраняется: основная всегда первая.
    """
    chain: list[str] = []
    p = (primary or '').strip()
    if p:
        chain.append(p)
    raw = (os.getenv('NAUTILUS_LLM_FALLBACK_MODELS') or DEFAULT_FALLBACK_MODELS).strip()
    for name in raw.split(','):
        name = name.strip()
        if name and name not in chain:
            chain.append(name)
    return chain


def chat_completions_with_fallback(
    base_url: str,
    api_key: str,
    models: list[str],
    messages: list[dict],
    *,
    max_tokens=None,
    timeout_sec=180,
    temperature=0.3,
    response_format=None,
    usage_out: dict | None = None,
    used_model_out: dict | None = None,
    reasoning_out: dict | None = None,
) -> str:
    """POST {base_url}/chat/completions по очереди для каждой модели из `models`.

    Возвращает контент первой модели, давшей непустой ответ. Сетевые ошибки,
    HTTP-сбои и пустой контент — повод попробовать следующую модель; когда
    не ответила ни одна, поднимается RuntimeError со списком причин (честно
    для пользователя: без указания, какая модель ответила, не остаётся).
    """
    url = base_url.rstrip('/') + '/chat/completions'
    notes: list[str] = []
    last_exc: Exception | None = None

    try:
        # bool — это не число секунд: True дало бы таймаут в одну секунду.
        timeout_value = 180.0 if isinstance(timeout_sec, bool) else float(timeout_sec)
    except (TypeError, ValueError):
        timeout_value = 180.0
    if not 0 < timeout_value < float('inf'):
        timeout_value = 180.0

    try:
        max_tokens_int = 0 if isinstance(max_tokens, bool) else int(max_tokens)
    except (TypeError, ValueError, OverflowError):
        max_tokens_int = 0

    for model in models:
        payload_data: dict = {'model': model, 'messages': messages, 'temperature': temperature}
        if max_tokens_int > 0:
            payload_data['max_tokens'] = max_tokens_int
        if response_format:
            payload_data['response_format'] = response_format
        headers = {'Content-Type': 'application/json'}
        if api_key:
            headers['Authorization'] = f'Bearer {api_key}'
        req = urllib.request.Request(
            url, data=json.dumps(payload_data).encode('utf-8'),
            headers=headers, method='POST',
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout_value) as resp:
                data = json.loads(resp.read().decode('utf-8'))
        except urllib.error.HTTPError as exc:
            body = ''
            try:
                body = exc.read().decode('utf-8', errors='replace')[:120]
            except Exception:
                pass
            last_exc = exc
            notes.append(f'{model}: HTTP {exc.code} {body}'.rstrip())
            logger.warning('LLM fallback: %s -> HTTP %s', model, exc.code)
            continue
        except Exception as exc:  # URLError, таймаут, битый JSON
            last_exc = exc
            notes.append(f'{model}: {type(exc).__name__} {str(exc)[:80]}')
            logger.warning('LLM fallback: %s -> %s', model, exc)
            continue

        choices = data.get('choices') or []
        msg_obj = (choices[0].get('message') or {}) if choices else {}
        content = str(msg_obj.get('content') or '').strip()
        if not content:
            notes.append(f'{model}: пустой ответ (токены ушли в рассуждения)')
            logger.warning('LLM fallback: %s -> пустой контент', model)
            continue

        if usage_out is not None and isinstance(data.get('usage'), dict):
            usage_out['tokens_in'] = data['usage'].get('prompt_tokens')
            usage_out['tokens_out'] = data['usage'].get('completion_tokens')
        if used_model_out is not None:
            used_model_out['model'] = model
        if reasoning_out is not None:
            reasoning_out['reasoning'] = str(
                msg_obj.get('reasoning_content') or msg_obj.get('reasoning') or ''
            ).strip()
        return content

    detail = '; '.join(notes[:3])
    raise RuntimeError(f'Ни одна модель не ответила ({detail})') from last_exc
