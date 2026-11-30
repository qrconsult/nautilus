# Пакетный сбор данных и отбор пар по ликвидности — план реализации

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Сократить цикл планировщика с ~36 минут до десятков секунд: один пакетный запрос за рынком вместо трёх запросов на пару, отбор пар по обороту за 24 часа, свечи в потоках с записью в базу только из главного потока.

**Architecture:** Три уровня. `CryptoCollector` получает метод `fetch_market_snapshot()`, возвращающий цену, оборот, фандинг и открытый интерес по всем инструментам одним запросом; `fetch_and_save_derivatives()` принимает готовую строку снимка и не ходит в сеть; сбор свечей разделён на сетевую часть (`fetch_ohlcv_rows`) и запись (`save_candles`). Планировщик перестраивается на четыре фазы: снимок и отбор пар, метрики, свечи в потоках, оценка стратегии. Пишет в SQLite только главный поток.

**Tech Stack:** Django 5, CCXT (Bybit `/v5/market/tickers`), `concurrent.futures.ThreadPoolExecutor`, SQLite.

**Spec:** `docs/superpowers/specs/2026-11-30-batch-collector-design.md`

## Global Constraints

- Рабочий контур — worktree `archive-truth`, ветка `fix/archive-truth`. Основная папка `D:\qrconsult_backup\nautilus` не трогается.
- Запись в SQLite только из главного потока. Потоки делают исключительно сетевые запросы.
- Потолок одновременных запросов к бирже — 10 (`MAX_CANDLE_WORKERS = 10`).
- Настройка `max_pairs_by_liquidity`: по умолчанию `150`, значение `0` означает «без ограничения».
- При недоступности пакетного эндпоинта сбор продолжается прежним путём по одной паре; цикл не падает.
- Все пользовательские тексты на русском, без иероглифов и emoji.
- Риск 1 % на сделку, правила стратегии и walk-forward не меняются.
- Запуск скриптов: `$env:PYTHONPATH="<worktree>"; .venv\Scripts\python.exe <script>`; для рабочей базы `$env:DATABASE_PATH="D:/qrconsult_backup/nautilus/db.sqlite3"`.

## Review Focus

- **Пустой снимок рынка** (биржа недоступна или эндпоинт изменился). Ожидание: цикл работает по всем парам прежним путём, а не отбирает «первые 150» по нулевому обороту.
- **Пара есть в базе, но отсутствует в снимке** (делистинг, призрак). Ожидание: пара не попадает в цикл, факт записан в лог, остальные пары не страдают.
- **Исключение внутри потока при загрузке свечей.** Ожидание: одна пара пропускается, остальные догружаются, цикл завершается.
- **`max_pairs_by_liquidity = 0`.** Ожидание: обход всех пар, как до изменения.
- **Поток пытается писать в базу.** Ожидание: этого не происходит ни при каких условиях — иначе вернётся `database is locked`.

---

### Task 1: Пакетный снимок рынка

**Files:**
- Modify: `apps/market_data/services.py` (новый метод в `CryptoCollector`, после `fetch_spot_price`, около строки 85)
- Test: `apps/market_data/tests.py` (новый класс в конце файла)

**Interfaces:**
- Consumes: `self.exchange` (клиент CCXT), `self.exchange_id`
- Produces: `CryptoCollector.fetch_market_snapshot(self) -> dict[str, dict]`

  Ключ — унифицированный символ CCXT (`BTC/USDT:USDT`). Значение — словарь:

  ```python
  {
      'price': Decimal,              # последняя цена
      'turnover_24h': Decimal,       # оборот за 24 часа в USDT
      'funding_rate': Decimal | None,
      'open_interest': Decimal | None,
      'open_interest_usd': Decimal | None,
  }
  ```

  При любой ошибке возвращает `{}` (не бросает исключение).

- [ ] **Step 1: Write the failing test**

