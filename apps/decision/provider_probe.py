"""Быстрый и полный тест LLM-провайдера.

Модуль отвечает на два разных вопроса, поэтому и режимов два.

Быстрый режим спрашивает у провайдера список моделей (`GET {base_url}/models`).
Это дешёвый запрос: у NVIDIA NIM он отвечает за 1-2 секунды, поэтому годится для
кнопки «Проверить подключение» в форме настроек.

Полный режим действительно генерирует ответ (`POST {base_url}/chat/completions`).
Он нужен потому, что список моделей ничего не говорит о том, ответит ли модель
на реальный запрос: рассуждающая модель на NVIDIA NIM тратит 48-88 секунд, а
одна модель (`z-ai/glm-5.3-flash`) не ответила и за 240 секунд. Поэтому таймаут
здесь отдельный и заметно больше, чем у быстрого режима.

Отдельный случай — рассуждающие модели с маленьким `max_tokens`: весь бюджет
уходит в `reasoning_content`, а `content` приходит пустым (наблюдалось при 32
токенах). Это не сбой провайдера, а неверная настройка лимита, поэтому такой
результат помечается `reasoning_only=True` и объясняется человеческим текстом.
Чтобы маленькое значение из профиля не давало ложный вердикт, запрос всегда
уходит с `max_tokens` не меньше `_PROBE_MAX_TOKENS_FLOOR`.

Ключ провайдера не попадает ни в `detail`, ни в текст исключения, ни в лог:
любой текст перед выдачей проходит через `_redact`, а `answer` — через
`_scrub_key` (замена ключа без обрезки: настоящий ответ портить нельзя).

Ограничение: оба режима работают только с OpenAI-совместимым протоколом
(`kind='openai_compat'`). У профилей Gemini и Anthropic другой протокол, поэтому
тест для них не делает запрос вовсе и честно сообщает об ограничении — иначе
4xx от чужого эндпоинта выглядел бы как сломанный провайдер.

Пустой `base_url` при заданном ключе — тоже отказ (`Не задан base_url.`):
подставлять публичный адрес OpenAI нельзя, иначе ключ другого провайдера уедет
на чужой хост.
"""

import logging
import shutil
import time

import requests

from apps.decision.provider_registry import CLI_PROVIDER_BINARIES, CLI_PROVIDER_KINDS
from apps.decision.ssrf_guard import is_safe_public_http_url

logger = logging.getLogger(__name__)

# Полный тест ждёт столько же, сколько рабочий запрос к рассуждающей модели:
# измеренный диапазон 48-88 секунд, плюс запас на сеть.
_FULL_TIMEOUT_SEC = 180
# Список моделей — лёгкий запрос; долгое ожидание здесь означало бы проблему с хостом.
_QUICK_TIMEOUT_SEC = 15
# Нижняя граница бюджета ответа в полном тесте: при меньшем значении
# рассуждающая модель не успевает дойти до `content`.
_PROBE_MAX_TOKENS_FLOOR = 200
_PROBE_PROMPT = 'Ответь ровно: ok'
_DEFAULT_BASE_URL = 'https://api.openai.com/v1'
_DETAIL_TEXT_LIMIT = 160
_SUPPORTED_KIND = 'openai_compat'
_UNSUPPORTED_KIND_DETAIL = (
    'Тест подключения поддерживает только OpenAI-совместимые провайдеры.'
)
_MISSING_BASE_URL_DETAIL = 'Не задан base_url.'
_UNSAFE_BASE_URL_DETAIL = 'Недопустимый base_url: адрес должен быть публичным http(s).'
# Ключ короче этого порога не может быть настоящим секретом провайдера; замена
# такого значения в тексте ответа только испортила бы его (см. `_scrub_key`).
_SCRUB_MIN_KEY_LEN = 8


