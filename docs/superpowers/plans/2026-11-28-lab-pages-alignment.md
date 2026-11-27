# Lab Pages Alignment Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Привести `/strategies/`, `/carry/`, `/arbitrage/`, `/research/` к единой логике с ядром Nautilus: честные подписи, общие движки и фоновые задачи.

**Architecture:** Пять последовательных срезов: A (подписи/давность) → B1 (Carry через `CarryEngine` + инфраструктура `LabJob`) → B2 (Studio: арбитр V2 + `studio_rules` walk-forward + допуск с проверкой хэша) → B3 (Research как фоновые задачи) → B4 (Arbitrage: персистентный кэш и экономика). Общая инфраструктура задач закладывается в B1 и переиспользуется в B3/B4; `apps/strategies/resolver.py` остаётся единым входом стратегии и не дублируется.

**Tech Stack:** Django 5 / Python 3.13, SQLite + Django ORM, existing `nautilus-ds.css` + `window.NautilusHTTP.fetchJson`, `threading.Thread` для фоновых задач по образцу `KnowledgeJobManager`.

**Spec:** `docs/superpowers/specs/2026-11-28-lab-pages-alignment-design.md`

## Global Constraints

- Не перезаписывать незакоммиченные правки пользователя в `apps/core/runtime_manager.py`, `apps/decision/fundamentals.py`, `apps/decision/pipeline.py`, `apps/decision/sources.py`, `apps/market_data/fundamentals_ingestion.py`, `apps/market_data/management/commands/sync_fundamentals.py`, `scripts/fetch_youtube_subs.py`.
- Не изменять `apps/strategies/resolver.py` (кроме случаев, явно оговорённых в задаче 5), `apps/execution/terminal_api.py`, `apps/decision/*` без отдельного упоминания в задаче.
- Не добавлять внешние зависимости. Не создавать персональные Studio-стратегии: `StudioStrategy.user` всегда `None`.
- Сохранить все четыре URL и навигацию; мутации Studio остаются только для `is_staff`.
- Все фоновые задачи проверяют владельца аккаунта и закрывают соединения через `close_old_connections()`.
- Тесты запускать из корня репозитория: `.venv\Scripts\python.exe manage.py test apps.accounts apps.strategies apps.execution apps.market_data apps.decision apps.core`.
- После каждой миграции: `.venv\Scripts\python.exe manage.py makemigrations --check --dry-run` — должен быть чистым.
- Следовать существующему стилю Django-проекта. Пользовательские тексты — на русском, без эмодзи и иероглифов.

## Review Focus

1. **Studio-конфиг изменён после `PASSED`** — неожиданный LIVE-допуск недопустим; тест в задаче 6 проверяет отказ гейта при несовпадении `config_hash`.
2. **Carry с устаревшими котировками/отрицательным basis/закрытым `PathConfig`** — страница не должна показывать зелёный; тест в задаче 3 проверяет статус «кандидат» и причины.
3. **Пустой `metrics` и двойной вызов арбитра** — превью Studio должно получить `strategy` и реальный `funding_rate_pct`; тест в задаче 5 проверяет аргументы вызова и отсутствие арбитра в `evaluate_live`.
4. **Перезагрузка `/research/` во время фонового бэктеста** — опрос продолжается по `job_id`, второго синхронного пути нет; тест в задаче 8 проверяет GET с `job_id` и отсутствие inline-запуска.
5. **Арбитраж без `interval_hours` и с упавшей биржей** — fallback 8 ч с пометкой, изоляция ошибок, порог из настроек; тест в задаче 10 проверяет payload и формулу.

---

### Task 1: Срез A — честные подписи и давность

**Files:**
- Modify: `templates/strategies_studio.html`, `templates/carry_radar.html`, `templates/arbitrage.html`, `templates/research.html`
- Modify: `apps/execution/views.py:649-666`, `apps/execution/mvp_views.py:106-127`
- Test: `apps/execution/tests_cross_page_qa.py`

**Interfaces:**
- Consumes: ничего от предыдущих задач.
- Produces: в контексте страниц ключи `data_as_of` (ISO-строка или `None`) и `freshness_warning` (строка); в `arbitrage.html` — `cached_scan_json` с полем `scanned_at` (уже есть).

