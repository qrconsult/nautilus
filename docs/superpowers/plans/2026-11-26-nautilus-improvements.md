# Nautilus Improvements Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Сделать состояние Nautilus честным и рабочим: починить приток данных, убрать противоречия интерфейса, затем расширить БД, RAG и Советника.

**Architecture:** Три последовательных этапа A (данные), B (UX), C (расширение). Каждый этап заканчивается зелёным полным прогоном тестов и браузерной проверкой. Истина о фоновом планировщике — `SystemHeartbeat`; in-app потоки остаются доступными только для локального запуска.

**Tech Stack:** Python 3.13, Django 6.1.2, SQLite WAL / PostgreSQL profile, CCXT, Bootstrap 5.3, vanilla JS, Fernet.

**Spec:** `docs/superpowers/specs/2026-11-26-nautilus-improvement-design.md`

## Global Constraints

- `manage.py test` должен оставаться зелёным; на старте 211 тест.
- LIVE остаётся выключенным: `allow_live_trading=False`, `ResearchGate`, `LIVE_TRADING_CONFIRM=YES`.
- Смена режима торговли требует `is_staff`, кроме `NAUTILUS_SINGLE_ADMIN=YES` для первого пользователя.
- Никаких платных тестовых запросов к LLM.
- `memory/` исключён из git; ключи не попадают в репозиторий.
- Никаких миграций существующих данных SQLite → PostgreSQL в этом цикле.

## Review Focus

1. **Планировщик в Docker.** In-process статус «остановлен» при работающем контейнере не должен вызывать дублирующий запуск — тест в Task 4 проверяет приоритет heartbeat.
2. **Свежий снимок без истории.** Сканирование обновило `DerivativesMetric`, но `FundingHistory` пуст — качество должно давать WARN, а не ERROR; тест в Task 3.
3. **Одинокий администратор.** `NAUTILUS_SINGLE_ADMIN=YES` не должен любой ценой открывать смену режима всем; тест в Task 8.
4. **Платный ключ.** Проверка подключения не должна вызывать генерацию; тест в Task 12.
5. **Утечка RAG.** Per-user флаг по умолчанию выключен, старые документы остаются общими; тест в Task 15.

---

## Этап A — фундамент данных

### Task 1: История funding при добавлении пары

**Files:**
- Modify: `apps/market_data/services.py:539-557` (`save_funding_history`)
- Modify: `apps/execution/terminal_api.py:654-696` (`api_terminal_watchlist` и его вызовы)
- Test: `apps/market_data/tests_funding.py`

**Interfaces:**
- Consumes: `CryptoCollector.fetch_funding_history(symbol, since=...)`, `save_funding_history(pair, rows) -> int`
- Produces: `CryptoCollector.backfill_funding_for_pair(pair, days=30) -> int`

- [ ] **Step 1: Написать падающий тест**

```python
def test_backfill_funding_creates_history_rows(self):
    n = CryptoCollector('bybit', self.account).backfill_funding_for_pair(self.pair, days=30)
    self.assertGreaterEqual(n, 60)
    self.assertTrue(FundingHistory.objects.filter(pair=self.pair).exists())
```

- [ ] **Step 2: Убедиться, что тест падает**

Run: `python manage.py test apps.market_data.tests_funding -v 2`
Expected: FAIL, `AttributeError: backfill_funding_for_pair`

- [ ] **Step 3: Реализовать `backfill_funding_for_pair(self, pair, days: int = 30) -> int`**

Вызывает `fetch_funding_history` с `since=now - timedelta(days=days)`, затем `save_funding_history`; возвращает число сохранённых строк. Добавить вызов в `api_terminal_watchlist` после `ensure_pair`.

- [ ] **Step 4: Прогнать тест**

Run: `python manage.py test apps.market_data.tests_funding apps.execution.tests_terminal -v 1`
Expected: OK

- [ ] **Step 5: Коммит**

`git commit -m "feat: backfill funding history when a pair is added"`

### Task 2: Планировщик обновляет funding и RSS

**Files:**
- Modify: `apps/market_data/management/commands/run_scheduler.py:10-35`
- Test: `apps/market_data/tests_scheduler.py`

**Interfaces:**
- Consumes: `CryptoCollector.backfill_funding_for_pair` из Task 1
- Produces: `run_scheduler` вызывает обе задачи на каждом цикле

- [ ] **Step 1: Тест на обе задачи**