def _kind(spec: dict) -> str:
    """Вид провайдера; отсутствующее значение считаем OpenAI-совместимым."""
    return str((spec or {}).get('kind') or _SUPPORTED_KIND).strip() or _SUPPORTED_KIND


def _preflight_problem(spec: dict) -> str:
    """Причина, по которой запрос делать нельзя, или пустая строка.

    Проверки стоят до любого сетевого вызова: тест существует ради честного
    вердикта, а запрос заведомо не туда даёт ложный отказ.
    """
    if _kind(spec) != _SUPPORTED_KIND:
        return _UNSUPPORTED_KIND_DETAIL
    raw_base_url = str((spec or {}).get('base_url') or '').strip()
    if not raw_base_url and _api_key(spec):
        # Публичный адрес OpenAI здесь не подстановка по умолчанию, а утечка:
        # ключ другого провайдера ушёл бы на чужой хост.
        return _MISSING_BASE_URL_DETAIL
    if raw_base_url and not is_safe_public_http_url(raw_base_url):
        # SSRF fail-closed: staff-configurable base_url не должен указывать
        # на loopback, private, link-local (включая cloud metadata
        # 169.254.169.254), reserved или multicast адреса. DNS-ошибка также
        # отклоняет URL (fail closed).
        return _UNSAFE_BASE_URL_DETAIL
    return ''


def _base_url(spec: dict) -> str:
    """Адрес API без хвостового слэша; пустое значение — публичный OpenAI."""
    raw = str((spec or {}).get('base_url') or '').strip().rstrip('/')
    return raw or _DEFAULT_BASE_URL


def _api_key(spec: dict) -> str:
    return str((spec or {}).get('api_key') or '').strip()


def _headers(spec: dict) -> dict:
    """Заголовки запроса: Bearer-ключ (если задан) плюс `extra_headers` поверх."""
    headers = {}
    key = _api_key(spec)
    if key:
        headers['Authorization'] = f'Bearer {key}'
    extra = (spec or {}).get('extra_headers') or {}
    if isinstance(extra, dict):
        for name, value in extra.items():
            if not name or value is None:
                continue
            headers[str(name)] = str(value)
    return headers


def _timeout_sec(spec: dict, default: float) -> float:
    """Таймаут из спецификации; мусор и неположительные значения дают значение по умолчанию."""
    try:
        value = float((spec or {}).get('timeout_sec') or default)
    except (TypeError, ValueError):
        return float(default)
    return value if value > 0 else float(default)


def _format_seconds(seconds: float) -> str:
    seconds = float(seconds or 0)
    if seconds == int(seconds):
        return str(int(seconds))
    return f'{seconds:.1f}'


def _scrub_key(text: object, spec: dict) -> str:
    """Текст без ключа провайдера, но без обрезки: настоящий ответ портить нельзя."""
    cleaned = str(text or '')
    key = _api_key(spec)
    # Замена идёт только для правдоподобных ключей. Короткое значение — не
    # секрет, а заглушка (в тестах и формах это 'k'), и его замена калечит сам
    # текст: при api_key='k' ответ «ok» превратился бы в «o***».
    if len(key) >= _SCRUB_MIN_KEY_LEN and key in cleaned:
        cleaned = cleaned.replace(key, '***')
    return cleaned


def _redact(text: object, spec: dict) -> str:
    """Однострочный обрезанный текст без ключа провайдера.

    Здесь ключ вырезается безусловно, при любой длине: это путь для `detail`,
    выдержек из тела ответа и логов, где маскировка важнее читаемости. Порог
    `_SCRUB_MIN_KEY_LEN` относится только к `_scrub_key` (поле `answer`).
    """
    cleaned = ' '.join(str(text or '').split())
    key = _api_key(spec)
    if key and key in cleaned:
        cleaned = cleaned.replace(key, '***')
    return cleaned[:_DETAIL_TEXT_LIMIT]


