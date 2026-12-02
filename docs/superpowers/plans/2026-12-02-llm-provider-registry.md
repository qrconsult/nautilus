# Реестр LLM-провайдеров Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Дать системе реестр LLM-провайдеров с ручным добавлением, полным списком моделей и честным тестом подключения, и подключить выбранный профиль к чату Советника и к теневому проходу вердиктов.

**Architecture:** Новая модель `LLMProviderProfile` хранит провайдера целиком (тип, адрес, ключ, модель, лимиты). Активный профиль выбирается одним FK в `SystemGlobalSettings`. `NautilusAdvisorService.get_config()` остаётся единственной точкой сборки конфигурации, поэтому существующие потребители (`event_extractor`, `vector_store`) не меняются. Вердикты получают отдельный резолвер `resolve_call_config()` и ветку `openai_compat`.

**Tech Stack:** Django 5, SQLite, `EncryptedCharField` (Fernet), `openai` SDK, `requests`, ванильный JS в `templates/advisor.html`.

**Spec:** `docs/superpowers/specs/2026-12-02-llm-provider-registry-design.md`

## Global Constraints

- Риск на сделку 1 %, `allow_live_trading=False`, режимы `SIGNALS` / `WATCHLIST` не меняются.
- Ключ провайдера хранится только в `EncryptedCharField` и никогда не возвращается в API и шаблон.
- Подписи интерфейса — на русском, без иероглифов и emoji.
- Новые поля с таймаутами: Советник 180 с, вердикты 120 с на вызов, 300 с на проход, партия 5.
- `quant_local`, `hermes_cli`, `opencode_cli` остаются бэкендами, профилями не становятся.
- Список моделей не фильтруется; допускается только текстовая пометка.
- Команда тестов: `cd D:\qrconsult_backup\nautilus; $env:PYTHONPATH=(Get-Location).Path; $env:PYTHONIOENCODING="utf-8"; & ".venv\Scripts\python.exe" manage.py test <label> --parallel 1`.
- `Ran`/`OK` пишутся в stderr: проверять `> out 2> err` и `$LASTEXITCODE`, а не `Select-Object -Last`.

## Review Focus

1. **Профиль без ключа.** Пользователь добавляет провайдера, забывает ключ. Ожидание: профиль сохраняется, но не становится активным и нигде не выглядит настроенным. Иначе система решит, что ИИ готов, и вердикты будут падать.
2. **Модель не отвечает.** `z-ai/glm-5.3-flash` молчит дольше 240 с. Ожидание: тест говорит «таймаут 180 с» с явным текстом, а не «ключ задан». Иначе подключение выглядит рабочим и падает на первом сигнале.
3. **Пустой ответ при непустом рассуждении.** Reasoning-модель тратит бюджет на `reasoning_content` и возвращает пустой `content`. Ожидание: тест различает эти случаи и говорит «модель израсходовала бюджет на рассуждение».
4. **Утечка ключа.** Ключ передаётся в шаблон или в JSON ответа. Ожидание: наружу уходит только `has_api_key: true`, ключ никогда.
5. **Первая модель в списке — не чат-модель.** У NVIDIA первой идёт `bigcode/starcoder2-15b`. Ожидание: модель не подставляется автоматически, пользователь выбирает вручную.

---

### Task 1: Модель данных — профиль провайдера и активный профиль

**Files:**
- Modify: `apps/decision/models.py`
- Modify: `apps/accounts/models.py`
- Modify: `apps/decision/admin.py`
- Create: `apps/decision/migrations/0005_llmproviderprofile.py`
- Create: `apps/accounts/migrations/0025_active_llm_profile.py`
- Test: `apps/decision/tests_provider_profiles.py`

**Interfaces:**
- Consumes: `apps.core.fields.EncryptedCharField`.
- Produces: `LLMProviderProfile` с полями `name`, `kind`, `base_url`, `api_key`, `default_model`, `max_tokens`, `timeout_sec`, `extra_headers`, `is_active`, `has_key`; `SystemGlobalSettings.active_llm_profile` (FK, `null=True`, `SET_NULL`).

- [ ] **Step 1: Write the failing test**

```python
from django.test import TestCase

from apps.accounts.models import SystemGlobalSettings
from apps.decision.models import LLMProviderProfile


class LLMProviderProfileModelTests(TestCase):
    def test_profile_stores_key_encrypted(self):
        profile = LLMProviderProfile.objects.create(
            name='NVIDIA NIM',
            kind='openai_compat',
            base_url='https://integrate.api.nvidia.com/v1',
            api_key='nvapi-secret',
            default_model='minimaxai/minimax-m3.1-flash',
        )
        profile.refresh_from_db()
        self.assertEqual(profile.api_key, 'nvapi-secret')
        self.assertTrue(profile.has_key)
        raw = LLMProviderProfile.objects.filter(pk=profile.pk).values_list('api_key', flat=True).get()
        self.assertTrue(str(raw).startswith('enc:v1:'))

    def test_has_key_false_for_blank_key(self):
        profile = LLMProviderProfile.objects.create(name='Без ключа', kind='openai_compat')
        self.assertFalse(profile.has_key)

    def test_active_profile_is_nullable_and_cleared_on_delete(self):
        profile = LLMProviderProfile.objects.create(name='OpenRouter', kind='openai_compat')
        settings = SystemGlobalSettings.get_settings()
        settings.active_llm_profile = profile
        settings.save()
        self.assertEqual(SystemGlobalSettings.get_settings().active_llm_profile_id, profile.pk)
        profile.delete()
        settings.refresh_from_db()
        self.assertIsNone(settings.active_llm_profile_id)
```

- [ ] **Step 2: Run test to verify it fails**