```python
def test_scheduler_calls_funding_and_rss(self):
    with patch('apps.market_data.management.commands.run_scheduler.backfill_funding') as funding, \
         patch('apps.market_data.management.commands.run_scheduler.sync_rss') as rss:
        call_command('run_scheduler', once=True)
    funding.assert_called_once()
    rss.assert_called_once()
```

- [ ] **Step 2: RED** — `python manage.py test apps.market_data.tests_scheduler -v 2`, ожидаемо FAIL.
- [ ] **Step 3: Добавить в `run_scheduler` вызовы `backfill_funding` и `sync_rss` с флагом `once` для тестов.**
- [ ] **Step 4: GREEN** — тот же тест + `python manage.py test apps.market_data -v 1`.
- [ ] **Step 5: Коммит** — `feat: update funding history and RSS in scheduler`.

### Task 3: Честные severity качества данных

**Files:**
- Modify: `apps/market_data/quality.py:127-140`
- Test: `apps/market_data/tests_indicators.py`

**Interfaces:**
- Consumes: `FundingHistory`, `DerivativesMetric`
- Produces: `DataQualityChecker.check_pair` возвращает `NO_FUNDING`=WARN, `STALE_FUNDING`=ERROR

- [ ] **Step 1: Тест на новую пару без истории**

```python
def test_no_funding_is_warning_not_error(self):
    result = DataQualityChecker.check_pair(self.pair, '1h', 100)
    sev = {i['code']: i['severity'] for i in result['issues']}
    self.assertEqual(sev.get('NO_FUNDING'), 'WARN')
    self.assertTrue(result['ok'])
```

- [ ] **Step 2: RED** — ожидаемо FAIL по старой логике.
- [ ] **Step 3: В `quality.py` оставить `NO_FUNDING` WARN; `STALE_FUNDING` — ERROR только если записи есть и старше 36 ч.**
- [ ] **Step 4: GREEN** — `python manage.py test apps.market_data -v 1`.
- [ ] **Step 5: Коммит** — `fix: do not block fresh pairs without funding history`.

### Task 4: Авторитетный статус планировщика

**Files:**
- Modify: `apps/execution/mvp_views.py:332-376` (`api_system_services`)
- Modify: `templates/dashboard.html`
- Test: `apps/core/tests_heartbeat.py`

**Interfaces:**
- Consumes: `SystemHeartbeat.objects.filter(name='market_data_scheduler')`
- Produces: GET `/api/system/services/` содержит `scheduler_heartbeat: {last_seen, age_minutes, authoritative}`

- [ ] **Step 1: Тест приоритета heartbeat**

```python
def test_external_heartbeat_overrides_inprocess_status(self):
    SystemHeartbeat.objects.update_or_create(
        name='market_data_scheduler',
        defaults={'last_seen': timezone.now(), 'details': {'source': 'docker'}},
    )
    resp = self.client.get('/api/system/services/')
    self.assertTrue(resp.json()['services']['scheduler_heartbeat']['authoritative'])
```

- [ ] **Step 2: RED** — `python manage.py test apps.core.tests_heartbeat -v 2`.
- [ ] **Step 3: Добавить расчёт в `api_system_services` GET; в шаблоне показывать возраст heartbeat и отключать кнопку при `authoritative`.**
- [ ] **Step 4: GREEN** — плюс `manage.py test apps.execution.tests_mvp -v 1`.
- [ ] **Step 5: Коммит** — `feat: show authoritative scheduler heartbeat`.

### Task 5: Кнопка «Обновить данные»

**Files:**
- Modify: `apps/core/runtime_manager.py:158-191` (`start_history_sync`)
- Modify: `apps/execution/mvp_views.py:332-376`
- Modify: `templates/dashboard.html`
- Test: `apps/execution/tests_mvp.py`

**Interfaces:**
- Consumes: `CryptoCollector.backfill_funding_for_pair`, `start_history_sync(days, timeframe, symbols=None)`
- Produces: POST `/api/system/services/` с `service='sync_history', symbols=[...]` возвращает `_state['sync_history']`

- [ ] **Step 1: Тест на выбор пар**

```python
def test_sync_history_accepts_symbol_list(self):
    resp = self.client.post('/api/system/services/', data=json.dumps({
        'service': 'sync_history', 'days': 30, 'symbols': [self.pair.symbol],
    }), content_type='application/json')
    self.assertEqual(resp.status_code, 200)
    self.assertIn('running', resp.json()['services']['sync_history'])
```