def _response_excerpt(response, spec: dict) -> str:
    """Короткая выдержка из тела ответа — только для объяснения ошибки."""
    try:
        text = response.text or ''
    except Exception:  # noqa: BLE001 - тело нужно лишь как подсказка
        return ''
    return _redact(text, spec)


def _http_error_detail(response, spec: dict) -> str:
    status = getattr(response, 'status_code', None)
    detail = f'Провайдер ответил HTTP {status}.'
    excerpt = _response_excerpt(response, spec)
    if excerpt:
        detail = f'{detail} Ответ: {excerpt}'
    return detail


def _elapsed(started: float) -> float:
    return round(time.monotonic() - started, 3)


def _probe_cli_quick(kind: str) -> dict:
    binary = CLI_PROVIDER_BINARIES[kind]
    if not shutil.which(binary):
        return {
            'ok': False,
            'mode': 'quick',
            'elapsed_sec': 0.0,
            'models': [],
            'detail': f"CLI '{binary}' не найден в PATH.",
        }
    started = time.monotonic()
    from apps.decision.advisor import NautilusAdvisorService

    res = NautilusAdvisorService.list_models(kind, refresh=True)
    elapsed = _elapsed(started)
    if not res.get('ok'):
        return {
            'ok': False,
            'mode': 'quick',
            'elapsed_sec': elapsed,
            'models': [],
            'detail': str(res.get('detail') or f"CLI '{binary}' не ответил."),
        }
    models = list(res.get('models') or [])
    return {
        'ok': True,
        'mode': 'quick',
        'elapsed_sec': elapsed,
        'models': models,
        'detail': str(res.get('detail') or f'CLI {binary} доступен. Найдено моделей: {len(models)}.'),
    }


def _probe_cli_full(kind: str, spec: dict) -> dict:
    binary = CLI_PROVIDER_BINARIES[kind]
    if not shutil.which(binary):
        return {
            'ok': False,
            'mode': 'full',
            'elapsed_sec': 0.0,
            'answer': '',
            'detail': f"CLI '{binary}' не найден в PATH.",
            'reasoning_only': False,
        }
    started = time.monotonic()
    model = str((spec or {}).get('default_model') or '').strip()
    timeout = _timeout_sec(spec, 90.0)
    from apps.decision import advisor

    try:
        if kind == 'opencode_cli':
            answer = advisor._call_opencode_cli(_PROBE_PROMPT, model=model)
        elif kind == 'agy_cli':
            answer = advisor._call_agy_cli(_PROBE_PROMPT, model=model, timeout_sec=timeout)
        else:
            answer = advisor._call_hermes_cli(_PROBE_PROMPT, model=model)
    except Exception as exc:  # noqa: BLE001 - показываем причину в интерфейсе
        elapsed = _elapsed(started)
        return {
            'ok': False,
            'mode': 'full',
            'elapsed_sec': elapsed,
            'answer': '',
            'detail': advisor._describe_provider_error(exc),
            'reasoning_only': False,
        }
    elapsed = _elapsed(started)
    clean_answer = str(answer or '').strip()
    if not clean_answer:
        return {
            'ok': False,
            'mode': 'full',
            'elapsed_sec': elapsed,
            'answer': '',
            'detail': f'CLI {binary} вернул пустой ответ.',
            'reasoning_only': False,
        }
    return {
        'ok': True,
        'mode': 'full',
        'elapsed_sec': elapsed,
        'answer': clean_answer,
        'detail': f'CLI {binary} ответил за {_format_seconds(elapsed)} с.',
        'reasoning_only': False,
    }