- [ ] **Step 1: Write the failing test**

```python
def test_lab_pages_expose_data_as_of(self):
    for url in ('/strategies/', '/carry/', '/arbitrage/', '/research/'):
        resp = self.client.get(url + '?account_id=1')
        self.assertContains(resp, 'Данные:')
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv\Scripts\python.exe manage.py test apps.execution.tests_cross_page_qa -v 2`
Expected: FAIL — подписи «Данные:» нет.

- [ ] **Step 3: Добавить `data_as_of` в контекст и блок подписи в шаблоны**

Источник `data_as_of`: carry — максимум `CarrySnapshot.timestamp`; research — максимум `BacktestResult.created_at`; arbitrage — `cached_scan['scanned_at']`; studio — последняя закрытая свеча выбранной пары (`closed_candle_cutoff`). Все четыре значения передать в контекст под ключом `data_as_of`. В каждом шаблоне вывести блок «Данные: {{ data_as_of|default:"нет" }}» и бейдж «устарело», если возраст > 1 сутки. Дополнительные подписи: carry — «кандидат, требует проверки execution» вместо `ACTIONABLE`; arbitrage — «ориентировочный нетто без вывода/перевода» и развёрнутый список `exchange_errors`; research — колонки `engine_version`, `data_end`, возраст и предупреждение о дате рейтинга; studio — «быстрая проверка на 500 свечах, не walk-forward/OOS».

- [ ] **Step 4: Run test to verify it passes**

Run: `.venv\Scripts\python.exe manage.py test apps.execution.tests_cross_page_qa -v 2`
Expected: PASS.

- [ ] **Step 5: Commit**

`git add templates/ apps/execution/views.py apps/execution/mvp_views.py apps/execution/tests_cross_page_qa.py && git commit -m "feat(lab): add honest data-freshness labels to lab pages"`

---

### Task 2: Инфраструктура `LabJob` и API `/api/lab/jobs/`

**Files:**
- Create: `apps/strategies/lab_jobs.py`
- Create: `apps/strategies/lab_api.py`
- Create: `apps/strategies/tests_lab_jobs.py`
- Modify: `apps/strategies/models.py` (добавить `LabJob`)
- Create: `apps/strategies/migrations/0009_labjob.py`
- Modify: `config/urls.py:49-95`

**Interfaces:**
- Consumes: nothing.
- Produces:
  - `LabJob`_fields: `kind` (`research_wf|carry_scan|arb_scan`), `account_id`, `pair_id` (nullable), `params_hash`, `params_json`, `status` (`QUEUED|RUNNING|DONE|FAILED`), `stage`, `progress_pct`, `result_json`, `error_text`, `created_by_id`, timestamps.
  - `LabJobManager.enqueue_or_reuse(*, kind, account, pair=None, params: dict, user_id=None, run_sync=False) -> tuple[LabJob, bool]`
  - `LabJobManager.serialize(job: LabJob) -> dict` (ключи `id, kind, status, stage, progress_pct, result, error_text, started_at, updated_at, finished_at`)
  - `api_lab_jobs(request)` по `GET /api/lab/jobs/?job_id=…` и `POST` с `action=enqueue`.

- [ ] **Step 1: Write the failing test**

```python
def test_enqueue_or_reuse_is_single_flight_and_rejects_foreign_account(self):
    job1, reused1 = LabJobManager.enqueue_or_reuse(kind='research_wf', account=self.account, params={'strategy': 'trend_breakout'}, user_id=self.user.id)
    job2, reused2 = LabJobManager.enqueue_or_reuse(kind='research_wf', account=self.account, params={'strategy': 'trend_breakout'}, user_id=self.user.id)
    assert reused2 is True and job2.id == job1.id
    with self.assertRaises(PermissionError):
        LabJobManager.enqueue_or_reuse(kind='research_wf', account=self.foreign_account, params={}, user_id=self.user.id)
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv\Scripts\python.exe manage.py test apps.strategies.tests_lab_jobs -v 2`
Expected: FAIL — `LabJobManager` не определена.

