# Nautilus Trade-Ready Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Сделать состояние каждой из 16 исторических пар явно проверяемым и допустить к PAPER-торговле только пары с полной и свежей историей, не создавая новых таблиц.

**Architecture:** Читаемый `TradeReadinessService` вычисляет статус из уже существующих таблиц `Candle`, `FundingHistory`, `OpenInterestHistory`; отдельная команда проверки и команда promote работают через этот сервис. Новых моделей и миграций нет: `strategies/0007` уже применена в БД и должна быть только зафиксирована в git.

**Tech Stack:** Python 3.13, Django 6.1.2, SQLite WAL, CCXT, unittest/mock, `django.test`.

**Spec:** `docs/superpowers/specs/2026-11-26-nautilus-trade-ready-design.md`

## Global Constraints

- Python 3.13, Django 6.1.2, SQLite WAL; стартовый набор — 244 теста.
- Таблицы `market_data_candle`, `market_data_fundinghistory`,
  `market_data_openinteresthistory`, `market_data_derivativesmetric`,
  `strategies_strategyparams`, `exchanges_tradingpair`,
  `exchanges_exchangeaccount` не меняются.
- Новых моделей и миграций не создаётся; миграция
  `strategies/0007_strategyparams_min_oi_change_24h_pct` уже применена в БД.
- `StrategyParams.min_oi_change_24h_pct` по умолчанию `0.0`; порог одинаков
  для LONG и SHORT.
- Research-аккаунт `Research BINANCE_VISION` не участвует в исполнении.
- `allow_live_trading`, `LIVE_TRADING_CONFIRM=YES` и `ResearchGate` не меняются.
- Пороги готовности: 5000 свечей `1h`, последняя свеча ≤ 48 ч, 15 funding-точек
  за 7 дней, последний funding ≤ 72 ч, OI ≤ 24 ч только при включённом фильтре.
- Символ пары: ровно один `/`, без суффикса `-...`; пример валидного —
  `BTC/USDT:USDT`, невалидного — `HBAR/UST/USDT:USDT`, `BTC/USDT:USDT-261127`.
- Все проверки на русском, без иероглифов и emoji.

## Review Focus

1. Пустая пара (CSPR, XDC) не должна считаться готовой и не может быть
   переведена в торговлю → Task 1 тест `test_empty_pair_is_not_ready`,
   Task 4 тест `test_promote_rejects_empty_pair`.
2. Устаревшая история (31.10 при текущем 26.11) не должна давать готовность
   и сигналы → Task 1 тест `test_stale_pair_is_not_ready`,
   Task 3 тест `test_scan_skips_stale_pair`.
3. Research-аккаунт не должен становиться торговым ни через promote, ни через
   API → Task 4 тест `test_promote_rejects_research_account`.
4. Бракованный символ не должен попадать в Studio/Advisor/Signals →
   Task 6 тест `test_canonical_symbol_filter`.
5. Включённый OI-фильтр без свежего OI (VET) блокирует готовность →
   Task 1 тест `test_oi_filter_requires_recent_oi`.

---

## Precondition (before Task 1)

Незакоммиченные файлы другого агента должны быть зафиксированы одним коммитом:
`apps/decision/historical_stats.py`, `apps/market_data/historical_importer.py`,
`apps/market_data/management/commands/import_history.py`,
`apps/strategies/migrations/0007_strategyparams_min_oi_change_24h_pct.py`,
`apps/strategies/tests_historical_enrichment.py` и изменения в
`apps/decision/advisor.py`, `apps/decision/services.py`, `apps/strategies/backtest.py`,
`apps/strategies/models.py`, `apps/strategies/services.py`.

Проверка: `git status --porcelain` пуст; `manage.py test` — 244 OK.

---

### Task 1: TradeReadinessService

**Files:**
- Create: `apps/execution/trade_readiness.py`
- Create: `apps/execution/tests_trade_readiness.py`