```python
class MarketSnapshotTests(TestCase):
    """Один запрос отдаёт цену, оборот, фандинг и OI по всему рынку."""

    def _collector(self):
        with patch('apps.market_data.services.ccxt') as ccxt_mock:
            client = MagicMock()
            client.markets = {
                'BTC/USDT:USDT': {'id': 'BTCUSDT', 'linear': True, 'swap': True},
                'ETH/USDT:USDT': {'id': 'ETHUSDT', 'linear': True, 'swap': True},
            }
            client.load_markets.return_value = client.markets
            ccxt_mock.bybit.return_value = client
            collector = CryptoCollector('bybit')
        return collector, client

    def test_snapshot_maps_raw_symbols_to_unified(self):
        collector, client = self._collector()
        client.publicGetV5MarketTickers.return_value = {'result': {'list': [
            {'symbol': 'BTCUSDT', 'lastPrice': '50000', 'turnover24h': '1000000000',
             'fundingRate': '0.0001', 'openInterest': '1200', 'openInterestValue': '60000000'},
            {'symbol': 'ETHUSDT', 'lastPrice': '3000', 'turnover24h': '500000000',
             'fundingRate': '0.0002', 'openInterest': '900', 'openInterestValue': '2700000'},
        ]}}

        snap = collector.fetch_market_snapshot()

        self.assertEqual(set(snap), {'BTC/USDT:USDT', 'ETH/USDT:USDT'})
        btc = snap['BTC/USDT:USDT']
        self.assertEqual(btc['price'], Decimal('50000'))
        self.assertEqual(btc['turnover_24h'], Decimal('1000000000'))
        self.assertEqual(btc['funding_rate'], Decimal('0.0001'))
        self.assertEqual(btc['open_interest_usd'], Decimal('60000000'))

    def test_snapshot_returns_empty_dict_on_error(self):
        collector, client = self._collector()
        client.publicGetV5MarketTickers.side_effect = RuntimeError('сеть недоступна')

        self.assertEqual(collector.fetch_market_snapshot(), {})
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python manage.py test apps.market_data.tests.MarketSnapshotTests -v 2`
Expected: FAIL с `AttributeError: 'CryptoCollector' object has no attribute 'fetch_market_snapshot'`

- [ ] **Step 3: Implement `fetch_market_snapshot` in `apps/market_data/services.py`**

Порядок внутри метода:

1. `ex = self.exchange`; получить каталог: `markets = ex.markets or ex.load_markets()`.
2. Построить обратный указатель `{market['id']: unified_symbol}` по `markets`, пропуская записи без `id`.
3. Если у клиента есть `publicGetV5MarketTickers` — вызвать
   `ex.publicGetV5MarketTickers({'category': 'linear'})`, взять
   `response['result']['list']` и заполнить все пять полей. Пустые строки и
   `None` в числах трактовать как отсутствие значения (`None`), а не как ноль.
4. Иначе, если есть `ex.fetch_tickers` — вызвать его и заполнить только
   `price` и `turnover_24h` из `last` и `quoteVolume`; остальные три поля `None`.
5. Иначе вернуть `{}`.
6. Любое исключение — `logger.warning` с текстом
   `"Снимок рынка недоступен для {exchange_id}: {e}"` и возврат `{}`.

Числа приводить через `Decimal(str(value))` с проверкой на `None` и пустую строку.

- [ ] **Step 4: Run test to verify it passes**

Run: `python manage.py test apps.market_data.tests.MarketSnapshotTests -v 2`
Expected: OK, 2 теста

- [ ] **Step 5: Commit**

```bash
git add apps/market_data/services.py apps/market_data/tests.py
git commit -m "feat(collector): один запрос за ценой, оборотом, фандингом и OI по всему рынку"
```

---

### Task 2: Метрики из готового снимка без сетевых запросов

**Files:**
- Modify: `apps/market_data/services.py:198-296` (`fetch_and_save_derivatives`)
- Test: `apps/market_data/tests.py`

**Interfaces:**
- Consumes: `CryptoCollector.fetch_market_snapshot()` из Task 1 — одна строка снимка как `snapshot_row`
- Produces: `CryptoCollector.fetch_and_save_derivatives(self, symbol: str, account: ExchangeAccount = None, snapshot_row: dict | None = None) -> DerivativesMetric`

  При `snapshot_row` не выполняются `fetch_funding_rate`, `fetch_ticker` и
  `fetch_open_interest`. Запись `DerivativesMetric` и дозагрузка истории
  фандинга остаются прежними. Спот-цена для BTC/ETH по-прежнему запрашивается.