def probe_quick(spec: dict) -> dict:
    """Проверить подключение по списку моделей провайдера.

    Возвращает `ok`, `mode` ('quick'), `elapsed_sec`, `models` (отсортированные
    идентификаторы) и `detail` — предложение по-русски.
    """
    spec = spec or {}
    kind = _kind(spec)
    if kind in CLI_PROVIDER_KINDS:
        return _probe_cli_quick(kind)
    problem = _preflight_problem(spec)
    if problem:
        return {
            'ok': False,
            'mode': 'quick',
            'elapsed_sec': 0.0,
            'models': [],
            'detail': problem,
        }
    started = time.monotonic()
    # Быстрый режим ограничен сверху, а не растянут профилем: у сохранённого
    # профиля timeout_sec=180, и кнопка «Проверить» висела бы три минуты.
    timeout = min(_timeout_sec(spec, _QUICK_TIMEOUT_SEC), _QUICK_TIMEOUT_SEC)
    try:
        response = requests.get(
            f'{_base_url(spec)}/models',
            headers=_headers(spec),
            timeout=timeout,
            allow_redirects=False,
        )
    except requests.Timeout:
        return {
            'ok': False,
            'mode': 'quick',
            'elapsed_sec': _elapsed(started),
            'models': [],
            'detail': (
                f'Таймаут: провайдер не отдал список моделей за '
                f'{_format_seconds(timeout)} с.'
            ),
        }
    except Exception as exc:  # noqa: BLE001 - причину показываем в интерфейсе
        logger.warning('Быстрый тест провайдера не удался: %s', _redact(exc, spec))
        return {
            'ok': False,
            'mode': 'quick',
            'elapsed_sec': _elapsed(started),
            'models': [],
            'detail': f'Ошибка запроса: {_redact(exc, spec) or "неизвестная"}',
        }

    elapsed = _elapsed(started)
    if getattr(response, 'status_code', None) != 200:
        return {
            'ok': False,
            'mode': 'quick',
            'elapsed_sec': elapsed,
            'models': [],
            'detail': _http_error_detail(response, spec),
        }

    try:
        payload = response.json() or {}
    except ValueError:
        return {
            'ok': False,
            'mode': 'quick',
            'elapsed_sec': elapsed,
            'models': [],
            'detail': 'Не удалось разобрать ответ провайдера: ожидался JSON.',
        }
    if not isinstance(payload, dict):
        payload = {}

    rows = payload.get('data') or payload.get('models') or []
    models = sorted({
        str(item.get('id') or item.get('name') or '').strip()
        for item in rows
        if isinstance(item, dict) and (item.get('id') or item.get('name'))
    })
    return {
        'ok': True,
        'mode': 'quick',
        'elapsed_sec': elapsed,
        'models': models,
        'detail': (
            f'Провайдер доступен за {_format_seconds(elapsed)} с. '
            f'Найдено моделей: {len(models)}.'
        ),
    }