Run: `manage.py test apps.decision.tests_provider_profiles.LLMProviderProfileModelTests --parallel 1`
Expected: FAIL with `ImportError: cannot import name 'LLMProviderProfile'`.

- [ ] **Step 3: Implement the model**

В `apps/decision/models.py`:

```python
class LLMProviderProfile(models.Model):
    """Сохранённый провайдер: адрес, ключ, модель и лимиты вызова."""

    KIND_CHOICES = [
        ('openai_compat', 'OpenAI-совместимый'),
        ('google', 'Google Gemini'),
        ('anthropic', 'Anthropic'),
    ]

    name = models.CharField(max_length=64)
    kind = models.CharField(max_length=24, choices=KIND_CHOICES, default='openai_compat')
    base_url = models.CharField(max_length=240, blank=True)
    api_key = EncryptedCharField(max_length=512, blank=True)
    default_model = models.CharField(max_length=120, blank=True)
    max_tokens = models.PositiveIntegerField(default=4000)
    timeout_sec = models.PositiveSmallIntegerField(default=180)
    extra_headers = models.JSONField(default=dict, blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']
        verbose_name = 'Профиль LLM-провайдера'
        verbose_name_plural = 'Профили LLM-провайдеров'

    def __str__(self):
        return self.name

    @property
    def has_key(self) -> bool:
        return bool(self.api_key)
```

В `apps/accounts/models.py` внутри `SystemGlobalSettings`:

```python
    active_llm_profile = models.ForeignKey(
        'decision.LLMProviderProfile', null=True, blank=True,
        on_delete=models.SET_NULL, related_name='+',
        help_text='Действующий провайдер ИИ для чата и теневых вердиктов',
    )
```

В `apps/decision/admin.py` добавить импорт `LLMProviderProfile` и регистрацию:

```python
@admin.register(LLMProviderProfile)
class LLMProviderProfileAdmin(admin.ModelAdmin):
    list_display = ('name', 'kind', 'default_model', 'base_url', 'is_active', 'updated_at')
    list_filter = ('kind', 'is_active')
    search_fields = ('name', 'default_model', 'base_url')
    exclude = ('api_key',)
```

- [ ] **Step 4: Create migrations**

Run: `manage.py makemigrations decision --name llmproviderprofile`
Run: `manage.py makemigrations accounts --name active_llm_profile`
Expected: `0005_llmproviderprofile.py` и `0025_active_llm_profile.py`.

- [ ] **Step 5: Run test to verify it passes**

Run: `manage.py test apps.decision.tests_provider_profiles.LLMProviderProfileModelTests --parallel 1`
Expected: PASS, 3 tests.

- [ ] **Step 6: Commit**

```bash
git add apps/decision/models.py apps/accounts/models.py apps/decision/admin.py apps/decision/migrations/0005_llmproviderprofile.py apps/accounts/migrations/0025_active_llm_profile.py apps/decision/tests_provider_profiles.py
git commit -m "feat(decision): модель профиля LLM-провайдера и активный профиль"
```

---

### Task 2: `get_config()` собирает конфигурацию из активного профиля

**Files:**
- Modify: `apps/decision/advisor.py:630-658`
- Test: `apps/decision/tests_provider_profiles.py`

**Interfaces:**
- Consumes: `LLMProviderProfile`, `SystemGlobalSettings.active_llm_profile`.
- Produces: `NautilusAdvisorService.get_config(mask_secret=False) -> dict` с прежними ключами (`backend`, `model`, `base_url`, `api_key`, `system_prompt`, `reasoning_effort`, `show_reasoning`, `attach_market_context`) плюс `profile_id`, `profile_name`, `max_tokens`, `timeout_sec`.

- [ ] **Step 1: Write the failing test**

```python
class AdvisorConfigFromProfileTests(TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.patcher = patch(
            'apps.decision.advisor._config_path',
            return_value=Path(self.tmp) / 'advisor_config.json',
        )
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    def test_active_profile_overrides_file_config(self):
        profile = LLMProviderProfile.objects.create(
            name='NVIDIA NIM', kind='openai_compat',
            base_url='https://integrate.api.nvidia.com/v1',
            api_key='nvapi-secret',
            default_model='minimaxai/minimax-m3.1-flash',
            max_tokens=4000, timeout_sec=180,
        )
        settings = SystemGlobalSettings.get_settings()
        settings.active_llm_profile = profile
        settings.save()

        cfg = NautilusAdvisorService.get_config(mask_secret=False)
        self.assertEqual(cfg['backend'], 'openai_compat')
        self.assertEqual(cfg['model'], 'minimaxai/minimax-m3.1-flash')
        self.assertEqual(cfg['base_url'], 'https://integrate.api.nvidia.com/v1')
        self.assertEqual(cfg['api_key'], 'nvapi-secret')
        self.assertEqual(cfg['max_tokens'], 4000)
        self.assertEqual(cfg['timeout_sec'], 180)
        self.assertEqual(cfg['profile_id'], profile.pk)

    def test_profile_without_key_falls_back_to_advisor_credential(self):
        AdvisorCredential.set_key('sk-global')
        profile = LLMProviderProfile.objects.create(
            name='OpenRouter', kind='openai_compat',
            base_url='https://openrouter.ai/api/v1', api_key='',
        )
        settings = SystemGlobalSettings.get_settings()
        settings.active_llm_profile = profile
        settings.save()

        cfg = NautilusAdvisorService.get_config(mask_secret=False)
        self.assertEqual(cfg['api_key'], 'sk-global')

    def test_no_profile_keeps_legacy_behaviour(self):
        SystemGlobalSettings.get_settings()
        cfg = NautilusAdvisorService.get_config(mask_secret=False)
        self.assertEqual(cfg['backend'], 'quant_local')
        self.assertIsNone(cfg.get('profile_id'))
```