- [ ] **Step 1: Write the failing test**

```python
class DerivativesFromSnapshotTests(TestCase):
    """Со снимком рынка метрика пишется без единого запроса по паре."""

    def setUp(self):
        self.user = User.objects.create_user(username='snap-user', password='pw')
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='Snap', exchange_id='bybit',
            balance_usdt=Decimal('1000'), is_testnet=True,
        )

    def test_snapshot_row_skips_per_pair_requests(self):
        with patch('apps.market_data.services.ccxt') as ccxt_mock:
            client = MagicMock()
            client.markets = {'BTC/USDT:USDT': {'id': 'BTCUSDT'}}
            client.load_markets.return_value = client.markets
            ccxt_mock.bybit.return_value = client
            collector = CryptoCollector('bybit')

        row = {
            'price': Decimal('50000'),
            'turnover_24h': Decimal('1000000000'),
            'funding_rate': Decimal('0.0001'),
            'open_interest': Decimal('1200'),
            'open_interest_usd': Decimal('60000000'),
        }
        metric = collector.fetch_and_save_derivatives(
            'BTC/USDT:USDT', self.account, snapshot_row=row,
        )

        client.fetch_funding_rate.assert_not_called()
        client.fetch_ticker.assert_not_called()
        client.fetch_open_interest.assert_not_called()
        self.assertEqual(metric.mark_price, Decimal('50000'))
        self.assertEqual(metric.funding_rate, Decimal('0.0001'))
        self.assertEqual(metric.open_interest_usd, Decimal('60000000'))

    def test_without_snapshot_row_keeps_network_path(self):
        with patch('apps.market_data.services.ccxt') as ccxt_mock:
            client = MagicMock()
            client.markets = {'BTC/USDT:USDT': {'id': 'BTCUSDT'}}
            client.load_markets.return_value = client.markets
            client.fetch_funding_rate.return_value = {
                'fundingRate': 0.0003, 'markPrice': 49000,
            }
            client.fetch_open_interest.return_value = {
                'openInterestAmount': 100, 'openInterestValue': 4900000,
            }
            ccxt_mock.bybit.return_value = client
            collector = CryptoCollector('bybit')

        metric = collector.fetch_and_save_derivatives('BTC/USDT:USDT', self.account)

        client.fetch_funding_rate.assert_called_once()
        self.assertEqual(metric.mark_price, Decimal('49000'))
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python manage.py test apps.market_data.tests.DerivativesFromSnapshotTests -v 2`
Expected: FAIL — `fetch_funding_rate` вызывается, `assert_not_called` не проходит

- [ ] **Step 3: Add the `snapshot_row` parameter**

Сигнатура: `def fetch_and_save_derivatives(self, symbol, account=None, snapshot_row=None)`.

Если `snapshot_row` передан, заменить блоки 1, 2 и 3 (фандинг, тикер,
открытый интерес) присваиванием значений из строки:

```python
funding_rate = snapshot_row.get('funding_rate') or Decimal('0.0')
mark_price = snapshot_row.get('price') or Decimal('0.0')
open_interest = snapshot_row.get('open_interest') or Decimal('0.0')
open_interest_usd = snapshot_row.get('open_interest_usd') or Decimal('0.0')
```

Блок 2b (спот-цена для BTC/ETH) и создание `DerivativesMetric` с
дозагрузкой фандинга не меняются.

- [ ] **Step 4: Run tests**

Run: `python manage.py test apps.market_data.tests.DerivativesFromSnapshotTests apps.market_data.tests.CollectorPublicFallbackAndBackfillTests -v 2`
Expected: OK

- [ ] **Step 5: Commit**

```bash
git add apps/market_data/services.py apps/market_data/tests.py
git commit -m "feat(collector): метрики пишутся из снимка рынка без запросов по каждой паре"
```

---

### Task 3: Разделить сбор свечей на сеть и запись

**Files:**
- Modify: `apps/market_data/services.py:722-797`
- Test: `apps/market_data/tests.py`