**Interfaces:**
- Consumes: `Candle`, `FundingHistory`, `OpenInterestHistory`, `TradingPair`
- Produces: `TradeReadinessService.evaluate(pair, now=None) -> dict`;
  `TradeReadinessService.ready_pair_ids(pairs, now=None) -> set[int]`;
  `TradeReadinessService.is_tradeable_symbol(symbol) -> bool`;
  ключи словаря результата: `pair_id, symbol, ready, reasons, candles,
  last_candle, funding_7d, last_funding, oi_points, last_oi`.

- [ ] **Step 1: Write the failing tests**

```python
def test_empty_pair_is_not_ready(self):
    result = TradeReadinessService.evaluate(self.empty_pair)
    self.assertFalse(result['ready'])
    self.assertTrue(any('свечей' in r for r in result['reasons']))

def test_stale_pair_is_not_ready(self):
    result = TradeReadinessService.evaluate(self.stale_pair, now=self.NOW)
    self.assertFalse(result['ready'])
    self.assertTrue(any('48' in r for r in result['reasons']))

def test_oi_filter_requires_recent_oi(self):
    result = TradeReadinessService.evaluate(self.fresh_pair, now=self.NOW,
                                            require_oi=True)
    self.assertFalse(result['ready'])
    self.assertTrue(any('OI' in r for r in result['reasons']))

def test_valid_pair_is_ready(self):
    result = TradeReadinessService.evaluate(self.fresh_pair, now=self.NOW)
    self.assertTrue(result['ready'], result['reasons'])
```

Fixture в том же файле: `NOW = timezone.now().replace(minute=0, second=0, microsecond=0)`;
`_make_pair(symbol, candles, funding, oi)` создаёт `ExchangeAccount`,
`TradingPair`, пачки `Candle(pair, '1h', timestamp, open=100, high=101,
low=99, close=100, volume=10)`, `FundingHistory(rate=0.0001, interval_hours=8)`
и `OpenInterestHistory(open_interest_usd=1_000_000)`. `fresh_pair` — 5000 свечей
с шагом 1 ч до `NOW - 1h`, 21 funding за 7 дней, OI за 12 ч; `stale_pair` —
те же данные, сдвинутые на 30 дней назад; `empty_pair` — без строк.

- [ ] **Step 2: Run tests to verify they fail**

Run: `python manage.py test apps.execution.tests_trade_readiness -v 2`
Expected: FAIL with `ModuleNotFoundError: apps.execution.trade_readiness`

- [ ] **Step 3: Implement `TradeReadinessService` in `apps/execution/trade_readiness.py`**

Класс с тремя classmethod из Interfaces. Пороги — из Global Constraints буквально.
`ready_pair_ids` возвращает id пар из переданного queryset/list, у которых
`evaluate(...)['ready'] is True`. `is_tradeable_symbol` проверяет ровно один `/`
и отсутствие `-` в символе. Причины отказа — русские строки, содержащие
числа из порогов (48, 72, 15, 5000, 24).

- [ ] **Step 4: Run tests to verify they pass**

Run: `python manage.py test apps.execution.tests_trade_readiness -v 1`
Expected: OK, 4 tests

- [ ] **Step 5: Commit**

`git commit -m "feat: add trade readiness service"`

### Task 2: CLI-отчёт готовности

**Files:**
- Create: `apps/execution/management/commands/trade_readiness.py`
- Modify: `apps/execution/tests_trade_readiness.py`

**Interfaces:**
- Consumes: `TradeReadinessService.evaluate` из Task 1
- Produces: `manage.py trade_readiness [--account-id N]`, вывод таблицы и
  exit code 1, если есть хоть одна неготовная активная пара торгового аккаунта

- [ ] **Step 1: Write the failing test**