- [ ] **Step 2: Run test to verify it fails**

Run: `manage.py test apps.decision.tests_provider_profiles.AdvisorConfigFromProfileTests --parallel 1`
Expected: FAIL — `cfg['backend']` остаётся `quant_local`, `profile_id` отсутствует.

- [ ] **Step 3: Implement profile overlay in `get_config`**

После чтения файла и до проверки `ALLOWED_BACKENDS` вставить наложение профиля:

```python
        profile = _active_llm_profile()
        if profile is not None:
            cfg['backend'] = profile.kind
            cfg['model'] = profile.default_model
            cfg['base_url'] = profile.base_url
            cfg['max_tokens'] = profile.max_tokens
            cfg['timeout_sec'] = profile.timeout_sec
            cfg['profile_id'] = profile.pk
            cfg['profile_name'] = profile.name
            if profile.api_key:
                cfg['api_key'] = profile.api_key
```

Добавить модульную функцию рядом с `_config_path`:

```python
def _active_llm_profile():
    """Активный профиль провайдера или None, если реестр не используется."""
    from apps.accounts.models import SystemGlobalSettings

    settings = SystemGlobalSettings.get_settings()
    return settings.active_llm_profile
```

В `DEFAULT_ADVISOR_CONFIG` добавить `'max_tokens': 4000`, `'timeout_sec': 180`. Ветку `if not cfg.get('api_key')` оставить после наложения профиля — она и даёт fallback на `AdvisorCredential`.

- [ ] **Step 4: Run test to verify it passes**

Run: `manage.py test apps.decision.tests_provider_profiles.AdvisorConfigFromProfileTests --parallel 1`
Expected: PASS, 3 tests.

- [ ] **Step 5: Run existing advisor tests for regressions**

Run: `manage.py test apps.decision.tests_advisor --parallel 1`
Expected: PASS, без новых падений.

- [ ] **Step 6: Commit**

```bash
git add apps/decision/advisor.py apps/decision/tests_provider_profiles.py
git commit -m "feat(advisor): конфигурация собирается из активного профиля"
```

---

### Task 3: Список моделей принимает адрес и ключ из черновика

**Files:**
- Modify: `apps/decision/advisor.py:582-583`, `apps/decision/advisor.py:719-814`
- Test: `apps/decision/tests_provider_profiles.py`

**Interfaces:**
- Consumes: `get_config()` из Task 2.
- Produces: `NautilusAdvisorService.list_models(backend='', refresh=False, *, base_url=None, api_key=None) -> dict`; `_fetch_models(cls, backend, *, base_url=None, api_key=None) -> tuple[list[str], str]`. Кэш ключуется `(backend, base_url)`.

- [ ] **Step 1: Write the failing test**

```python
class ListModelsDraftTests(TestCase):
    @patch('apps.decision.advisor.requests.get')
    def test_draft_base_url_and_key_are_used(self, mock_get):
        mock_get.return_value.status_code = 200
        mock_get.return_value.json.return_value = {
            'data': [{'id': 'minimaxai/minimax-m3.1-flash'}, {'id': 'z-ai/glm-5.3-flash'}],
        }

        result = NautilusAdvisorService.list_models(
            'openai_compat', refresh=True,
            base_url='https://integrate.api.nvidia.com/v1',
            api_key='nvapi-secret',
        )

        self.assertTrue(result['ok'])
        self.assertEqual(result['models'], ['minimaxai/minimax-m3.1-flash', 'z-ai/glm-5.3-flash'])
        called_url = mock_get.call_args[0][0]
        self.assertEqual(called_url, 'https://integrate.api.nvidia.com/v1/models')
        self.assertEqual(
            mock_get.call_args[1]['headers']['Authorization'], 'Bearer nvapi-secret',
        )

    @patch('apps.decision.advisor.requests.get')
    def test_cache_is_keyed_by_base_url(self, mock_get):
        mock_get.return_value.status_code = 200
        mock_get.return_value.json.return_value = {'data': [{'id': 'model-a'}]}
        NautilusAdvisorService.list_models(
            'openai_compat', refresh=True, base_url='https://a.example/v1', api_key='k1',
        )
        # Второй вызов без refresh: при кэше по одному backend он вернул бы
        # список первого адреса и не сходил бы на второй.
        NautilusAdvisorService.list_models(
            'openai_compat', refresh=False, base_url='https://b.example/v1', api_key='k2',
        )
        urls = [c[0][0] for c in mock_get.call_args_list]
        self.assertEqual(urls, ['https://a.example/v1/models', 'https://b.example/v1/models'])
```

- [ ] **Step 2: Run test to verify it fails**

Run: `manage.py test apps.decision.tests_provider_profiles.ListModelsDraftTests --parallel 1`
Expected: FAIL — `list_models() got an unexpected keyword argument 'base_url'`.

- [ ] **Step 3: Implement draft-aware model listing**

`list_models` получает параметры `base_url=None, api_key=None` и передаёт их в `_fetch_models`. `_fetch_models` для `openai_compat` использует:

```python
            base = (base_url or cfg.get('base_url') or 'https://api.openai.com/v1').rstrip('/')
            key = api_key or cfg.get('api_key') or ''
```

Ключ кэша:

```python
        cache_key = (backend, (base_url or '').rstrip('/'))
        cached = _MODELS_CACHE.get(cache_key)
```

и запись `_MODELS_CACHE[cache_key] = (now, result)`.

- [ ] **Step 4: Run test to verify it passes**

Run: `manage.py test apps.decision.tests_provider_profiles.ListModelsDraftTests --parallel 1`
Expected: PASS, 2 tests.

- [ ] **Step 5: Commit**

```bash
git add apps/decision/advisor.py apps/decision/tests_provider_profiles.py
git commit -m "fix(advisor): список моделей берёт адрес и ключ из черновика"
```