**Interfaces:**
- Consumes: клиент CCXT, модель `Candle`
- Produces:
  - `CryptoCollector.fetch_ohlcv_rows(self, symbol: str, timeframe: str, limit: int) -> list[dict]` — только сеть; каждый элемент `{'timestamp': datetime, 'open': Decimal, 'high': Decimal, 'low': Decimal, 'close': Decimal, 'volume': Decimal}`; при ошибке `[]`
  - `CryptoCollector.save_candles(self, pair: TradingPair, timeframe: str, rows: list[dict]) -> int` — только база; возвращает число созданных и обновлённых
  - `fetch_and_save_candles` сохраняет прежнюю сигнатуру и поведение, собираясь из двух новых методов

- [ ] **Step 1: Write the failing test**

```python
class CandleFetchSplitTests(TestCase):
    """Сеть и запись разделены: поток не трогает базу."""

    def setUp(self):
        self.user = User.objects.create_user(username='candle-user', password='pw')
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='Candles', exchange_id='bybit',
            balance_usdt=Decimal('1000'), is_testnet=True,
        )
        self.pair = TradingPair.objects.create(
            exchange=self.account, symbol='BTC/USDT:USDT',
            base_asset='BTC', quote_asset='USDT', is_active=True,
        )

    def test_fetch_ohlcv_rows_does_not_touch_database(self):
        with patch('apps.market_data.services.ccxt') as ccxt_mock:
            client = MagicMock()
            client.markets = {'BTC/USDT:USDT': {'id': 'BTCUSDT'}}
            client.load_markets.return_value = client.markets
            client.fetch_ohlcv.return_value = [
                [1700000000000, 1, 2, 0.5, 1.5, 100],
            ]
            ccxt_mock.bybit.return_value = client
            collector = CryptoCollector('bybit')

        rows = collector.fetch_ohlcv_rows('BTC/USDT:USDT', '1h', 300)

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['close'], Decimal('1.5'))
        self.assertEqual(Candle.objects.filter(pair=self.pair).count(), 0)

    def test_save_candles_writes_and_is_idempotent(self):
        with patch('apps.market_data.services.ccxt') as ccxt_mock:
            ccxt_mock.bybit.return_value = MagicMock()
            collector = CryptoCollector('bybit')

        rows = [{
            'timestamp': datetime(2026, 1, 1, tzinfo=dt_timezone.utc),
            'open': Decimal('1'), 'high': Decimal('2'),
            'low': Decimal('0.5'), 'close': Decimal('1.5'), 'volume': Decimal('100'),
        }]

        self.assertEqual(collector.save_candles(self.pair, '1h', rows), 1)
        self.assertEqual(Candle.objects.filter(pair=self.pair).count(), 1)
        self.assertEqual(collector.save_candles(self.pair, '1h', rows), 0)
        self.assertEqual(Candle.objects.filter(pair=self.pair).count(), 1)
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python manage.py test apps.market_data.tests.CandleFetchSplitTests -v 2`
Expected: FAIL — `AttributeError: 'CryptoCollector' object has no attribute 'fetch_ohlcv_rows'`

- [ ] **Step 3: Implement the split**

`fetch_ohlcv_rows` — тело прежнего сетевого куска: `ex_client, _ =
self._public_exchange_for(symbol)`, проверка каталога (если пары нет в
каталоге — `logger.warning` и `[]`), `fetch_ohlcv`, преобразование в список
словарей. Блоки работы с `Candle`, `TradingPair` и `transaction.atomic`
из этого метода убираются.

`save_candles` — тело прежнего блока записи: выбор существующих свечей,
`bulk_create` и `bulk_update` в одной `transaction.atomic()`.

`fetch_and_save_candles` становится композицией: получить пару
(`get_or_create`, как сейчас), вызвать `fetch_ohlcv_rows`, затем
`save_candles`.

- [ ] **Step 4: Run tests**

Run: `python manage.py test apps.market_data -v 1`
Expected: OK (skipped=1)

- [ ] **Step 5: Commit**

```bash
git add apps/market_data/services.py apps/market_data/tests.py
git commit -m "refactor(collector): сбор свечей разделён на сетевую часть и запись в базу"
```