- [ ] **Step 2: RED** — ожидаемо FAIL.
- [ ] **Step 3: Добавить параметр `symbols` в `start_history_sync`, прописать вызов бэкфилла funding и прогресс в `_state`.**
- [ ] **Step 4: GREEN** — `python manage.py test apps.execution.tests_mvp apps.core -v 1`.
- [ ] **Step 5: Коммит** — `feat: refresh data button for active pairs`.

---

## Этап B — честный UX

### Task 6: Валидный символ TradingView

**Files:**
- Modify: `apps/execution/terminal_api.py:429-530` (bootstrap)
- Modify: `static/js/terminal/chart.js:590-612`
- Modify: `templates/terminal.html`
- Test: `apps/execution/tests_terminal.py`

**Interfaces:**
- Consumes: `api_terminal_bootstrap`
- Produces: bootstrap поле `tv_symbol: str | null`; пустое значение означает «tv недоступен, использовать локальный график»

- [ ] **Step 1: Тест на символ**

```python
def test_bootstrap_returns_valid_tv_symbol(self):
    data = self.client.get('/api/terminal/bootstrap/').json()
    self.assertNotIn('BYBIT:BTCUSDT.P', str(data))
    self.assertTrue(data['tv_symbol'] is None or data['tv_symbol'].endswith('BTCUSDT'))
```

- [ ] **Step 2: RED** — ожидаемо FAIL.
- [ ] **Step 3: Вынести расчёт `tv_symbol` на сервер, убрать '.P' для Bybit, JS брать значение из bootstrap и при пустом значении включать локальный график.**
- [ ] **Step 4: GREEN** — тест + браузерная проверка кнопки TV.
- [ ] **Step 5: Коммит** — `fix: use a valid TradingView symbol`.

### Task 7: Активная пара и пустое состояние

**Files:**
- Modify: `apps/execution/terminal_api.py:113-159`, `429-530`
- Modify: `templates/terminal.html`
- Test: `apps/execution/tests_terminal.py`

**Interfaces:**
- Consumes: URL-параметр `symbol`
- Produces: bootstrap `active_pair` и `empty_reason` с действием «Обновить данные»

- [ ] **Step 1: Тест пустого состояния**

```python
def test_bootstrap_empty_reason_when_no_active_pair(self):
    TradingPair.objects.update(is_active=False)
    data = self.client.get('/api/terminal/bootstrap/?symbol=BTC/USDT:USDT').json()
    self.assertIn('empty_reason', data)
```

- [ ] **Step 2: RED.**
- [ ] **Step 3: Добавить `empty_reason` и подсказку в шаблон.**
- [ ] **Step 4: GREEN.**
- [ ] **Step 5: Коммит** — `feat: explain empty terminal state`.

### Task 8: Единый режим и staff-гейт

**Files:**
- Modify: `apps/accounts/views.py:84-105`
- Modify: `templates/user_settings.html`, `templates/dashboard.html`
- Test: `apps/accounts/tests.py`

**Interfaces:**
- Consumes: `NAUTILUS_SINGLE_ADMIN` env
- Produces: `effective_mode(user) -> str`

- [ ] **Step 1: Тест сингл-админа**

```python
@override_settings(SINGLE_ADMIN_MODE=False)
def test_switch_requires_staff(self):
    self.client.force_login(self.user)  # is_staff=False
    resp = self.client.post('/profile/settings/', {'action': 'switch_trading_mode', 'trading_mode': 'LIVE'})
    self.assertEqual(resp.status_code, 302)
    self.user.refresh_from_db()
    self.assertEqual(self.user.profile.trading_mode, 'PAPER')
```

- [ ] **Step 2: RED.**
- [ ] **Step 3: Добавить проверку `is_staff or (NAUTILUS_SINGLE_ADMIN=YES и это первый пользователь)`; убрать conflicting LIVE-лейбл в шаблоне, показывать `effective_mode`.**
- [ ] **Step 4: GREEN** — плюс тест с включённым env.
- [ ] **Step 5: Коммит** — `feat: explicit trading mode gate with single-admin opt-in`.

### Task 9: Research Gate не вводит в заблуждение

**Files:**
- Modify: `apps/strategies/gate.py:112-123`
- Modify: `templates/research.html`
- Test: `apps/strategies/tests.py`

**Interfaces:**
- Consumes: `ResearchGate.status_for_pair`
- Produces: поле `live_blocked_reason` в статусе

- [ ] **Step 1: Тест**