```python
def test_command_reports_all_research_pairs_and_fails_on_gaps(self):
    out = StringIO()
    with self.assertRaises(SystemExit) as ctx:
        call_command('trade_readiness', stdout=out)
    self.assertEqual(ctx.exception.code, 1)
    self.assertIn('CSPR/USDT:USDT', out.getvalue())
    self.assertIn('не готов', out.getvalue())
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python manage.py test apps.execution.tests_trade_readiness -v 2`
Expected: FAIL with `CommandError: Unknown command: 'trade_readiness'`

- [ ] **Step 3: Implement the command**

Команда перебирает пары всех активных аккаунтов, вызывает `evaluate`, печатает
`символ | готов/не готов | причины`, завершается `sys.exit(1)` при любой
неготовой паре; research-аккаунт помечается как `research-only` и не влияет на
exit code. Флаг `--account-id` ограничивает выборку.

- [ ] **Step 4: Run test to verify it passes**

Run: `python manage.py test apps.execution.tests_trade_readiness -v 1`
Expected: OK

- [ ] **Step 5: Commit**

`git commit -m "feat: add trade readiness report command"`

### Task 3: Signals и scan не используют неготовые пары

**Files:**
- Modify: `apps/market_data/tasks.py:113-120`
- Modify: `apps/execution/terminal_api.py:708-773` (`_scan_pairs`)
- Modify: `apps/execution/tests_trade_readiness.py`

**Interfaces:**
- Consumes: `TradeReadinessService.ready_pair_ids(pairs, now=None)` из Task 1
- Produces: `run_market_data_scheduler` и `_scan_pairs` получают отфильтрованный
  queryset готовых пар

- [ ] **Step 1: Write the failing test**

```python
def test_scan_skips_stale_pair(self):
    ready_ids = TradeReadinessService.ready_pair_ids([self.stale_pair, self.fresh_pair])
    self.assertEqual(ready_ids, {self.fresh_pair.id})

def test_scheduler_uses_ready_pair_ids(self):
    with patch('apps.market_data.tasks.TradeReadinessService.ready_pair_ids',
               return_value={self.fresh_pair.id}) as ready:
        run_market_data_scheduler()
    ready.assert_called_once()
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `python manage.py test apps.execution.tests_trade_readiness -v 2`
Expected: FAIL, `ready_pair_ids` не вызывает фильтрацию в планировщике

- [ ] **Step 3: Implement the filter**

В `run_market_data_scheduler` заменить `TradingPair.objects.filter(
exchange=acc, is_active=True)` на результат `ready_pair_ids` для этого же
набора. В `_scan_pairs` применить тот же helper к списку пар. Вызовы должны
быть один раз на цикл, не на пару.

- [ ] **Step 4: Run tests to verify they pass**

Run: `python manage.py test apps.execution.tests_trade_readiness apps.market_data -v 1`
Expected: OK

- [ ] **Step 5: Commit**

`git commit -m "fix: exclude not-ready pairs from signals and scans"`

### Task 4: Promote research-пары в PAPER

**Files:**
- Create: `apps/execution/management/commands/promote_research_pair.py`
- Modify: `apps/execution/tests_trade_readiness.py`

**Interfaces:**
- Consumes: `TradeReadinessService.evaluate` и `is_tradeable_symbol` из Task 1
- Produces: `manage.py promote_research_pair --symbol SYM --account-id ID`,
  создаёт/активирует `TradingPair` в целевом аккаунте; отказывает research-аккаунту

- [ ] **Step 1: Write the failing tests**

```python
def test_promote_rejects_empty_pair(self):
    with self.assertRaises(CommandError) as ctx:
        call_command('promote_research_pair', symbol=self.empty_pair.symbol,
                     account_id=self.paper_account.id)
    self.assertIn('свечей', str(ctx.exception))

def test_promote_rejects_research_account(self):
    with self.assertRaises(CommandError) as ctx:
        call_command('promote_research_pair', symbol=self.fresh_pair.symbol,
                     account_id=self.research_account.id)
    self.assertIn('research', str(ctx.exception).lower())