---

### Task 4: Настройка отбора пар по ликвидности

**Files:**
- Modify: `apps/accounts/models.py:79-89` (рядом с `max_signal_cards_per_cycle`)
- Create: `apps/accounts/migrations/0022_max_pairs_by_liquidity.py`
- Modify: `apps/execution/views.py:1584-1610` (обработчик `set_leverage_settings`)
- Modify: `templates/signals_desk.html` (форма «Плечо и ротация пар», около строки 391)
- Test: `apps/execution/tests_signals.py:713` (`test_set_leverage_settings_persists_for_staff_only`)

**Interfaces:**
- Produces: поле `SystemGlobalSettings.max_pairs_by_liquidity: PositiveSmallIntegerField`, по умолчанию `150`, `0` — без ограничения

- [ ] **Step 1: Write the failing test**

Дополнить существующий тест `test_set_leverage_settings_persists_for_staff_only`:
в POST добавить `"max_pairs_by_liquidity": "120"`, после ответа проверить
`gs.max_pairs_by_liquidity == 120`, а на странице — `self.assertContains(page, "Пар по ликвидности")`.

- [ ] **Step 2: Run test to verify it fails**

Run: `python manage.py test apps.execution.tests_signals.SignalCoPilotTests.test_set_leverage_settings_persists_for_staff_only -v 2`
Expected: FAIL — `SystemGlobalSettings` не имеет поля `max_pairs_by_liquidity`

- [ ] **Step 3: Add the field, migration, view and template**

Модель:

```python
max_pairs_by_liquidity = models.PositiveSmallIntegerField(
    default=150,
    help_text=(
        "Сколько пар обходить за цикл, начиная с самых ликвидных "
        "(по обороту за 24 часа). 0 — все пары."
    ),
)
```

Миграция: `python manage.py makemigrations accounts --name max_pairs_by_liquidity`.

Обработчик: читать `max_pairs_by_liquidity` через `safe_int`, ограничивать
`max(0, min(1000, value))`, добавлять в `update_fields` и в текст сообщения
об успехе.

Шаблон: рядом с «Карточек за цикл» добавить поле
`<input type="number" name="max_pairs_by_liquidity" min="0" max="1000" ...>`
с подписью «Пар по ликвидности».

- [ ] **Step 4: Run tests**

Run: `python manage.py test apps.execution.tests_signals.SignalCoPilotTests.test_set_leverage_settings_persists_for_staff_only -v 2`
Expected: OK

- [ ] **Step 5: Commit**

```bash
git add apps/accounts apps/execution/views.py templates/signals_desk.html apps/execution/tests_signals.py
git commit -m "feat(settings): отбор пар по ликвидности за цикл"
```

---

### Task 5: Планировщик на четыре фазы

**Files:**
- Modify: `apps/market_data/tasks.py:234-704` (`run_market_data_scheduler`)
- Test: `apps/market_data/tests_scheduler.py` (новый класс)

**Interfaces:**
- Consumes: `fetch_market_snapshot`, `fetch_and_save_derivatives(snapshot_row=...)`, `fetch_ohlcv_rows`, `save_candles` из задач 1–3; `max_pairs_by_liquidity` из задачи 4
- Produces: heartbeat `market_data_scheduler` с новыми полями `pairs_selected`, `pairs_skipped`, `snapshot_ms`

- [ ] **Step 1: Write the failing test**