- [ ] **Step 3: Реализовать модель, менеджер и API**

Модель и миграция — по образцу `KnowledgeSyncJob`. `enqueue_or_reuse` проверяет владельца аккаунта, ищет активные задачи с тем же `(kind, account_id, pair_id, params_hash)`, помечает задачи без прогресса >30 мин как `FAILED` (`stage='stale'`), при `run_sync=False` стартует daemon-поток с `close_old_connections()`. Исполнитель задачи — отдельный метод `LabJobManager._execute`, пока только валидирует `params_json` и пишет `result_json={'ok': True}`; реальные исполнители добавляются в задачах 3/8/11.

- [ ] **Step 4: Run tests and migration check**

Run: `.venv\Scripts\python.exe manage.py test apps.strategies.tests_lab_jobs -v 2 && .venv\Scripts\python.exe manage.py makemigrations --check --dry-run`
Expected: PASS, `No changes detected`.

- [ ] **Step 5: Commit**

`git add apps/strategies && git commit -m "feat(lab): add LabJob queue with single-flight and polling API"`

---

### Task 3: Срез B1 — Carry через `CarryEngine`

**Files:**
- Create: `apps/strategies/carry_radar.py`
- Modify: `apps/execution/views.py:634-666`
- Modify: `templates/carry_radar.html`
- Modify: `apps/strategies/tests_carry.py`

**Interfaces:**
- Consumes: `LabJobManager.enqueue_or_reuse` (задача 2), `CarryEngine.analyze_pair(account, pair, capital_pct=Decimal, now=None) -> dict` (существующий), `PathConfig`, `SystemGlobalSettings`.
- Produces: `CarryRadarService.rows(account, settings, trade_mode='PAPER') -> list[dict]`, где каждая строка содержит поля `CarryEngine` плюс `display_status` (`READY|CANDIDATE`), `reasons: list[str]`, `basis_pct`, `price_age_minutes`, `capital_split_pct`.

- [ ] **Step 1: Write the failing test**

```python
def test_carry_page_does_not_write_snapshots_on_get_and_status_matches_engine(self):
    self.client.force_login(self.user)
    before = CarrySnapshot.objects.count()
    resp = self.client.get('/carry/?account_id=1')
    self.assertTrue(any(r['display_status'] == 'CANDIDATE' for r in resp.context['rows']))
    self.assertEqual(CarrySnapshot.objects.count(), before)
    self.assertContains(resp, 'basis')
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv\Scripts\python.exe manage.py test apps.strategies.tests_carry -v 2`
Expected: FAIL.

- [ ] **Step 3: Реализовать сервис и переключить вьюху**

`CarryRadarService.rows` вызывает `CarryEngine.analyze_pair` для активных пар; `display_status='READY'` только если `is_actionable` и `PathConfig.CARRY.is_enabled/execution_ready`, `settings.carry_execution_enabled`, число открытых позиций `< carry_max_positions`, а для LIVE дополнительно `live_ready`. GET в `carry_radar_view` больше не вызывает `CarryAnalyzer.scan(save=True)`; результат сервиса передаётся в контекст под ключом `rows`. POST `refresh_carry` создаёт `LabJob(kind='carry_scan')` и редиректит с `job_id`. Шаблон показывает `display_status`, `reasons`, basis, возраст цены и источник порога.

- [ ] **Step 4: Run test to verify it passes**

Run: `.venv\Scripts\python.exe manage.py test apps.strategies.tests_carry -v 2`
Expected: PASS.

- [ ] **Step 5: Commit**

`git add apps/strategies/carry_radar.py apps/strategies/tests_carry.py apps/execution/views.py templates/carry_radar.html && git commit -m "feat(carry): align radar with execution engine and stop writing on GET"`

---

### Task 4: Срез B2a — `StudioStrategy` и `config_hash`

**Files:**
- Modify: `apps/strategies/models.py` (`StudioStrategy`)
- Create: `apps/strategies/migrations/0010_studiostrategy.py`
- Modify: `apps/strategies/studio.py:168-233, 360-443`
- Modify: `apps/strategies/tests_studio.py`