```python
def test_status_explains_low_dsr(self):
    result = ResearchGate.status_for_pair(self.pair, strategy='moderate_trend')
    self.assertIn('dsr', json.dumps(result, ensure_ascii=False).lower())
```

- [ ] **Step 2: RED.**
- [ ] **Step 3: Добавить `live_blocked_reason`, по умолчанию выбрать активную пару из запроса.**
- [ ] **Step 4: GREEN.**
- [ ] **Step 5: Коммит** — `feat: explain why PASSED backtest does not allow LIVE`.

### Task 10: Staff-кнопки для non-staff

**Files:**
- Modify: `templates/dashboard.html`, `templates/terminal.html`, `templates/knowledge.html`, `templates/advisor.html`
- Test: `apps/execution/tests_mvp.py`

**Interfaces:**
- Consumes: `request.user.is_staff` в контексте шаблона
- Produces: кнопки staff-only отсутствуют в HTML для обычного пользователя

- [ ] **Step 1: Тест**

```python
def test_staff_controls_hidden_from_regular_user(self):
    self.client.force_login(self.regular)
    html = self.client.get('/overview/').content.decode()
    self.assertNotIn('btnSvcScheduler', html)
```

- [ ] **Step 2: RED.**
- [ ] **Step 3: Обернуть блоки в `{% if request.user.is_staff %}`; проверить, что JS не обращается к отсутствующим id.**
- [ ] **Step 4: GREEN** + браузерный проход под обычным пользователем.
- [ ] **Step 5: Коммит** — `feat: hide staff controls from regular users`.

### Task 11: Согласовать MCP inputSchema

**Files:**
- Modify: `scripts/nautilus_mcp.py:113-128`
- Test: `apps/core/tests_mcp.py`

**Interfaces:**
- Consumes: `TOOLS`
- Produces: `inputSchema.mode.enum == ['MANUAL','PAPER','LIVE']`

- [ ] **Step 1: Тест на enum**

```python
def test_open_trade_schema_matches_handler(self):
    tool = next(t for t in TOOLS if t['name'] == 'nautilus_open_trade')
    self.assertEqual(set(tool['inputSchema']['properties']['mode']['enum']),
                     {'MANUAL', 'PAPER', 'LIVE'})
```

- [ ] **Step 2: RED.**
- [ ] **Step 3: Добавить LIVE в enum, оставив гейты в обработчике.**
- [ ] **Step 4: GREEN.**
- [ ] **Step 5: Коммит** — `fix: align MCP schema with trade handler`.

---

## Этап C — расширение

### Task 12: Ключи провайдера и проверка подключения

**Files:**
- Create: `apps/decision/migrations/0001_initial.py`
- Modify: `apps/decision/models.py`, `apps/decision/advisor.py`, `apps/execution/mvp_views.py`, `templates/advisor.html`
- Test: `apps/decision/tests_advisor.py`

**Interfaces:**
- Consumes: `EncryptedCharField`, `NAUTILUS_ADVISOR_API_KEY`
- Produces: `AdvisorCredential` модель, `NautilusAdvisorService.check_connection() -> dict`, POST `/api/advisor/config/` action `test`

- [ ] **Step 1: Тест без платного запроса**

```python
def test_connection_check_does_not_call_llm(self):
    with patch('apps.decision.advisor._call_openai_compat') as call:
        result = NautilusAdvisorService.check_connection('openai_compat')
    call.assert_not_called()
    self.assertIn('ok', result)
```

- [ ] **Step 2: RED.**
- [ ] **Step 3: Добавить модель с EncryptedCharField, env-приоритет, data migration из plaintext, эндпоинт `test` без генерации.**
- [ ] **Step 4: GREEN** + `manage.py makemigrations --check --dry-run`.
- [ ] **Step 5: Коммит** — `feat: encrypted provider keys and safe connection check`.

### Task 13: Уверенность и структура ответа Советника

**Files:**
- Modify: `apps/decision/advisor.py:304-422`
- Test: `apps/decision/tests_advisor.py`

**Interfaces:**
- Consumes: `DataQualityChecker.check_pair`, `KnowledgeRAGService.search`
- Produces: поля `verdict, risk_level, confidence, sources, gates` в entry

- [ ] **Step 1: Тест полей**

```python
def test_answer_has_structured_fields(self):
    entry = NautilusAdvisorService.ask('разбор', account=self.account, save_history=False)
    for key in ('verdict', 'risk_level', 'confidence', 'sources', 'gates'):
        self.assertIn(key, entry)
```

