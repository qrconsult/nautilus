# Research и Strategy Studio: расширение — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** добавить пакетный запуск и пояснения на `/research/`, «Все пары» на `/strategies/`, а также расширить конструктор правил Studio hidden-параметрами и новыми блоками без изменения формата стратегий.

**Architecture:** серверная expands опций `__all__` в набор задач/результатов; Studio остаётся системой голосующих блоков — новые индикаторы добавляются в `_precompute_series`/`_score_bar`, санитизация даёт значения по умолчанию для старых конфигураций.

**Tech Stack:** Django 5, Python, SQLite,existing `_ema/_atr/_adx/_rsi/_bollinger/_donchian/_wavetrend`, `LabJobManager`, vanilla JS в шаблонах.

**Spec:** `docs/superpowers/specs/2026-11-29-research-and-studio-expansion-design.md`

## Global Constraints

- Одна задача `research_wf` = одна пара + один таймфрейм; механику воркера не менять.
- `__all__` — единственное служебное значение для «Все пары» / «Все таймфреймы».
- Старые сохранённые стратегии обязаны загружаться без миграции: новые ключи получают дефолты в `_sanitize_core`.
- Все новые блоки голосуют LONG/SHORT по существующей схеме `min_votes`; формат `rules` не ломается.
- Тесты запускать через `.venv\Scripts\python.exe manage.py test ...`; Django на Windows возвращает exit code 1 даже при `OK` — ориентироваться на строку `OK`.

## Review Focus

- `symbol=__all__` + `timeframe=1h` — ожидается N задач, а не одна; тест в Task 1.
- `symbol=BTC/USDT:USDT` + `timeframe=__all__` — ожидается 4 задачи, а не одна; тест в Task 1.
- Стратегия без новых ключей правил — ожидается загрузка без ошибки; тест в Task 3.
- Невалидные числа в новых параметрах — ожидается clamp к диапазону, а не падение; тест в Task 3.
- Фандинг/OI отсутствуют — ожидается «нет голоса», а не ложный LONG/SHORT; тест в Task 4.

---

### Task 1: `/research/` — пояснение, пакетный запуск, фильтры истории

**Files:**
- Modify: `apps/execution/views.py:687-882` (`research_view`)
- Modify: `templates/research.html:5-100,200-253`
- Test: `apps/execution/tests_research_batch.py` (create)

**Interfaces:**
- Consumes: `LabJobManager.enqueue_or_reuse(kind='research_wf', account=..., pair=..., params=dict, user_id=int) -> tuple[LabJob, bool]`
- Produces: POST `symbol`/`timeframe` со значением `__all__`; GET `batch=<id,id>`, `filter_symbol`, `filter_timeframe`.

- [ ] **Step 1: failing test — expands `__all__`**
  `apps/execution/tests_research_batch.py`: залогиненный staff, POST `/research/` с `action=run_backtest`, `symbol=__all__`, `timeframe=__all__`, ожидается `LabJob` count = `pairs*4`, все `kind='research_wf'`, у каждого уникальный `params_json['timeframe']`.
- [ ] **Step 2: failing test — partial all**
  POST с `symbol='BTC/USDT:USDT'`, `timeframe=__all__` → ровно 4 задачи, все с этим symbol.
- [ ] **Step 3: run tests, expect FAIL**
  `.venv\Scripts\python.exe manage.py test apps.execution.tests_research_batch`
- [ ] **Step 4: implement server**
  В `research_view`: если `symbol == '__all__'` или `timeframe == '__all__'`, построить пары (все из `pairs`) и TF (`('1h','4h','12h','1d')`) и для каждой комбинации вызвать `enqueue_or_reuse`; при редиректе добавить `batch=<csv ids>`; на GET прочитать `batch` и передать `batch_jobs` в контекст. Для `symbol='__all__'` выбор пары для gate/brief оставить прежним алгоритмом (не искать пару с symbol `__all__`). Добавить фильтры истории `filter_symbol`/`filter_timeframe` с дефолтом «все».
- [ ] **Step 5: implement template**
  Карточка «Что делает эта страница» с 4–5 пунктами; в форме опции «Все пары»/«Все таймфреймы»; карточка «Пакетный запуск» со списком `batch_jobs` (пара, TF, статус, ссылка); над историей селекторы фильтров.
- [ ] **Step 6: run tests, expect OK**
- [ ] **Step 7: commit**
  `git commit -m "feat(research): пакетный запуск по всем парам и таймфреймам, пояснение страницы"`

---

### Task 2: `/strategies/` — «Все пары» для проверки и walk-forward

**Files:**
- Modify: `apps/execution/mvp_views.py:1211-1249` (`api_studio_strategies`, action `walk_forward`)
- Modify: `apps/execution/mvp_views.py:1254-1282` (`api_studio_run`)
- Modify: `templates/strategies_studio.html:13-17,386-470`
- Test: `apps/execution/tests_studio_all_pairs.py` (create)

**Interfaces:**
- Consumes: `StrategyStudioService.evaluate_with_arbiter(cfg, pair, account, settings=...)`, `StrategyStudioService.backtest(cfg, pair, limit=500)`, `LabJobManager.enqueue_or_reuse(...)`.
- Produces: `api_studio_run` → `{'ok': True, 'all_pairs': True, 'rows': [str,...]}`; `walk_forward` → `{'ok': True, 'job_id': str, 'jobs': [str,...]}`.

- [ ] **Step 1: failing test — check_all**
  POST `/api/studio/run/` с `symbol='__all__'` и валидным `strategy` → `all_pairs=True`, `len(rows) == len(pairs)`, каждая строка содержит `symbol`, `action`, `net_return_pct`.