**Interfaces:**
- Consumes:nothing.
- Produces: `StudioStrategy` (поля `user=None`, `config` JSON, `config_hash`, `builtin`, `is_active`, `version`, timestamps); `StrategyStudioService.list_strategies()`, `save_strategy()`, `get_active_strategy()` сохраняют тот же контракт, что и сейчас, но читают БД с fallback на `memory/strategies/studio.json`; `config_hash(raw: dict) -> str` = sha256 канонического JSON sanitized-конфига.

- [ ] **Step 1: Write the failing test**

```python
def test_studio_json_is_imported_once_and_config_hash_is_stable(self):
    saved = self.make_cfg(name='Ensemble X')
    first = StrategyStudioService.save_strategy(saved)
    second = StrategyStudioService.save_strategy(dict(saved))
    assert first['config_hash'] == second['config_hash']
    assert StudioStrategy.objects.filter(config_hash=first['config_hash']).count() == 1
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv\Scripts\python.exe manage.py test apps.strategies.tests_studio -v 2`
Expected: FAIL.

- [ ] **Step 3: Реализовать модель, миграцию и импорт JSON**

При первом обращении к сервису, если таблица пуста, прочитать `memory/strategies/studio.json`, посчитать хэш для каждого конфига и записать в БД; исходный файл не удалять и не перезаписывать до успешного импорта. `_sanitize_strategy` расширяется полем `config_hash`, рассчитанным из канонического представления.

- [ ] **Step 4: Run tests and migration check**

Run: `.venv\Scripts\python.exe manage.py test apps.strategies.tests_studio -v 2 && .venv\Scripts\python.exe manage.py makemigrations --check --dry-run`
Expected: PASS, `No changes detected`.

- [ ] **Step 5: Commit**

`git add apps/strategies/models.py apps/strategies/migrations apps/strategies/studio.py apps/strategies/tests_studio.py && git commit -m "feat(studio): persist strategies in DB with config hash"`

---

### Task 5: Срез B2b — арбитр в превью Studio

**Files:**
- Modify: `apps/strategies/studio.py:499-541`
- Modify: `apps/execution/mvp_views.py:938-965`
- Modify: `apps/strategies/tests_studio.py`, `apps/execution/tests_mvp.py`

**Interfaces:**
- Consumes: `SignalArbiter.evaluate(signal, account=..., fundamental_snapshot=..., influencer_ctx=...) -> dict` (существующий), `get_pair_market_snapshot(pair) -> dict` с ключом `funding_pct`, `StudioStrategy` (задача 4).
- Produces: `StrategyStudioService.evaluate_live(raw_cfg, pair) -> dict` (без вызова арбитра, поле `arbiter=None`); `StrategyStudioService.evaluate_with_arbiter(raw_cfg, pair, account, settings=None) -> dict`.

- [ ] **Step 1: Write the failing test**

```python
@patch('apps.strategies.studio.SignalArbiter.evaluate')
def test_preview_passes_strategy_and_funding_metrics(self, mock_eval):
    StrategyStudioService.evaluate_with_arbiter(self.cfg, self.pair, self.account)
    signal = mock_eval.call_args.args[0]
    assert signal['strategy'] == self.cfg['id']
    assert 'funding_rate_pct' in signal['metrics']
    assert mock_eval.call_args.kwargs['account'] == self.account
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv\Scripts\python.exe manage.py test apps.strategies.tests_studio -v 2`
Expected: FAIL — метод отсутствует.

- [ ] **Step 3: Разделить evaluate_live и evaluate_with_arbiter**

Убрать вызов `SignalArbiter.evaluate` из `evaluate_live`, оставить `arbiter=None` в результате. Новый метод собирает сигнал с `strategy=cfg['id']` и `metrics={'funding_rate_pct': <funding_pct из get_pair_market_snapshot(pair)>}` (нет данных → `0`), затем вызывает арбитра с `account`, `fundamental_snapshot`, `influencer_ctx`. `api_studio_run` зовёт новый метод; `resolver.py` продолжает звать `evaluate_live` и не вызывает арбитр повторно внутри Studio.