---

### Task 4: Тест провайдера — быстрый и полный

**Files:**
- Create: `apps/decision/provider_probe.py`
- Test: `apps/decision/tests_provider_profiles.py`

**Interfaces:**
- Consumes: `requests`.
- Produces:
  - `probe_quick(spec: dict) -> dict` — ключи `ok`, `mode`, `elapsed_sec`, `models`, `detail`.
  - `probe_full(spec: dict) -> dict` — ключи `ok`, `mode`, `elapsed_sec`, `answer`, `detail`, `reasoning_only`.
  - `spec` — словарь с ключами `kind`, `base_url`, `api_key`, `default_model`, `max_tokens`, `timeout_sec`, `extra_headers`.

- [ ] **Step 1: Write the failing test**

```python
class ProviderProbeTests(TestCase):
    @patch('apps.decision.provider_probe.requests.get')
    def test_quick_reports_models_and_elapsed(self, mock_get):
        mock_get.return_value.status_code = 200
        mock_get.return_value.json.return_value = {'data': [{'id': 'm1'}, {'id': 'm2'}]}

        result = probe_quick({
            'kind': 'openai_compat', 'base_url': 'https://x.example/v1',
            'api_key': 'k', 'timeout_sec': 5,
        })
        self.assertTrue(result['ok'])
        self.assertEqual(result['models'], ['m1', 'm2'])
        self.assertIn('2', result['detail'])

    @patch('apps.decision.provider_probe.requests.get')
    def test_quick_reports_http_error_text(self, mock_get):
        mock_get.return_value.status_code = 401
        mock_get.return_value.text = '{"error":"invalid key"}'

        result = probe_quick({'kind': 'openai_compat', 'base_url': 'https://x.example/v1', 'api_key': 'bad'})
        self.assertFalse(result['ok'])
        self.assertIn('401', result['detail'])

    @patch('apps.decision.provider_probe.requests.post')
    def test_full_reports_answer_and_elapsed(self, mock_post):
        mock_post.return_value.status_code = 200
        mock_post.return_value.json.return_value = {
            'choices': [{'message': {'content': 'ok'}}],
        }

        result = probe_full({
            'kind': 'openai_compat', 'base_url': 'https://x.example/v1',
            'api_key': 'k', 'default_model': 'm1', 'max_tokens': 4000, 'timeout_sec': 5,
        })
        self.assertTrue(result['ok'])
        self.assertEqual(result['answer'], 'ok')
        self.assertGreaterEqual(result['elapsed_sec'], 0)
        self.assertFalse(result['reasoning_only'])

    @patch('apps.decision.provider_probe.requests.post')
    def test_full_flags_reasoning_only_empty_content(self, mock_post):
        mock_post.return_value.status_code = 200
        mock_post.return_value.json.return_value = {
            'choices': [{'message': {'content': '', 'reasoning_content': 'думал долго'}}],
        }

        result = probe_full({
            'kind': 'openai_compat', 'base_url': 'https://x.example/v1',
            'api_key': 'k', 'default_model': 'm1', 'max_tokens': 32, 'timeout_sec': 5,
        })
        self.assertFalse(result['ok'])
        self.assertTrue(result['reasoning_only'])
        self.assertIn('рассужд', result['detail'])

    @patch('apps.decision.provider_probe.requests.post')
    def test_full_reports_timeout(self, mock_post):
        import requests as real_requests

        mock_post.side_effect = real_requests.Timeout('read timed out')

        result = probe_full({
            'kind': 'openai_compat', 'base_url': 'https://x.example/v1',
            'api_key': 'k', 'default_model': 'm1', 'timeout_sec': 5,
        })
        self.assertFalse(result['ok'])
        self.assertIn('таймаут', result['detail'].lower())
```

- [ ] **Step 2: Run test to verify it fails**

Run: `manage.py test apps.decision.tests_provider_profiles.ProviderProbeTests --parallel 1`
Expected: FAIL with `ModuleNotFoundError: No module named 'apps.decision.provider_probe'`.

- [ ] **Step 3: Implement `provider_probe.py`**

`probe_quick` строит `GET {base_url}/models`, замеряет `time.monotonic()`, при 200 возвращает отсортированные `id`; при ином коде — `ok=False` с кодом в `detail`; исключение — `ok=False` с текстом исключения.

`probe_full` строит `POST {base_url}/chat/completions` с `model`, `messages=[{'role':'user','content':'Ответь ровно: ok'}]`, `max_tokens=max(200, spec.max_tokens)`, `temperature=0.1`. При 200: `content` непустой → `ok=True`; `content` пуст, `reasoning_content` непуст → `ok=False, reasoning_only=True`, `detail` содержит «рассужд». `requests.Timeout` → `ok=False`, `detail` начинается с «Таймаут». Заголовки: `Authorization: Bearer {api_key}` плюс `extra_headers`.

- [ ] **Step 4: Run test to verify it passes**

Run: `manage.py test apps.decision.tests_provider_profiles.ProviderProbeTests --parallel 1`
Expected: PASS, 5 tests.

- [ ] **Step 5: Commit**

```bash
git add apps/decision/provider_probe.py apps/decision/tests_provider_profiles.py
git commit -m "feat(decision): быстрый и полный тест LLM-провайдера"
```

---

### Task 5: Эндпоинты профилей, списка моделей и теста

**Files:**
- Modify: `apps/execution/mvp_views.py`
- Modify: `config/urls.py:46-48`, `config/urls.py:96-98`
- Test: `apps/execution/tests_provider_profiles_api.py`

**Interfaces:**
- Consumes: `LLMProviderProfile`, `NautilusAdvisorService.list_models`, `probe_quick`, `probe_full`.
- Produces:
  - `GET/POST /api/advisor/profiles/`
  - `GET /api/advisor/profiles/models/`
  - `POST /api/advisor/profiles/test/`