- [ ] **Step 2: RED.**
- [ ] **Step 3: Добавить детерминированный расчёт confidence из quality и RAG; самооценку LLM не использовать.**
- [ ] **Step 4: GREEN.**
- [ ] **Step 5: Коммит** — `feat: structured advisor verdict with deterministic confidence`.

### Task 14: Свежесть и цитаты RAG

**Files:**
- Modify: `apps/decision/rag.py:200-302`
- Test: `apps/decision/tests_rag.py`

**Interfaces:**
- Consumes: `list_documents()`
- Produces: `search()` включает `freshness_weight`, `deduped`, `citations`

- [ ] **Step 1: Тест цитат**

```python
def test_search_returns_citations_with_dates(self):
    res = KnowledgeRAGService.search('funding', limit=5)
    self.assertIn('citations', res)
    self.assertTrue(all('date' in c and 'title' in c for c in res['citations']))
```

- [ ] **Step 2: RED.**
- [ ] **Step 3: Добавить вес свежести, дедупликацию по title+source, citations.**
- [ ] **Step 4: GREEN.**
- [ ] **Step 5: Коммит** — `feat: freshness and citations in RAG`.

### Task 15: Per-user RAG (опционально)

**Files:**
- Modify: `apps/accounts/models.py` (SystemGlobalSettings), `apps/decision/rag.py`
- Create: `apps/accounts/migrations/0013_rag_per_user.py`
- Test: `apps/decision/tests_rag.py`

**Interfaces:**
- Consumes: `SystemGlobalSettings.rag_per_user` (default False)
- Produces: `KnowledgeRAGService.list_documents(user=None)`, записи с `user_id` при включённом флаге

- [ ] **Step 1: Тест выключенного флага**

```python
def test_shared_corpus_by_default(self):
    self.settings.rag_per_user = False
    self.settings.save()
    docs = KnowledgeRAGService.list_documents(user=self.user)
    self.assertTrue(any(d['source'] != 'note' for d in docs))
```

- [ ] **Step 2: RED.**
- [ ] **Step 3: Добавить поле, фильтрацию по `user_id`, ретроактивной изоляции не делать.**
- [ ] **Step 4: GREEN.**
- [ ] **Step 5: Коммит** — `feat: optional per-user RAG namespace`.

### Task 16: PostgreSQL как production-профиль

**Files:**
- Modify: `docker-compose.yml:1-10`, `config/settings.py`
- Modify: `docs/OPERATIONS_RUNBOOK.md`
- Test: `apps/core/tests_config.py`

**Interfaces:**
- Consumes: `DB_ENGINE`, `POSTGRES_*`
- Produces: SQLite по умолчанию локально, Postgres только в профиле `production`

- [ ] **Step 1: Тест дефолта**

```python
def test_sqlite_is_local_default(self):
    with patch.dict(os.environ, {'DB_ENGINE': ''}, clear=False):
        self.assertNotEqual(settings.DATABASES['default']['ENGINE'], 'django.db.backends.postgresql')
```

- [ ] **Step 2: RED.**
- [ ] **Step 3: Убрать глобальный `DB_ENGINE: postgres` из compose, добавить production profile, обновить Runbook.**
- [ ] **Step 4: GREEN** + `docker compose config --quiet`.
- [ ] **Step 5: Коммит** — `chore: scope postgres to production profile`.

### Task 17: Финальная верификация и документация

**Files:**
- Modify: `docs/README.md`, `docs/FUNCTIONAL_AUDIT.md`
- Test: полный прогон

- [ ] **Step 1: Запустить `manage.py check`, `makemigrations --check --dry-run`, `manage.py test`.**
- [ ] **Step 2: Пройти браузерный сценарий из `FUNCTIONAL_AUDIT.md` и записать результат.**
- [ ] **Step 3: Обновить документы под фактическое поведение, без «планов».**
- [ ] **Step 4: Коммит** — `docs: record verified behavior after improvements`.

## Self-Review

- [x] Каждый пункт spec покрыт задачей: A — Tasks 1–5, B — 6–11, C — 12–16.
- [x] Review Focus: heartbeat — Task 4, свежий снимок — Task 3, single-admin — Task 8, платный тест — Task 12, утечка RAG — Task 15.
- [x] Типы и имена согласованы: `backfill_funding_for_pair`, `scheduler_heartbeat`, `empty_reason`, `effective_mode`, `check_connection`, `citations`.
- [x] План не содержит TBD; решения, оставленные исполнителю, перечислены в spec.