- [ ] **Step 4: Run test to verify it passes**

Run: `.venv\Scripts\python.exe manage.py test apps.strategies.tests_studio apps.execution.tests_mvp -v 2`
Expected: PASS.

- [ ] **Step 5: Commit**

`git add apps/strategies/studio.py apps/execution/mvp_views.py apps/strategies/tests_studio.py apps/execution/tests_mvp.py && git commit -m "feat(studio): give preview arbiter real account and funding context"`

---

### Task 6: Срез B2c — `studio_rules` в walk-forward и гейте

**Files:**
- Modify: `apps/strategies/backtest.py:946-950, 1157-1230, 1267-1311, 1424-1494`
- Modify: `apps/strategies/gate.py:32-42, 55-70`
- Create: `apps/strategies/tests_studio_rules.py`

**Interfaces:**
- Consumes: `BacktestEngine.run_walk_forward(pair, strategy, timeframe, train_days, test_days, step_days, grid=None, ...) -> BacktestResult`; `_score_bar(i, bars, series, cfg) -> tuple[str,int,int,list]`; `_compute_stop_tp(side, entry, atr, cfg) -> tuple[float, float|None]`.
- Produces: `strategy='studio_rules'` и `BacktestResult.params['config_hash']` / `['studio_config_id']`; `ResearchGate.STRATEGY_BY_MODE['STUDIO_ACTIVE'] = 'studio_rules'`; гейт дополнительно сравнивает `config_hash` активного конфига с хэшом результата.

- [ ] **Step 1: Write the failing test**

```python
def test_gate_rejects_studio_result_when_config_changed(self):
    BacktestResult.objects.create(
        pair=self.pair, strategy='studio_rules', status='PASSED',
        engine_version='wf-v1', is_oos_positive=True, oos_trades=50,
        oos_net_return_pct=Decimal('5'), oos_max_drawdown_pct=Decimal('5'),
        deflated_sharpe=Decimal('1.5'), data_end=timezone.now(),
        params={'config_hash': 'aaa', 'studio_config_id': 'c1'},
    )
    with patch('apps.strategies.studio.StrategyStudioService.get_active_strategy',
               return_value={'id': 'c1', 'config_hash': 'bbb'}):
        decision = ResearchGate.evaluate(self.pair, strategy='studio_rules')
    assert decision.allowed is False
    assert 'конфигурация изменена' in decision.reason
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv\Scripts\python.exe manage.py test apps.strategies.tests_studio_rules -v 2`
Expected: FAIL.

- [ ] **Step 3: Зарегистрировать `studio_rules` в движке и гейте**

Добавить `studio_rules` в список допустимых стратегий `run_walk_forward`/`simulate`, `_default_grid` (возвращает `[cfg]`), `_indicator_cache_key`, warmup/EMA200-логику (220 если включён EMA>=200, иначе 50). В `simulate` отдельная ветка: сигнал из `_score_bar(i-1)`, вход/стоп/TP из `_compute_stop_tp`, затем общая машина сделок. В `gate.py` снять hard-block `studio_active`, заменить на проверку `config_hash` наряду с engine_version/давностью/OOS-порогами.

- [ ] **Step 4: Run test to verify it passes**

Run: `.venv\Scripts\python.exe manage.py test apps.strategies.tests_studio_rules apps.strategies.tests_resolver -v 2`
Expected: PASS.

- [ ] **Step 5: Commit**

`git add apps/strategies/backtest.py apps/strategies/gate.py apps/strategies/tests_studio_rules.py && git commit -m "feat(research): add studio_rules walk-forward and hash-bound live gate"`

---

### Task 7: Срез B2d — кнопка walk-forward в Studio

**Files:**
- Modify: `templates/strategies_studio.html:240-330`
- Modify: `apps/execution/mvp_views.py:891-933`
- Modify: `apps/execution/tests_mvp.py`

**Interfaces:**
- Consumes: `LabJobManager.enqueue_or_reuse(kind='research_wf', account, pair, params, user_id)` (задача 2); `config_hash` из задачи 4.

- [ ] **Step 1: Write the failing test**