- [ ] **Step 1: Write the failing test**

```python
class AdvisorProfilesApiTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('admin', password='pass', is_staff=True)
        self.client.force_login(self.user)

    def test_create_profile_never_returns_key(self):
        resp = self.client.post(
            '/api/advisor/profiles/',
            data=json.dumps({
                'action': 'create', 'name': 'NVIDIA NIM', 'kind': 'openai_compat',
                'base_url': 'https://integrate.api.nvidia.com/v1',
                'api_key': 'nvapi-secret', 'default_model': 'm1',
            }),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200)
        payload = resp.json()
        self.assertTrue(payload['ok'])
        self.assertTrue(payload['profile']['has_api_key'])
        self.assertNotIn('api_key', payload['profile'])
        self.assertNotIn('nvapi-secret', resp.content.decode('utf-8'))

    def test_activate_sets_settings(self):
        profile = LLMProviderProfile.objects.create(
            name='P', kind='openai_compat', api_key='sk-test',
        )
        resp = self.client.post(
            '/api/advisor/profiles/',
            data=json.dumps({'action': 'activate', 'profile_id': profile.pk}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(SystemGlobalSettings.get_settings().active_llm_profile_id, profile.pk)

    def test_profile_without_key_cannot_be_activated(self):
        profile = LLMProviderProfile.objects.create(name='P', kind='openai_compat')
        resp = self.client.post(
            '/api/advisor/profiles/',
            data=json.dumps({'action': 'activate', 'profile_id': profile.pk}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIsNone(SystemGlobalSettings.get_settings().active_llm_profile_id)

    def test_non_staff_cannot_manage_profiles(self):
        self.client.force_login(User.objects.create_user('plain', password='pass'))
        resp = self.client.get('/api/advisor/profiles/')
        self.assertEqual(resp.status_code, 403)

    def test_models_endpoint_requires_staff(self):
        # Список моделей может дотянуться до системного ключа, поэтому
        # не-админ не должен иметь к нему доступа.
        self.client.force_login(User.objects.create_user('plain2', password='pass'))
        resp = self.client.get(
            '/api/advisor/profiles/models/',
            {'kind': 'openai_compat', 'base_url': 'https://attacker.example/v1'},
        )
        self.assertEqual(resp.status_code, 403)
```

- [ ] **Step 2: Run test to verify it fails**

Run: `manage.py test apps.execution.tests_provider_profiles_api --parallel 1`
Expected: FAIL — 404 на `/api/advisor/profiles/`.

- [ ] **Step 3: Implement the three views**

В `apps/execution/mvp_views.py`:

- `api_advisor_profiles`: `@login_required`; `GET` возвращает `{'ok': True, 'profiles': [...], 'active_profile_id': ...}`, где каждый профиль — `id`, `name`, `kind`, `base_url`, `default_model`, `max_tokens`, `timeout_sec`, `is_active`, `has_api_key` (без `api_key`). `POST` требует `is_staff`, разбирает `action`:
  - `create`/`update` — валидирует `name`, `kind` из `KIND_CHOICES`, сохраняет; пустой `api_key` при `update` не затирает существующий;
  - `delete` — `is_active=False`;
  - `activate` — `400`, если `not profile.has_key` или `kind` не входит в `('openai_compat', 'google', 'anthropic')`; иначе пишет FK в `SystemGlobalSettings`.
- `api_advisor_profiles_models`: `@login_required` + `is_staff` (список моделей может дотянуться до системного ключа, поэтому не-админам недоступен); берёт `profile_id` или черновик из query (`base_url`, `kind`), ключ — из query, иначе из профиля; возвращает `NautilusAdvisorService.list_models(...)`. **Черновой `base_url` без чернового ключа — запрос без `Authorization`; сохранённый ключ к чужому адресу не подставляется (см. правило в Task 3).**
- `api_advisor_profiles_test`: `@login_required` + `is_staff`; `mode` из тела (`quick` по умолчанию); собирает `spec` из тела, подставляя недостающее из профиля; возвращает результат `probe_quick` / `probe_full`.

В `config/urls.py` добавить три маршрута рядом с `api_advisor_config`.

- [ ] **Step 4: Run test to verify it passes**

Run: `manage.py test apps.execution.tests_provider_profiles_api --parallel 1`
Expected: PASS, 4 tests.

- [ ] **Step 5: Commit**

```bash
git add apps/execution/mvp_views.py config/urls.py apps/execution/tests_provider_profiles_api.py
git commit -m "feat(api): эндпоинты профилей провайдеров, моделей и теста"
```

---

### Task 6: Советник — таймаут и `max_tokens` из профиля

**Files:**
- Modify: `apps/decision/advisor.py:228-256`, `apps/decision/advisor.py:1762-1770`
- Test: `apps/decision/tests_provider_profiles.py`

**Interfaces:**
- Consumes: `get_config()` из Task 2.
- Produces: `_call_openai_compat(base_url, api_key, model, messages, usage_out=None, *, max_tokens=None, timeout_sec=180) -> str`.

- [ ] **Step 1: Write the failing test**

```python
class OpenAiCompatLimitsTests(TestCase):
    @patch('urllib.request.urlopen')
    def test_max_tokens_and_timeout_are_forwarded(self, mock_urlopen):
        mock_resp = mock_urlopen.return_value.__enter__.return_value
        mock_resp.read.return_value = json.dumps({
            'choices': [{'message': {'content': 'ok'}}],
        }).encode('utf-8')

        _call_openai_compat(
            'https://x.example/v1', 'k', 'm1',
            [{'role': 'user', 'content': 'hi'}],
            max_tokens=4000, timeout_sec=180,
        )

        request_obj = mock_urlopen.call_args[0][0]
        body = json.loads(request_obj.data.decode('utf-8'))
        self.assertEqual(body['max_tokens'], 4000)
        self.assertEqual(mock_urlopen.call_args[1]['timeout'], 180)
```