- [ ] **Step 2: failing test — walk_forward all**
  POST `/api/studio/strategies/` с `action='walk_forward'`, `symbol='__all__'` → `len(jobs)==len(pairs)`, каждый id существует как `LabJob`.
- [ ] **Step 3: run tests, expect FAIL**
- [ ] **Step 4: implement server**
  В `api_studio_run`: при `symbol == '__all__'` пройти по парам, переиспользовать существующий код evaluate/backtest, собрать строки с `{symbol, action, reason, net_return_pct, winrate_pct, trades_count, error}`, ограничить список 50 парами. В `walk_forward`: при `__all__` поставить задачу на каждую пару с текущим таймфреймом стратегии, вернуть `jobs`; оставить `job_id` первой задачи для совместимости.
- [ ] **Step 5: implement template**
  Добавить option «Все пары» (`__all__`); при массиве `rows` рисовать сводную таблицу; при массиве `jobs` — список ссылок на `/research/?job_id=...` вместо одной.
- [ ] **Step 6: run tests, expect OK**
- [ ] **Step 7: commit**
  `git commit -m "feat(studio): проверка и walk-forward по всем парам"`

---

### Task 3: Studio — вывести скрытые параметры в форму

**Files:**
- Modify: `apps/strategies/studio.py:209-278` (`_sanitize_core`)
- Modify: `templates/strategies_studio.html:127-145,219-270`
- Test: `apps/strategies/tests_studio.py` (modify)

**Interfaces:**
- Consumes: `rsi`, `wavetrend`, `bollinger` из `cfg['rules']`.
- Produces: `rsi.period`, `wavetrend.n1/n2`, `bollinger.std_mult` — читаются формой и санитизатором.

- [ ] **Step 1: failing test — defaults**
  `_sanitize_strategy({'name':'x','rules':{}})` → `rules['rsi']['period']==14`, `wavetrend.n1==10`, `n2==21`, `bollinger.std_mult==2.0`.
- [ ] **Step 2: failing test — clamp**
  Передать `rsi.period=999`, `std_mult=99` → 50 и 5.0 соответственно; невать `period=0` → минимум.
- [ ] **Step 3: run tests, expect FAIL**
- [ ] **Step 4: implement sanitizer**
  Добавить санитизацию трёх полей в `_sanitize_core` с теми же диапазонами, что уже использует `_precompute_series`.
- [ ] **Step 5: implement template**
  Поля ввода для RSI period, WT n1/n2, Bollinger σ в `loadForm()`/`readForm()`.
- [ ] **Step 6: run tests, expect OK**
- [ ] **Step 7: commit**
  `git commit -m "feat(studio): параметры RSI/WaveTrend/Bollinger в форме"`

---

### Task 4: Studio — новые блоки правил

**Files:**
- Modify: `apps/strategies/studio.py:16-25,209-278,280-387,694-...`
- Modify: `templates/strategies_studio.html:112-150,219-270`
- Test: `apps/strategies/tests_studio_rules.py` (create)

**Interfaces:**
- Consumes: `_ema`, `_rsi`, `_atr`, `_adx`, `_bollinger` из `apps.strategies.backtest`; `Bar` с `volume`; исторические `FundingPoint`/`DerivativesMetric`, helpers `BacktestEngine._funding_index`, `_oi_change_24h_pct`.
- Produces: ключи правил `adx_filter`, `atr_volatility`, `ema_cross`, `macd`, `stochastic`, `volume_spike`, `funding_oi`, каждый `{enabled: bool, ...params}`; голоса добавляются в `details`.

- [ ] **Step 1: failing test — backward compatibility**
  `_sanitize_strategy( ExistingConfig )` → все 7 новых ключей присутствуют с `enabled=False` и валидными дефолтами.
- [ ] **Step 2: failing test — votes**
  Для синтетического трендового набора баров `_score_bar` с `adx_filter.enabled=True, min_strength=20` даёт `LONG`/`SHORT` vote; с `min_strength=95` голоса нет.
- [ ] **Step 3: failing test — no funding data**
  При отсутствии FundingPoint блок `funding_oi` не даёт голоса и не бросает исключения.
- [ ] **Step 4: run tests, expect FAIL**
- [ ] **Step 5: implement indicators**
  Добавить `_macd`, `_stochastic`, `_volume_sma` (при необходимости) в `apps/strategies/studio.py`, переиспользовав `_ema`, `_atr`, `_adx`, `_sma`. Расчёт — только для включённых блоков.
- [ ] **Step 6: implement series and votes**
  `_precompute_series`: добавить серии новых блоков (для funding/OI — historical series без lookahead, как в `BacktestEngine`). `_score_bar`: добавить голосование по каждому включённому блоку; при отсутствии данных голос не добавлять.
- [ ] **Step 7: implement UI**
  Добавить 7 блоков с чекбоксами и полями параметров; подключить к `loadForm`/`readForm`.
- [ ] **Step 8: run full decision+strategies tests, expect OK**
- [ ] **Step 9: commit**
  `git commit -m "feat(studio): блоки ADX/ATR/EMA-cross/MACD/Stochastic/Volume/Funding-OI"`

---

### Task 5: живых проверка и финальная верификация

- [ ] **Step 1:** перезапустить `runserver` (шаблоны Django кэшируются даже при `--noreload`).
- [ ] **Step 2:** открыть `/research/?account_id=1`, проверить пояснение, опции и пакетную очередь через UI/Orca.
- [ ] **Step 3:** открыть `/strategies/?account_id=1`, проверить сводную таблицу и список задач.
- [ ] **Step 4:** `.venv\Scripts\python.exe manage.py test apps.execution apps.strategies` — строка `OK`.
- [ ] **Step 5:** `git status --short` — в коммите только файлы задач, мусорные docs не трогать без разрешения.