```python
def test_studio_walk_forward_button_enqueues_job(self):
    self.user.is_staff = True
    self.user.save(update_fields=['is_staff'])
    self.client.force_login(self.user)
    resp = self.client.post('/api/studio/strategies/', data=json.dumps({
        'action': 'walk_forward', 'symbol': 'BTC/USDT:USDT', 'id': 'preset_triple_st',
    }), content_type='application/json')
    assert resp.json()['job_id']
    assert LabJob.objects.filter(kind='research_wf').exists()
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv\Scripts\python.exe manage.py test apps.execution.tests_mvp -v 2`
Expected: FAIL.

- [ ] **Step 3: Добавить действие и кнопку**

Новое действие `walk_forward` в `api_studio_strategies` (только `is_staff`) создаёт задачу с `params={'symbol': …, 'strategy': 'studio_rules', 'config_id': id, 'config_hash': hash}` и возвращает `job_id`. В Studio добавить кнопку «Прогнать walk-forward для LIVE», показывающую статус задачи и ссылку на `/research/?job_id=…`.

- [ ] **Step 4: Run test to verify it passes**

Run: `.venv\Scripts\python.exe manage.py test apps.execution.tests_mvp -v 2`
Expected: PASS.

- [ ] **Step 5: Commit**

`git add templates/strategies_studio.html apps/execution/mvp_views.py apps/execution/tests_mvp.py && git commit -m "feat(studio): enqueue walk-forward from studio"`

---

### Task 8: Срез B3a — Research как фоновая задача

**Files:**
- Modify: `apps/strategies/lab_jobs.py` (исполнитель `research_wf`)
- Modify: `apps/execution/views.py:670-767`
- Modify: `config/urls.py`
- Modify: `templates/research.html:1-120`
- Modify: `apps/execution/tests.py`

**Interfaces:**
- Consumes: `LabJobManager.serialize(job)` (задача 2), `BacktestEngine.run_walk_forward` (задача 6).
- Produces: `GET /api/lab/jobs/?job_id=…` -> `{'ok': True, 'job': {...}, 'result': {'backtest_result_id': int, 'status': str, 'oos_net_return_pct': float, 'deflated_sharpe': float}}`; `/research/?job_id=<uuid>` продолжает опрос.

- [ ] **Step 1: Write the failing test**

```python
# В setUp: пользователь, аккаунт и LabJob(kind='research_wf', status='DONE').
def test_research_get_with_job_id_polls_and_does_not_run_backtest_inline(self):
    self.client.force_login(self.user)
    with patch('apps.execution.views.BacktestEngine.run_walk_forward') as mock_run:
        resp = self.client.get('/research/?account_id=1&job_id=' + str(self.job.id))
    mock_run.assert_not_called()
    self.assertContains(resp, 'job-progress')
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv\Scripts\python.exe manage.py test apps.execution.tests -v 2`
Expected: FAIL.

- [ ] **Step 3: Переключить запуск на задачу**

Исполнитель `research_wf` вызывает `BacktestEngine.run_walk_forward` с параметрами из `params_json`, записывает `result_json` с указателем на `BacktestResult`. POST `/research/` создаёт задачу и редиректит с `job_id`; GET с `job_id` отдаёт страницу с контейнером `#job-progress`, JS опрашивает `/api/lab/jobs/`. Без `job_id` — последняя задача по паре за 24 ч. JS `confirm()` удаляется.

- [ ] **Step 4: Run test to verify it passes**

Run: `.venv\Scripts\python.exe manage.py test apps.execution.tests -v 2`
Expected: PASS.

- [ ] **Step 5: Commit**

`git add apps/strategies/lab_jobs.py apps/execution/views.py config/urls.py templates/research.html apps/execution/tests.py && git commit -m "feat(research): run walk-forward in background job"`

---

### Task 9: Срез B3b — история, давность и реальные исходы

**Files:**
- Modify: `apps/execution/views.py:738-766`
- Modify: `templates/research.html:120-241`
- Modify: `apps/execution/tests.py`