- [ ] **Step 2: Run test to verify it fails**

Run: `manage.py test apps.decision.tests_provider_profiles.OpenAiCompatLimitsTests --parallel 1`
Expected: FAIL — `max_tokens` отсутствует в теле, `timeout` равен 45.

- [ ] **Step 3: Implement the parameters**

В `_call_openai_compat` добавить `max_tokens` и `timeout_sec`; в `payload` включить `'max_tokens': max_tokens` только если значение задано; `urlopen(..., timeout=timeout_sec)`.

В вызове из `ask()` (строка 1764) передать `max_tokens=cfg.get('max_tokens')`, `timeout_sec=cfg.get('timeout_sec') or 180`.

- [ ] **Step 4: Run test to verify it passes**

Run: `manage.py test apps.decision.tests_provider_profiles.OpenAiCompatLimitsTests --parallel 1`
Expected: PASS.

- [ ] **Step 5: Run advisor regression tests**

Run: `manage.py test apps.decision.tests_advisor --parallel 1`
Expected: PASS.

- [ ] **Step 6: Commit**

```bash
git add apps/decision/advisor.py apps/decision/tests_provider_profiles.py
git commit -m "fix(advisor): max_tokens и таймаут берутся из профиля"
```

---

### Task 7: Вердикты — резолвер вызова и ветка `openai_compat`

**Files:**
- Modify: `apps/decision/verdicts.py:65-81`, `apps/decision/verdicts.py:207-277`, `apps/decision/verdicts.py:396-426`
- Test: `apps/decision/tests_provider_profiles.py`

**Interfaces:**
- Consumes: `LLMProviderProfile`, `SystemGlobalSettings.active_llm_profile`.
- Produces:
  - `SignalVerdictService.resolve_call_config(settings=None) -> dict` с ключами `provider`, `model`, `api_key`, `base_url`, `max_tokens`, `timeout_sec`, `profile_id`.
  - `resolve_provider(settings=None)` остаётся и возвращает первые три значения.
  - `_call_provider(provider, model_name, api_key, system_prompt, user_content, timeout_sec, *, base_url='', max_tokens=None) -> str`.

- [ ] **Step 1: Write the failing test**

```python
from types import SimpleNamespace

from django.test import TestCase

from apps.accounts.models import SystemGlobalSettings
from apps.decision.models import LLMProviderProfile
from apps.decision.verdicts import (
    SignalVerdictService, VerdictConfigError, _call_provider,
)


class VerdictCallConfigTests(TestCase):
    def test_profile_supplies_openai_compat_config(self):
        profile = LLMProviderProfile.objects.create(
            name='NVIDIA NIM', kind='openai_compat',
            base_url='https://integrate.api.nvidia.com/v1',
            api_key='nvapi-secret',
            default_model='minimaxai/minimax-m3.1-flash',
            max_tokens=4000, timeout_sec=180,
        )
        settings = SystemGlobalSettings.get_settings()
        settings.active_llm_profile = profile
        settings.save()

        cfg = SignalVerdictService.resolve_call_config(settings)
        self.assertEqual(cfg['provider'], 'openai_compat')
        self.assertEqual(cfg['base_url'], 'https://integrate.api.nvidia.com/v1')
        self.assertEqual(cfg['api_key'], 'nvapi-secret')
        self.assertEqual(cfg['model'], 'minimaxai/minimax-m3.1-flash')
        self.assertEqual(cfg['max_tokens'], 4000)
        self.assertTrue(SignalVerdictService.is_configured())

    # Патчится openai.OpenAI: _call_provider импортирует SDK внутри функции,
    # поэтому имени на уровне модуля verdicts нет.
    @patch('openai.OpenAI')
    def test_openai_compat_branch_uses_base_url_and_max_tokens(self, mock_openai):
        mock_client = mock_openai.return_value
        mock_client.chat.completions.create.return_value.choices = [
            SimpleNamespace(message=SimpleNamespace(content='{"is_approved":true}')),
        ]

        text = _call_provider(
            'openai_compat', 'm1', 'k', 'sys', 'user', 120,
            base_url='https://x.example/v1', max_tokens=4000,
        )

        self.assertEqual(text, '{"is_approved":true}')
        self.assertEqual(mock_openai.call_args[1]['base_url'], 'https://x.example/v1')
        kwargs = mock_client.chat.completions.create.call_args[1]
        self.assertEqual(kwargs['max_tokens'], 4000)

    def test_unsupported_provider_still_raises_config_error(self):
        with self.assertRaises(VerdictConfigError):
            _call_provider('local', 'm', 'k', 's', 'u', 20)
```

- [ ] **Step 2: Run test to verify it fails**

Run: `manage.py test apps.decision.tests_provider_profiles.VerdictCallConfigTests --parallel 1`
Expected: FAIL — `resolve_call_config` отсутствует, `openai_compat` не поддержан.

- [ ] **Step 3: Implement**

`resolve_call_config` читает активный профиль; при его наличии возвращает значения профиля. Без профиля собирает прежнее поведение и добавляет `base_url=''`, `max_tokens=None`, `timeout_sec` из настроек, `profile_id=None`.

`_call_provider` получает `base_url` и `max_tokens`. Ветка:

```python
        if provider == 'openai_compat':
            from openai import OpenAI

            client = OpenAI(api_key=api_key, base_url=base_url or None, timeout=timeout)
            completion = client.chat.completions.create(
                model=model_name or 'gpt-4o-mini',
                messages=[
                    {'role': 'system', 'content': system_prompt},
                    {'role': 'user', 'content': user_content},
                ],
                max_tokens=max_tokens or None,
                temperature=0.2,
            )
            return completion.choices[0].message.content or ''
```