```python
class SchedulerBatchCollectionTests(TestCase):
    """Снимок рынка, отбор по ликвидности и свечи в потоках."""

    SYMBOLS = ('AAA/USDT:USDT', 'BBB/USDT:USDT', 'CCC/USDT:USDT')

    def setUp(self):
        self.user = User.objects.create_user(username='sched-batch', password='pw')
        profile, _ = UserTradingProfile.objects.get_or_create(user=self.user)
        profile.has_completed_onboarding = True
        profile.save(update_fields=['has_completed_onboarding'])
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='Bybit Batch', exchange_id='bybit',
            balance_usdt=Decimal('1000'), is_testnet=True,
        )
        for symbol in self.SYMBOLS:
            TradingPair.objects.create(
                exchange=self.account, symbol=symbol,
                base_asset=symbol.split('/')[0], quote_asset='USDT',
                min_notional=Decimal('5.0'), is_active=True,
            )

    @patch('apps.market_data.tasks.ExecutionEngine.update_positions_trailing', return_value=[])
    @patch('apps.execution.outcome_evaluator.SignalOutcomeEvaluator.evaluate_account',
           return_value={'checked': 0, 'finalized': 0, 'statuses': {}})
    @patch('apps.market_data.tasks.evaluate_active_strategy', return_value={'action': 'HOLD'})
    @patch('apps.market_data.services.CryptoCollector.fetch_ohlcv_rows', return_value=[])
    @patch('apps.market_data.services.CryptoCollector.save_candles', return_value=0)
    @patch('apps.market_data.services.CryptoCollector.fetch_market_snapshot')
    @patch('apps.market_data.tasks.CryptoCollector')
    def test_selects_most_liquid_pairs(
        self, collector_cls, snapshot_mock, _save, _rows, _eval, _eval_acc, _trailing,
    ):
        gs = SystemGlobalSettings.get_settings()
        gs.strategy_mode = 'STUDIO_ACTIVE'
        gs.execution_mode = 'SIGNALS'
        gs.max_pairs_by_liquidity = 2
        gs.save()

        snapshot_mock.return_value = {
            'AAA/USDT:USDT': {'turnover_24h': Decimal('100'), 'price': Decimal('1'),
                              'funding_rate': Decimal('0'), 'open_interest': None,
                              'open_interest_usd': None},
            'BBB/USDT:USDT': {'turnover_24h': Decimal('900'), 'price': Decimal('1'),
                              'funding_rate': Decimal('0'), 'open_interest': None,
                              'open_interest_usd': None},
            'CCC/USDT:USDT': {'turnover_24h': Decimal('500'), 'price': Decimal('1'),
                              'funding_rate': Decimal('0'), 'open_interest': None,
                              'open_interest_usd': None},
        }

        run_market_data_scheduler()

        hb = SystemHeartbeat.objects.get(name='market_data_scheduler')
        self.assertEqual(hb.details.get('pairs_selected'), 2)
        self.assertEqual(hb.details.get('pairs_skipped'), 1)

    @patch('apps.market_data.tasks.ExecutionEngine.update_positions_trailing', return_value=[])
    @patch('apps.execution.outcome_evaluator.SignalOutcomeEvaluator.evaluate_account',
           return_value={'checked': 0, 'finalized': 0, 'statuses': {}})
    @patch('apps.market_data.tasks.evaluate_active_strategy', return_value={'action': 'HOLD'})
    @patch('apps.market_data.services.CryptoCollector.fetch_ohlcv_rows', return_value=[])
    @patch('apps.market_data.services.CryptoCollector.save_candles', return_value=0)
    @patch('apps.market_data.services.CryptoCollector.fetch_market_snapshot', return_value={})
    @patch('apps.market_data.tasks.CryptoCollector')
    def test_empty_snapshot_falls_back_to_all_pairs(
        self, collector_cls, _snapshot, _save, _rows, _eval, _eval_acc, _trailing,
    ):
        gs = SystemGlobalSettings.get_settings()
        gs.strategy_mode = 'STUDIO_ACTIVE'
        gs.execution_mode = 'SIGNALS'
        gs.max_pairs_by_liquidity = 2
        gs.save()

        run_market_data_scheduler()

        hb = SystemHeartbeat.objects.get(name='market_data_scheduler')
        self.assertEqual(hb.details.get('pairs_selected'), 3)
        self.assertEqual(hb.details.get('pairs_skipped'), 0)

    @patch('apps.market_data.tasks.ExecutionEngine.update_positions_trailing', return_value=[])
    @patch('apps.execution.outcome_evaluator.SignalOutcomeEvaluator.evaluate_account',
           return_value={'checked': 0, 'finalized': 0, 'statuses': {}})
    @patch('apps.market_data.tasks.evaluate_active_strategy', return_value={'action': 'HOLD'})
    @patch('apps.market_data.services.CryptoCollector.fetch_market_snapshot', return_value={})
    @patch('apps.market_data.tasks.CryptoCollector')
    def test_candles_fetched_in_workers_and_saved_on_main_thread(
        self, collector_cls, _snapshot, _eval, _eval_acc, _trailing,
    ):
        gs = SystemGlobalSettings.get_settings()
        gs.strategy_mode = 'STUDIO_ACTIVE'
        gs.execution_mode = 'SIGNALS'
        gs.max_pairs_by_liquidity = 0
        gs.save()

        fetch_threads, save_threads = set(), set()

        def fake_rows(self, symbol, timeframe, limit):
            fetch_threads.add(threading.current_thread().name)
            return []

        def fake_save(self, pair, timeframe, rows):
            save_threads.add(threading.current_thread().name)
            return 0

        with patch('apps.market_data.services.CryptoCollector.fetch_ohlcv_rows', fake_rows), \
                patch('apps.market_data.services.CryptoCollector.save_candles', fake_save):
            run_market_data_scheduler()

        self.assertTrue(fetch_threads)
        self.assertTrue(all(name.startswith('ThreadPoolExecutor')
                            for name in fetch_threads))
        self.assertEqual(save_threads, {threading.main_thread().name})
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python manage.py test apps.market_data.tests_scheduler.SchedulerBatchCollectionTests -v 2`
Expected: FAIL — `pairs_selected` в heartbeat отсутствует (`None` вместо `2`)