**Interfaces:**
- Consumes: `SignalOutcomeEvaluator.summarize(proposals) -> dict` (существующий), `TradeProposal.signal['strategy']`.
- Produces: ключ контекста `results` — `list[dict]` со строками `{..., 'engine_version', 'data_end', 'age_days', 'approved_for_live', 'real_outcome'}` (не queryset моделей); `cs_ranking['as_of']` и `cs_ranking['stale']`.

- [ ] **Step 1: Write the failing test**

```python
def test_research_history_shows_engine_version_and_outcome(self):
    self.client.force_login(self.user)
    resp = self.client.get('/research/?account_id=1')
    self.assertContains(resp, 'Движок')
    self.assertContains(resp, 'Реальный исход')
    assert any('age_days' in row for row in resp.context['results'])
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv\Scripts\python.exe manage.py test apps.execution.tests -v 2`
Expected: FAIL.

- [ ] **Step 3: Добавить колонки и подпись давности**

В `research_view` обогатить строки истории; `real_outcome` искать по `signal['strategy'] == params['studio_config_id']` либо алиасу `studio_active`, нет совпадений → `None` (в шаблоне прочерк). Для кросс-секционного рейтинга вычислить возраст и вывести предупреждение при >1 суток.

- [ ] **Step 4: Run test to verify it passes**

Run: `.venv\Scripts\python.exe manage.py test apps.execution.tests -v 2`
Expected: PASS.

- [ ] **Step 5: Commit**

`git add apps/execution/views.py templates/research.html apps/execution/tests.py && git commit -m "feat(research): show engine version, freshness and real outcomes"`

---

### Task 10: Срез B4a — персистентность и экономика арбитража

**Files:**
- Modify: `apps/strategies/models.py` (`ArbScan`)
- Create: `apps/strategies/migrations/0011_arbscan.py`
- Modify: `apps/accounts/models.py` (поля `arb_min_net_spread_pct`, `arb_min_profit_usd`, `arb_fee_round_trip_pct`)
- Create: `apps/accounts/migrations/0017_arb_settings.py`
- Modify: `apps/strategies/arbitrage.py:82-87, 97-106, 168-188`
- Modify: `apps/strategies/tests_arbitrage.py`

**Interfaces:**
- Consumes: nothing.
- Produces: `ArbScan(created_at, quotes_count, payload_json, exchange_errors)`; `CrossExchangeArbitrageScanner.scan(..., settings=None) -> dict`, где quote содержит `interval_hours` (или `None`); `funding_opportunities[].interval_hours` и `interval_source` (`exchange|fallback_8h`).

- [ ] **Step 1: Write the failing test**

```python
def test_funding_apr_uses_actual_interval_and_marks_fallback(self):
    payload = {'BTC/USDT:USDT': {'bid': 1, 'ask': 1, 'last': 1, 'funding_rate': 0.0001, 'interval_hours': 4}}
    result = CrossExchangeArbitrageScanner._funding_rows({'binance': payload, 'okx': payload}, ['BTC/USDT:USDT'])
    assert result[0]['interval_hours'] == 4
    assert result[0]['interval_source'] == 'exchange'
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv\Scripts\python.exe manage.py test apps.strategies.tests_arbitrage -v 2`
Expected: FAIL.

- [ ] **Step 3: Реализовать модели и расчёт**

Убрать class-level `_cached_scan`; `scan()` остаётся чистым, результат сохраняется в `ArbScan`. В `_fetch_exchange_snapshot` добавить `interval_hours` из `load_markets()[sym]['info']` или `fetchFundingRates`, при отсутствии — `None` с пометкой fallback. Формула APR: `diff * (24/interval_hours) * 365`. Пороги читать из настроек; `actionable` требует и `%`, и `$` прибыли.

- [ ] **Step 4: Run tests and migration check**

Run: `.venv\Scripts\python.exe manage.py test apps.strategies.tests_arbitrage -v 2 && .venv\Scripts\python.exe manage.py makemigrations --check --dry-run`
Expected: PASS, `No changes detected`.

- [ ] **Step 5: Commit**

`git add apps/strategies/models.py apps/strategies/migrations apps/accounts/models.py apps/accounts/migrations apps/strategies/arbitrage.py apps/strategies/tests_arbitrage.py && git commit -m "feat(arbitrage): persist scans and use real funding interval"`