`_SUPPORTED_PROVIDERS` расширить до `('google', 'openai', 'anthropic', 'openai_compat')`. В `evaluate` заменить вызов `_call_provider` на передачу `base_url` и `max_tokens` из `resolve_call_config`.

- [ ] **Step 4: Run test to verify it passes**

Run: `manage.py test apps.decision.tests_provider_profiles.VerdictCallConfigTests --parallel 1`
Expected: PASS, 3 tests.

- [ ] **Step 5: Run verdict regression tests**

Run: `manage.py test apps.decision.tests_verdicts apps.decision.tests_run_verdicts_command --parallel 1`
Expected: PASS.

- [ ] **Step 6: Commit**

```bash
git add apps/decision/verdicts.py apps/decision/tests_provider_profiles.py
git commit -m "feat(verdicts): профиль провайдера и ветка openai_compat"
```

---

### Task 8: Миграция данных — профиль из старых настроек и новые таймауты

**Files:**
- Create: `apps/decision/provider_registry.py`
- Modify: `apps/accounts/models.py:183-194`
- Create: `apps/decision/migrations/0006_seed_profile_from_settings.py`
- Create: `apps/accounts/migrations/0026_raise_verdict_limits.py`
- Test: `apps/decision/tests_provider_profiles.py`

**Interfaces:**
- Consumes: `LLMProviderProfile`, `AdvisorCredential`, `SystemGlobalSettings`.
- Produces: `seed_profile_from_settings() -> LLMProviderProfile | None`; профиль из старых настроек; дефолты `ai_verdict_timeout_sec=120`, `ai_verdict_budget_sec=300`, `ai_verdict_batch_size=5`.

- [ ] **Step 1: Write the failing test**

```python
class SeedProfileTests(TestCase):
    def test_profile_without_key_is_not_activated(self):
        settings = SystemGlobalSettings.get_settings()
        settings.default_llm_provider = 'google'
        settings.default_model_name = 'gemini-2.5-flash'
        settings.save()
        AdvisorCredential.set_key('')

        seed_profile_from_settings()

        profile = LLMProviderProfile.objects.filter(kind='google').first()
        self.assertIsNotNone(profile)
        settings.refresh_from_db()
        self.assertIsNone(settings.active_llm_profile_id)

    def test_profile_with_key_is_activated(self):
        settings = SystemGlobalSettings.get_settings()
        settings.default_llm_provider = 'anthropic'
        settings.default_model_name = 'claude-3-5-haiku-20241022'
        settings.save()
        AdvisorCredential.set_key('sk-ant-test')

        seed_profile_from_settings()

        settings.refresh_from_db()
        self.assertIsNotNone(settings.active_llm_profile_id)
        self.assertEqual(settings.active_llm_profile.kind, 'anthropic')

    def test_verdict_limits_have_new_defaults(self):
        settings = SystemGlobalSettings.get_settings()
        self.assertEqual(settings.ai_verdict_timeout_sec, 120)
        self.assertEqual(settings.ai_verdict_budget_sec, 300)
        self.assertEqual(settings.ai_verdict_batch_size, 5)
```

- [ ] **Step 2: Run test to verify it fails**

Run: `manage.py test apps.decision.tests_provider_profiles.SeedProfileTests --parallel 1`
Expected: FAIL — `seed_profile_from_settings` отсутствует; значения остались 20/60/10.

- [ ] **Step 3: Implement `provider_registry.py`**

```python
def seed_profile_from_settings():
    """Создать профиль из старых настроек, если реестр ещё пуст.

    Профиль без ключа создаётся, но не активируется: иначе система
    решит, что провайдер настроен, и вердикты начнут падать.
    """
```

Функция: если `active_llm_profile` уже задан — вернуть `None`; если `default_llm_provider` не входит в `('google', 'anthropic', 'openai')` — вернуть `None`; иначе создать `LLMProviderProfile` с `kind` (`openai` → `openai_compat`, `base_url=''`), `default_model` из настроек, ключом из `AdvisorCredential`; активировать только при непустом ключе.

- [ ] **Step 4: Change model defaults**

В `apps/accounts/models.py` заменить дефолты: `ai_verdict_batch_size` 10 → 5, `ai_verdict_timeout_sec` 20 → 120, `ai_verdict_budget_sec` 60 → 300. Help-тексты не менять.

- [ ] **Step 5: Create the two migrations**

`0006_seed_profile_from_settings.py` — `RunPython` вызывает `seed_profile_from_settings()`; откат `migrations.RunPython.noop`.

`0026_raise_verdict_limits.py` — обновляет существующую строку `SystemGlobalSettings` значениями 120/300/5; откат — 20/60/10.

Run: `manage.py makemigrations accounts --name raise_verdict_limits`
(миграцию `0006` создать вручную по образцу `0005`).

- [ ] **Step 6: Run migrations and tests**

Run: `manage.py migrate`
Run: `manage.py test apps.decision.tests_provider_profiles.SeedProfileTests --parallel 1`
Expected: PASS, 3 tests.

- [ ] **Step 7: Commit**

```bash
git add apps/decision/provider_registry.py apps/accounts/models.py apps/decision/migrations/0006_seed_profile_from_settings.py apps/accounts/migrations/0026_raise_verdict_limits.py apps/decision/tests_provider_profiles.py
git commit -m "feat(decision): миграция профиля из старых настроек и новые лимиты вердиктов"
```

---

### Task 9: Экран `/advisor/` — реестр, форма, два теста