def test_promote_creates_active_paper_pair(self):
    call_command('promote_research_pair', symbol=self.fresh_pair.symbol,
                 account_id=self.paper_account.id)
    pair = TradingPair.objects.get(exchange=self.paper_account,
                                   symbol=self.fresh_pair.symbol)
    self.assertTrue(pair.is_active)
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `python manage.py test apps.execution.tests_trade_readiness -v 2`
Expected: FAIL with `Unknown command: 'promote_research_pair'`

- [ ] **Step 3: Implement the command**

Команда ищет исходную пару по `symbol`, проверяет `is_tradeable_symbol`,
проверяет, что целевой аккаунт не research (имя не содержит `RESEARCH` и
`exchange_id` не из набора research), вызывает `evaluate`; при
`ready=False` бросает `CommandError` с первыми причинами. При успехе
`get_or_create` пары в целевом аккаунте и `is_active=True`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `python manage.py test apps.execution.tests_trade_readiness -v 1`
Expected: OK, 3 new tests

- [ ] **Step 5: Commit**

`git commit -m "feat: add explicit research pair promotion"`

### Task 5: UI показывает готовность и причины

**Files:**
- Modify: `apps/execution/views.py:46-75`, `587-605`
- Modify: `templates/dashboard.html`
- Modify: `templates/research.html`
- Modify: `apps/execution/tests_trade_readiness.py`

**Interfaces:**
- Consumes: `TradeReadinessService.evaluate` из Task 1
- Produces: контекст `readiness_by_pair: dict[int, dict]` в `dashboard_view` и
  `research_view`; в HTML — бейдж «готов/не готов» и строки причин

- [ ] **Step 1: Write the failing test**

```python
def test_dashboard_shows_readiness_reason(self):
    self.client.force_login(self.user)
    html = self.client.get('/overview/').content.decode('utf-8', 'replace')
    self.assertIn('не готов', html)
    self.assertIn('CSPR/USDT:USDT', html)
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python manage.py test apps.execution.tests_trade_readiness -v 2`
Expected: FAIL, причин в HTML нет

- [ ] **Step 3: Implement context and markup**

В обоих view посчитать `readiness_by_pair` через `evaluate` для пар аккаунта.
В шаблонах рядом со списком пар показывать бейдж и первые две причины;
research-пары помечать `research-only`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `python manage.py test apps.execution.tests_trade_readiness apps.execution.tests_mvp -v 1`
Expected: OK

- [ ] **Step 5: Commit**

`git commit -m "feat: show trade readiness in dashboard and research"`

### Task 6: Канонический фильтр символа

**Files:**
- Modify: `apps/execution/mvp_views.py:412-420`, `462-475`, `492-500`
- Modify: `apps/strategies/gate.py` (только чтение `pair.symbol`, вычисление
  статуса для невалидного символа)
- Modify: `apps/execution/tests_trade_readiness.py`

**Interfaces:**
- Consumes: `TradeReadinessService.is_tradeable_symbol` из Task 1
- Produces: единая проверка символа во всех трёх view вместо трёх копий
  `'-' not in symbol and symbol.count('/') == 1`

- [ ] **Step 1: Write the failing test**