- [ ] **Step 3: Restructure the loop into four phases**

Внутри `for acc in accounts:` заменить тело на четыре фазы. Импорты
добавить в начало модуля: `import threading` не нужен, нужен
`from concurrent.futures import ThreadPoolExecutor`. Константа рядом с
`logger`: `MAX_CANDLE_WORKERS = 10`.

Счётчики перед циклом аккаунтов: `pairs_selected = 0`, `pairs_skipped = 0`,
`snapshot_ms = 0`.

**Фаза 1 — снимок и отбор.** Один раз на аккаунт:

```python
t_snap = time.perf_counter()
snapshot = collector.fetch_market_snapshot()
snapshot_ms += int((time.perf_counter() - t_snap) * 1000)

all_pairs = list(TradingPair.objects.filter(exchange=acc, is_active=True))
if not all_pairs:
    continue

liquidity_limit = max(0, int(global_settings.max_pairs_by_liquidity or 0))
if snapshot and liquidity_limit:
    all_pairs.sort(
        key=lambda p: float((snapshot.get(p.symbol) or {}).get('turnover_24h') or 0),
        reverse=True,
    )
    pairs = all_pairs[:liquidity_limit]
    missing = [p.symbol for p in all_pairs[liquidity_limit:] if p.symbol not in snapshot]
    if missing:
        logger.info(
            "[SIGNALS] вне отбора по ликвидности (%d пар): %s",
            len(missing), ', '.join(missing[:10]),
        )
else:
    pairs = all_pairs
pairs_selected += len(pairs)
pairs_skipped += len(all_pairs) - len(pairs)
```

Импорт `time` добавить в начало модуля.

**Фаза 2 — метрики без сети.** Цикл по `pairs`: вызвать
`collector.fetch_and_save_derivatives(pair.symbol, acc, snapshot_row=snapshot.get(pair.symbol))`,
заполнить `metric_by_pair`, `current_prices`, `carry_prices`. Здесь же
собрать список работ по свечам `candle_work = [(pair, tf, limit), ...]` по
прежнему правилу свежести (`already_fresh`).

**Фаза 3 — свечи в потоках.** Сетевые запросы в пуле, запись в главном потоке:

```python
if candle_work:
    with ThreadPoolExecutor(max_workers=MAX_CANDLE_WORKERS) as pool:
        futures = {
            pool.submit(collector.fetch_ohlcv_rows, pair.symbol, tf, limit): (pair, tf)
            for pair, tf, limit in candle_work
        }
        fetched = []
        for future in futures:
            pair, tf = futures[future]
            try:
                fetched.append((pair, tf, future.result()))
            except Exception as exc:
                logger.warning("Свечи %s %s не загружены: %s", pair.symbol, tf, exc)
    for pair, tf, rows in fetched:
        if rows:
            collector.save_candles(pair, tf, rows)
```