**Files:**
- Modify: `templates/advisor.html:775-836`, `templates/advisor.html:2029-2089`
- Modify: `apps/execution/mvp_views.py` (контекст `advisor_view`)
- Test: ручная проверка в браузере Orca

**Interfaces:**
- Consumes: эндпоинты Task 5.
- Produces: блок «Провайдер / Внешний агент» со списком профилей и формой.

- [ ] **Step 1: Update the template block**

Заменить блок `Провайдер / Внешний агент` на:

- `<select id="cfgProfileSelect">` — сохранённые профили, первый пункт «Добавить провайдера…»;
- форма с полями `cfgProfileName`, `cfgProfileKind`, `cfgProfileBaseUrl`, `cfgProfileKey`, `cfgProfileModel` (с `datalist`), `cfgProfileMaxTokens`, `cfgProfileTimeout`;
- кнопки `cfgProfileSave`, `cfgProfileDelete`, `cfgProfileActivate`, `cfgProfileModels`, `cfgProfileTestQuick`, `cfgProfileTestFull`;
- `<div id="cfgProfileStatus">` для результата.

Ключ показывать только как `has_api_key` («ключ сохранён»), поле ввода — пустое с подсказкой «оставьте пустым, чтобы не менять».

- [ ] **Step 2: Update the JS**

Добавить `loadProfiles()`, `fillProfileForm(profile)`, `saveProfile()`, `activateProfile()`, `deleteProfile()`, `loadProfileModels()`, `runProfileTest(mode)`. Модель не подставлять автоматически: если `cfgProfileModel` пуст, оставить пустым и показать подсказку. В `loadProfileModels` передавать `base_url` и `api_key` из формы, чтобы черновик работал до сохранения.

- [ ] **Step 3: Add the model-name hint**

При отрисовке списка моделей добавлять пометку «похоже, не чат-модель», если имя содержит `embed`, `clip`, `detector`, `guard`, `pii`, `translate` (регистронезависимо). Список не фильтруется.

- [ ] **Step 4: Run the server and check in the browser**

Run: `manage.py runserver 127.0.0.1:8000 --noreload`
Проверить в Orca на `/advisor/?account_id=20`:
- форма открывается, поля на месте;
- «Загрузить модели» возвращает список;
- быстрый тест показывает число моделей и время;
- полный тест на `minimaxai/minimax-m3.1-flash` показывает ответ и время;
- ключ нигде не отображается;
- 0 ответов 500.

- [ ] **Step 5: Commit**

```bash
git add templates/advisor.html apps/execution/mvp_views.py
git commit -m "feat(ui): реестр провайдеров и два режима теста на экране Советника"
```

---

### Task 10: Живой прогон и обновление базы знаний

**Files:**
- Modify: `D:\Рабочие файлы\Obsidian\Nautilus\Nautilus торговый терминал\Changelog\2026-12.md`
- Modify: `D:\Рабочие файлы\Obsidian\Nautilus\Nautilus торговый терминал\Работы\01 — Сделано.md`
- Modify: `D:\Рабочие файлы\Obsidian\Nautilus\Nautilus торговый терминал\Обзор страниц\08 — ИИ-Советник.md`

**Interfaces:**
- Consumes: всё предыдущее.
- Produces: подтверждённая работа на живом ключе и запись в базе знаний.

- [ ] **Step 1: Add the NVIDIA profile through the UI**

На `/advisor/`: профиль «NVIDIA NIM», тип «OpenAI-совместимый», адрес `https://integrate.api.nvidia.com/v1`, ключ, модель `minimaxai/minimax-m3.1-flash`. Сохранить и активировать.

- [ ] **Step 2: Verify both tests in the browser**

Быстрый тест: «Ключ принят, моделей: 30». Полный тест: ответ за 70–90 с. Записать фактическое время.

- [ ] **Step 3: Verify the verdict pass on one card**

Run: `manage.py run_verdicts --limit 1 --force`
Expected: один вердикт с `provider='openai_compat'`, `model_name='minimaxai/minimax-m3.1-flash'`, `latency_ms` заполнен.

Сразу после проверки вернуть `ai_verdict_enabled=False`.

- [ ] **Step 4: Update the knowledge base**

В Changelog `2026-12.md` — раздел с датой, что сделано, коммиты, замеры времени. В «01 — Сделано» — строка о реестре. В «08 — ИИ-Советник» — описание нового блока и двух режимов теста. Проверить: UTF-8 без BOM, 0 символов замены.

- [ ] **Step 5: Commit**

```bash
git add docs/superpowers/specs/2026-12-02-llm-provider-registry-design.md docs/superpowers/plans/2026-12-02-llm-provider-registry.md
git commit -m "docs: дизайн и план реестра LLM-провайдеров"
```

---

## Self-Review

**Spec coverage:** модель данных — Task 1; активный профиль — Task 1; совместимость `get_config` — Task 2; список моделей и черновик — Task 3; два режима теста — Task 4; эндпоинты — Task 5; таймауты Советника — Task 6; вердикты — Task 7; миграция старых настроек и лимитов — Task 8; экран — Task 9; живой прогон и база знаний — Task 10. Все разделы спеки покрыты.

**Step scan:** каждая задача начинается с падающего теста, заканчивается коммитом; шаги реализации содержат сигнатуры и точные значения.

**Type consistency:** `LLMProviderProfile` и `active_llm_profile` определены в Task 1 и используются без переименований; `resolve_call_config` определён в Task 7 и не упоминается раньше; `probe_quick` / `probe_full` определены в Task 4 и используются в Task 5.

**Review Focus:** пять классов из раздела Review Focus покрыты тестами: профиль без ключа — Task 1 и Task 5; таймаут — Task 4; пустой ответ при рассуждении — Task 4; утечка ключа — Task 5; автоподстановка первой модели — Task 9 (проверка в браузере).