```python
def test_canonical_symbol_filter(self):
    self.assertTrue(TradeReadinessService.is_tradeable_symbol('BTC/USDT:USDT'))
    self.assertFalse(TradeReadinessService.is_tradeable_symbol('HBAR/UST/USDT:USDT'))
    self.assertFalse(TradeReadinessService.is_tradeable_symbol('BTC/USDT:USDT-261127'))
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `python manage.py test apps.execution.tests_trade_readiness -v 2`
Expected: FAIL on malformed symbols

- [ ] **Step 3: Replace local heuristics**

Импортировать helper в `mvp_views.py` и заменить три локальных списка
`clean_ids` на `filter`-вызов по helper от `symbol`. `ResearchGate.status_for_pair`
для невалидного символа возвращает `allowed=False` с причиной «некорректный
символ», не выбрасывая исключение.

- [ ] **Step 4: Run tests to verify they pass**

Run: `python manage.py test apps.execution apps.strategies -v 1`
Expected: OK

- [ ] **Step 5: Commit**

`git commit -m "refactor: use canonical symbol filter"`

### Task 7: Кэш исторической статистики Советника

**Files:**
- Modify: `apps/decision/historical_stats.py:87-95`
- Modify: `apps/decision/tests_advisor.py`
- Create: `apps/decision/tests_historical_stats.py`

**Interfaces:**
- Consumes: `HistoricalStatsService.compute_setup_base_rates(symbol_or_pair,
  action, funding_rate_pct=None, oi_change_24h_pct=None, timeframe='1h',
  horizon_hours=24) -> dict`
- Produces: тот же сигнал с добавлением `cache_key` и стабильным результатом
  при повторном вызове в один день; кэш в памяти процесса, ключ
  `(pair_id, timeframe, action, funding_bucket, oi_bucket, дата)`

- [ ] **Step 1: Write the failing test**

```python
def test_repeated_computation_uses_cache(self):
    with self.assertNumQueries(20):
        first = HistoricalStatsService.compute_setup_base_rates(self.pair, 'LONG')
    with self.assertNumQueries(0):
        second = HistoricalStatsService.compute_setup_base_rates(self.pair, 'LONG')
    self.assertEqual(first['summary_line'], second['summary_line'])
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `python manage.py test apps.decision.tests_historical_stats -v 2`
Expected: FAIL, второй вызов делает запросы

- [ ] **Step 3: Implement cache**

Добавить module-level `dict` с ключом из Interfaces, очищать записи старше
текущего дня по префиксу даты. Не кэшировать `available=False`, чтобы
появление данных сразу изменило ответ.

- [ ] **Step 4: Run tests to verify they pass**

Run: `python manage.py test apps.decision -v 1`
Expected: OK

- [ ] **Step 5: Commit**

`git commit -m "perf: cache historical setup base rates"`

### Task 8: Финальная верификация и документы

**Files:**
- Modify: `docs/README.md`
- Modify: `docs/FUNCTIONAL_AUDIT.md`
- Modify: `docs/OPERATIONS_RUNBOOK.md`

**Interfaces:**
- Consumes: Task 1–7
- Produces: задокументированные команды `trade_readiness` и
  `promote_research_pair`, пороги готовности и правило research-only

- [ ] **Step 1: Run verification**

Run:
`python manage.py check`
`python manage.py makemigrations --check --dry-run`
`python manage.py test`
Expected: 0 issues, `No changes detected`, OK

- [ ] **Step 2: Run the new commands against the 16-coin database**

Run: `python manage.py trade_readiness`
Expected: exit 1; CSPR/XDC без данных; VET без OI; две команды с историей
до 26.11 отмечены готовыми; остальные — с причиной устаревания

- [ ] **Step 3: Update documents**

В README добавить раздел «Готовность к торговле», в Runbook — команды и
правило promote, в FUNCTIONAL_AUDIT — результат прогона на 16 парах.

- [ ] **Step 4: Commit**

`git commit -m "docs: record trade readiness workflow"`

## Self-Review

- [x] Покрытие spec: контекст и цели — Tasks 1–8; алгоритм готовности — Task 1;
      CLI — Task 2; signals — Task 3; promote — Task 4; UI — Task 5;
      символы — Task 6; кэш — Task 7; документы — Task 8.
- [x] Review Focus: пустые пары — Task 1/4; устаревшие — Task 1/3;
      research-аккаунт — Task 4; бракованный символ — Task 6; OI — Task 1.
- [x] Типы и имена согласованы: `evaluate`, `ready_pair_ids`,
      `is_tradeable_symbol`, `cache_key`, `readiness_by_pair`.
- [x] Новых миграций и таблиц нет; precondition фиксирует наследие другого агента.
- [x] План не содержит TBD; неопределённости вынесены в compromise-разделы spec.