def probe_full(spec: dict) -> dict:
    """Сгенерировать настоящий ответ и замерить время.

    Возвращает `ok`, `mode` ('full'), `elapsed_sec`, `answer` (пустая строка,
    если провайдер её не вернул), `detail` и `reasoning_only`.

    `reasoning_only=True` означает: модель израсходовала бюджет на
    `reasoning_content` и не дошла до `content`. Это отдельный, понятный
    результат — лимит токенов мал, а не провайдер сломан.
    """
    spec = spec or {}
    kind = _kind(spec)
    if kind in CLI_PROVIDER_KINDS:
        return _probe_cli_full(kind, spec)
    problem = _preflight_problem(spec)
    if problem:
        return {
            'ok': False,
            'mode': 'full',
            'elapsed_sec': 0.0,
            'answer': '',
            'detail': problem,
            'reasoning_only': False,
        }
    started = time.monotonic()
    timeout = _timeout_sec(spec, _FULL_TIMEOUT_SEC)
    try:
        configured = int((spec or {}).get('max_tokens') or 0)
    except (TypeError, ValueError):
        configured = 0
    # Маленький лимит из профиля не должен превращать рабочую модель в
    # «только рассуждения»: тест всегда даёт достаточно места для ответа.
    max_tokens = max(_PROBE_MAX_TOKENS_FLOOR, configured)

    headers = _headers(spec)
    headers.setdefault('Content-Type', 'application/json')
    body = {
        'model': str(spec.get('default_model') or '').strip(),
        'messages': [{'role': 'user', 'content': _PROBE_PROMPT}],
        'max_tokens': max_tokens,
        'temperature': 0.1,
    }

    try:
        response = requests.post(
            f'{_base_url(spec)}/chat/completions',
            json=body,
            headers=headers,
            timeout=timeout,
            allow_redirects=False,
        )
    except requests.Timeout:
        return {
            'ok': False,
            'mode': 'full',
            'elapsed_sec': _elapsed(started),
            'answer': '',
            'detail': (
                f'Таймаут: провайдер не ответил за {_format_seconds(timeout)} с. '
                f'Рассуждающие модели иногда отвечают 48-88 секунд — '
                f'проверьте значение таймаута в профиле.'
            ),
            'reasoning_only': False,
        }
    except Exception as exc:  # noqa: BLE001 - причину показываем в интерфейсе
        logger.warning('Полный тест провайдера не удался: %s', _redact(exc, spec))
        return {
            'ok': False,
            'mode': 'full',
            'elapsed_sec': _elapsed(started),
            'answer': '',
            'detail': f'Ошибка запроса: {_redact(exc, spec) or "неизвестная"}',
            'reasoning_only': False,
        }

    elapsed = _elapsed(started)
    if getattr(response, 'status_code', None) != 200:
        return {
            'ok': False,
            'mode': 'full',
            'elapsed_sec': elapsed,
            'answer': '',
            'detail': _http_error_detail(response, spec),
            'reasoning_only': False,
        }

    try:
        payload = response.json() or {}
    except ValueError:
        return {
            'ok': False,
            'mode': 'full',
            'elapsed_sec': elapsed,
            'answer': '',
            'detail': 'Не удалось разобрать ответ провайдера: ожидался JSON.',
            'reasoning_only': False,
        }

    if not isinstance(payload, dict):
        payload = {}

    message = {}
    finish_reason = ''
    choices = payload.get('choices') or []
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        message = choices[0].get('message') or {}
        finish_reason = str(choices[0].get('finish_reason') or '')
    if not isinstance(message, dict):
        message = {}

    content = message.get('content') or ''
    if not isinstance(content, str):
        content = str(content)
    reasoning = message.get('reasoning_content') or ''
    if not isinstance(reasoning, str):
        reasoning = str(reasoning)

    if content.strip():
        return {
            'ok': True,
            'mode': 'full',
            'elapsed_sec': elapsed,
            # Ключ мог вернуться в самом ответе (эхо промпта, отладка провайдера):
            # вырезаем его, не обрезая текст ответа.
            'answer': _scrub_key(content, spec),
            'detail': f'Модель ответила за {_format_seconds(elapsed)} с.',
            'reasoning_only': False,
        }

    # Обрыв по бюджету провайдер может сообщить двумя способами: текстом
    # рассуждений или finish_reason='length'. Это один и тот же исход —
    # лимит кончился раньше, чем модель дошла до ответа.
    if reasoning.strip() or finish_reason == 'length':
        if reasoning.strip():
            detail = (
                f'Модель потратила весь лимит на рассуждения и не вернула ответ '
                f'за {_format_seconds(elapsed)} с. Увеличьте max_tokens в профиле.'
            )
        else:
            detail = (
                f'Провайдер оборвал ответ по лимиту токенов за '
                f'{_format_seconds(elapsed)} с. Увеличьте max_tokens в профиле.'
            )
        return {
            'ok': False,
            'mode': 'full',
            'elapsed_sec': elapsed,
            'answer': '',
            'detail': detail,
            'reasoning_only': True,
        }

    return {
        'ok': False,
        'mode': 'full',
        'elapsed_sec': elapsed,
        'answer': '',
        'detail': f'Провайдер вернул пустой ответ за {_format_seconds(elapsed)} с.',
        'reasoning_only': False,
    }