---

### Task 11: Срез B4b — арбитраж через задачу и историю

**Files:**
- Modify: `apps/strategies/lab_jobs.py` (исполнитель `arb_scan`)
- Modify: `apps/execution/mvp_views.py:106-168`
- Modify: `templates/arbitrage.html:1-181`
- Modify: `apps/execution/tests_mvp.py`

**Interfaces:**
- Consumes: `LabJobManager` (задача 2), `ArbScan` (задача 10).
- Produces: GET `/arbitrage/` читает последний `ArbScan` из БД; POST `/api/arbitrage/scan/` создаёт `LabJob(kind='arb_scan')`.

- [ ] **Step 1: Write the failing test**

```python
def test_arbitrage_scan_enqueues_job_and_page_shows_last_scan(self):
    self.client.force_login(self.user)
    resp = self.client.post('/api/arbitrage/scan/', data=json.dumps({'exchanges': ['binance'], 'symbols': ['BTC/USDT:USDT']}), content_type='application/json')
    assert resp.json()['job_id']
    resp = self.client.get('/arbitrage/?account_id=1')
    self.assertContains(resp, 'История сканов')
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv\Scripts\python.exe manage.py test apps.execution.tests_mvp -v 2`
Expected: FAIL.

- [ ] **Step 3: Переключить страницу на БД и задачу**

`arbitrage_view` читает последний `ArbScan` и передаёт его в шаблон вместе с ошибками бирж; `api_arbitrage_scan` создаёт задачу и возвращает `job_id`. В шаблоне — статус задачи, история сканов, явная пометка `interval=8h (по умолчанию)` и ссылка «Открыть в терминале» на `/terminal/?account_id=…&symbol=…`.

- [ ] **Step 4: Run test to verify it passes**

Run: `.venv\Scripts\python.exe manage.py test apps.execution.tests_mvp -v 2`
Expected: PASS.

- [ ] **Step 5: Commit**

`git add apps/strategies/lab_jobs.py apps/execution/mvp_views.py templates/arbitrage.html apps/execution/tests_mvp.py && git commit -m "feat(arbitrage): move scan to job and show persisted history"`

---

### Task 12: Финальная верификация

**Files:** нет новых; проверка всех изменённых файлов.

- [ ] **Step 1: Полный прогон тестов**

Run: `.venv\Scripts\python.exe manage.py test apps.accounts apps.strategies apps.execution apps.market_data apps.decision apps.core -v 1`
Expected: PASS.

- [ ] **Step 2: Проверка миграций**

Run: `.venv\Scripts\python.exe manage.py makemigrations --check --dry-run`
Expected: `No changes detected`.

- [ ] **Step 3: Живая проверка в Orca-браузере**

Открыть под `admin/admin` четыре страницы, нажать «Проверить» в Studio, «Обновить» в Carry, «Сканировать биржи» в Arbitrage, «Запустить бэктест» в Research; убедиться, что подписи давности, статусы и ссылки на задачи отображаются, а у новых задач меняется `progress_pct`.

- [ ] **Step 4: Проверка графа изменений**

Вызвать `detect_changes()` codebase-memory и убедиться, что нет затронутых символов в `resolver.py`, `terminal_api.py`, `decision/*` сверх явно описанных в задачах 5–6.

- [ ] **Step 5: Commit (если нужны правки по результатам проверки)**

`git add -A && git commit -m "fix(lab): address verification findings"`

---

## Self-review

- Spec §1 (факты) — отражено в задаче 1 и Review Focus.
- Spec §2 (цели/анти-цели) — задачи 3, 5, 6, 8, 10.
- Spec §3 (ограничения) — Global Constraints.
- Spec §4 (подходы) — Architecture.
- Spec §5.1–5.9 (решения) — задачи 3, 5, 6, 9, 10, 2.
- Spec §6 (срезы) — задачи 1–11.
- Spec §7 (верификация) — задача 12.
- Spec §9.1–9.8 (уточнения builder-check) — задачи 6, 3, 5, 4, 9, 8, 10.
- Непокрытых требований не осталось.