**Фаза 4 — прежняя логика.** Цикл по `pairs`: взять
`metric = metric_by_pair.get(pair.id)`, убрать вызов
`fetch_and_save_derivatives` и весь блок проверки свежести с
`fetch_and_save_candles` (он переехал в фазы 2–3), остальное тело
(`current_prices`, carry, резолвер стратегии, карточки) не меняется.

В финальный heartbeat добавить:

```python
'pairs_selected': pairs_selected,
'pairs_skipped': pairs_skipped,
'snapshot_ms': snapshot_ms,
```

- [ ] **Step 4: Run tests**

Run: `python manage.py test apps.market_data -v 1`
Expected: OK (skipped=1)

- [ ] **Step 5: Commit**

```bash
git add apps/market_data/tasks.py apps/market_data/tests_scheduler.py
git commit -m "feat(scheduler): пакетный снимок, отбор по ликвидности и свечи в потоках"
```

---

### Task 6: Замер до и после на копии рабочей базы

**Files:**
- Create: `C:\Users\user\AppData\Local\Temp\opencode\cycle_bench.py`
- Modify: `docs/superpowers/plans/2026-11-30-archive-truth.md` (раздел «Проверка»)

**Interfaces:**
- Consumes: готовый `run_market_data_scheduler` из задачи 5
- Produces: зафиксированные числа времени цикла для отчёта

- [ ] **Step 1: Сделать копию рабочей базы**

Run: `python C:\Users\user\AppData\Local\Temp\opencode\safe_copy.py "C:/Users/user/AppData/Local/Temp/opencode/db_bench.sqlite3"`
Expected: строка «скопировано: ...» с размером около 1,2 ГБ

- [ ] **Step 2: Применить миграции к копии**

Run: `python manage.py migrate --no-input` с `DATABASE_PATH` на копию
Expected: `Applying accounts.0022_max_pairs_by_liquidity... OK`

- [ ] **Step 3: Прогнать замер**

Скрипт `cycle_bench.py` повторяет приём из `limit_check.py`: подменяет
`ExchangeAccount.objects.filter` и `TradingPair.objects.filter`, чтобы взять
только аккаунт `Test Paper`, отключает Telegram и радар, и замеряет
`time.time()` вокруг `run_market_data_scheduler()`. Запустить дважды: с
`max_pairs_by_liquidity = 150` и с `0`.

Run: `python C:\Users\user\AppData\Local\Temp\opencode\cycle_bench.py`
Expected: две строки с временем цикла и полями heartbeat
`pairs_selected`, `pairs_skipped`, `snapshot_ms`

- [ ] **Step 4: Записать результат в документ**

В `docs/superpowers/plans/2026-11-30-archive-truth.md` в раздел «Проверка»
добавить таблицу «до / после» с фактическими числами замера.

- [ ] **Step 5: Commit**

```bash
git add docs/superpowers/plans/2026-11-30-archive-truth.md
git commit -m "docs: замер времени цикла после пакетного сбора"
```

---

### Task 7: Полный прогон и проверка в браузере

**Files:**
- Modify: при необходимости — файлы, где тесты выявят расхождения

- [ ] **Step 1: Полный прогон тестов**

Run: `python manage.py test apps --parallel 1 -v 1`
Expected: OK (skipped=1), число тестов не меньше 669

- [ ] **Step 2: Перезапустить воркер на новом коде**

Остановить текущий процесс `run_scheduler`, запустить заново из worktree с
`DATABASE_PATH` на рабочую базу. Убедиться, что в логе появилась строка
`[SIGNALS] сигналов за цикл` и в heartbeat есть `pairs_selected`.

- [ ] **Step 3: Проверить страницу сигналов**

Открыть `http://127.0.0.1:8000/signals/`, убедиться, что в форме «Плечо и
ротация пар» есть поле «Пар по ликвидности» со значением 150, а архив
показывает прежние числа без расхождений.

- [ ] **Step 4: Commit при наличии правок**

```bash
git add -A
git commit -m "fix: расхождения, найденные полным прогоном"
```
