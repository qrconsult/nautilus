# ИИ-фильтр сигналов: теневой вердикт — план работ

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Каждая карточка сигнала получает теневой вердикт ИИ («входи / не входи»), который сохраняется с полным провенансом, не блокирует торговлю и позволяет через несколько месяцев сравнить профит-фактор отклонённых и одобренных сделок.

**Architecture:** Отдельная модель `SignalVerdict` в `apps/decision` связана с карточкой один-к-одному. Отдельный проход `SignalVerdictService.run()` вызывается после торгового цикла, укладывается в бюджет по настенным часам и пишет `UNAVAILABLE` при любом сбое. Живая статистика связки исключает только явные `REJECT`; теневая статистика считается по сумме связок счёта.

**Tech Stack:** Django 5, SQLite, pydantic, провайдеры google/openai/anthropic, Django TestCase.

**Spec:** `docs/superpowers/specs/2026-12-01-ai-signal-verdict-design.md`

## Global Constraints

- Ключей провайдеров нет ни в `.env`, ни в `AdvisorCredential`, ни в профилях. Проход обязан работать без ключа и не портить карточки.
- Цикл планировщика — 5 минут. Проход не удлиняет цикл: бюджет по настенным часам, по умолчанию 60 секунд.
- `LLMSanityChecker` и `LLMVerdict` не менять: у них семантика fail-closed, у тени противоположная.
- У карточки ровно один вердикт. Перезапись только через `force=True`; повторная попытка при `attempts < 3` пишет в ту же строку.
- `UNAVAILABLE` не значит «не входи». Такая карточка считается в живой статистике как обычная.
- Живая статистика исключает только `decision='REJECT'`.
- Теневая статистика — общая по счёту, не по связкам. Порог 30 завершённых отклонённых сделок.
- Колонка вердикта в радаре привязана только к текущей карточке связки. Нет карточки — «нет карточки», а не «не оценивалась».
- Метрики для вердикта считаются на момент сигнала (`proposal.created_at`), не на момент прохода.
- Весь текст в интерфейсе — на русском, без emoji и иероглифов.
- Риск 1 % на сделку не трогать. Реальные деньги не включать: `allow_live_trading=False`.

## Review Focus

- **Карточка без свечей нужного таймфрейма** (новая пара, мало истории): `indicator_snapshot` возвращает пустые значения, вердикт всё равно пишется, проход не падает.
- **Карточка без тейк-профита** (`take_profit_price=None`): расчёт `rr_ratio` не делит на ноль и не бросает исключение.
- **Модель ответила не-JSON** (обёртка в markdown, лишний текст): ответ извлекается, при неудаче — `UNAVAILABLE`, а не падение прохода.
- **Бюджет исчерпан посреди прохода**: остаток очереди остаётся без вердикта и не получает `TOO_OLD`, следующий цикл продолжает с того же места.
- **ИИ выключен или ключа нет**: проход ничего не пишет, на экране «ИИ не настроен», а не молчаливое «всё хорошо».

---

### Task 1: Снимок индикаторов на момент сигнала

**Files:**
- Modify: `apps/market_data/indicators.py` (после `compute_chart_payload`)
- Test: `apps/market_data/tests_indicators.py`

**Interfaces:**
- Produces: `indicator_snapshot(pair, timeframe: str = '4h', now=None) -> dict` с ключами `close`, `ema200`, `ema50`, `rsi14`, `supertrend` (список из трёх `1`/`-1`/`None`), `atr_pct`, `bars`, `last_candle_at` (ISO-строка или `None`).

- [ ] **Step 1: Написать падающий тест**

`setUp`: пользователь, `ExchangeAccount`, `TradingPair(symbol='BTC/USDT:USDT')` и вторая пара `TradingPair(symbol='NEW/USDT:USDT')` без единой свечи (`self.bare_pair`). `_add_candle(close, timestamp)` создаёт `Candle(pair=..., timeframe='1h', open=close, high=close*1.01, low=close*0.99, close=close, volume=1)`. 260 свечей лежат в прошлом, последняя — `timezone.now() - 3 часа` (сохранить в `self.last_ts`); `self.now = self.last_ts + timedelta(hours=1)` — настоящая отсечка приходится ровно на последнюю свечу.

```python
class IndicatorSnapshotTests(TestCase):
    def test_snapshot_ignores_candles_after_cutoff(self):
        # 260 свечей 1h с закрытием ровно 150; now — через час после последней
        before = indicator_snapshot(self.pair, '1h', now=self.now)
        self._add_candle(close=9999, timestamp=self.now)
        after = indicator_snapshot(self.pair, '1h', now=self.now)
        self.assertEqual(before, after)
        self.assertEqual(after['close'], 150.0)
        self.assertIsNotNone(after['ema200'])
        self.assertEqual(after['bars'], 260)

    def test_candle_exactly_at_cutoff_is_included(self):
        # свеча ровно на closed_candle_cutoff уже закрыта и входит в выборку
        later = self.last_ts + timedelta(hours=2)          # отсечка придётся на last_ts + 1h
        self._add_candle(close=777, timestamp=self.last_ts + timedelta(hours=1))
        snap = indicator_snapshot(self.pair, '1h', now=later)
        self.assertEqual(snap['bars'], 261)
        self.assertEqual(snap['close'], 777.0)

    def test_snapshot_without_enough_candles_returns_empty(self):
        snap = indicator_snapshot(self.bare_pair, '1h')
        self.assertEqual(snap, {
            'close': None, 'ema200': None, 'ema50': None, 'rsi14': None,
            'supertrend': [None, None, None], 'atr_pct': None,
            'bars': 0, 'last_candle_at': None,
        })

    def test_short_history_leaves_long_periods_empty(self):
        # 100 свечей: ema50 считается, ema200 — нет
        short_pair = TradingPair.objects.create(symbol='SHORT/USDT:USDT', is_active=True, ...)
        for i in range(100):
            Candle.objects.create(pair=short_pair, timeframe='1h', timestamp=..., open=100, high=101, low=99, close=100, volume=1)
        snap = indicator_snapshot(short_pair, '1h', now=...)
        self.assertIsNotNone(snap['ema50'])
        self.assertIsNone(snap['ema200'])
        self.assertEqual(snap['bars'], 100)
```

- [ ] **Step 2: Убедиться, что тест падает**

Run: `& ".venv\Scripts\python.exe" manage.py test apps.market_data.tests_indicators.IndicatorSnapshotTests --parallel 1`
Expected: FAIL — `ImportError: cannot import name 'indicator_snapshot'`

- [ ] **Step 3: Реализовать `indicator_snapshot`**

```python
def indicator_snapshot(pair: TradingPair, timeframe: str = '4h', now=None) -> dict:
    """Последние значения индикаторов на закрытых свечах. now — точка отсечения."""
```

Запрос свечей: `Candle.objects.filter(pair=pair, timeframe=timeframe, timestamp__lte=closed_candle_cutoff(timeframe, now=now)).order_by('-timestamp')[:350]`, затем `reverse()`. Свеча с `timestamp == closed_candle_cutoff(timeframe, now)` уже закрыта и в выборку входит — так же, как во всём остальном коде проекта (`closed_candle_cutoff` в `apps/market_data/quality.py:100`, докстрока «Свеча с `timestamp == cutoff` уже закрыта»). Строить `Bar` так же, как в `compute_chart_payload` (строки 164–183), но без сети и без `fetch_if_missing`. Считать `_ema(closes, 200)`, `_ema(closes, 50)`, `_rsi(closes, 14)`, три `_supertrend(bars, p, m)` для `(10, 1.0)`, `(11, 2.0)`, `(12, 3.0)`, `average_true_range_pct(bars)`. Берётся последнее непустое значение каждого ряда; `None`, если ряд пуст или свечей меньше периода. `atr_pct` округляется до трёх знаков, как в `apps/market_data/quality.py:224`. `last_candle_at` — ISO-строка `candles[-1].timestamp` или `None`.

- [ ] **Step 4: Убедиться, что тесты проходят**

Run: `& ".venv\Scripts\python.exe" manage.py test apps.market_data.tests_indicators --parallel 1`
Expected: OK

- [ ] **Step 5: Коммит**

```bash
git add apps/market_data/indicators.py apps/market_data/tests_indicators.py
git commit -m "feat(market_data): снимок индикаторов на момент сигнала"
```

---

### Task 2: Модель `SignalVerdict` и настройки

**Files:**
- Modify: `apps/decision/models.py` (в конец файла)
- Create: `apps/decision/migrations/0004_signalverdict.py` (генерируется)
- Modify: `apps/accounts/models.py` (`SystemGlobalSettings`, перед `updated_at`)
- Create: `apps/accounts/migrations/0024_ai_verdict_settings.py` (генерируется)
- Test: `apps/decision/tests_verdicts.py` (новый файл)

**Interfaces:**
- Produces: модель `SignalVerdict` с полями `proposal`, `account`, `decision`, `confidence`, `risk_level`, `reasoning`, `provider`, `model_name`, `prompt_version`, `latency_ms`, `attempts`, `error`, `input_digest`, `input_snapshot`, `raw_response`, `pair_symbol`, `strategy`, `timeframe`, `side`, `created_at`, `updated_at`. Обратная связь от карточки — `proposal.ai_verdict`.
- Produces: `SystemGlobalSettings.ai_verdict_enabled` (`False`), `ai_verdict_batch_size` (`10`), `ai_verdict_timeout_sec` (`20`), `ai_verdict_budget_sec` (`60`).

- [ ] **Step 1: Написать падающий тест**

`setUp` класса: `User`, `ExchangeAccount(balance_usdt=5000, is_testnet=False, is_active=True)`, `TradingPair(symbol='BTC/USDT:USDT', is_active=True)`, `self.proposal = TradeProposal.objects.create(account=self.account, pair=self.pair, mode='MANUAL', status='PENDING', side='LONG', entry_price=100, stop_loss_price=95, take_profit_price=110, size_usd=1000, expires_at=timezone.now() + timedelta(hours=4))`. Карточка обязана быть сохранена: присвоение несохранённого объекта в `OneToOneField` падает с `ValueError`. Имена полей — фактические: `entry_price`, `stop_loss_price`, `take_profit_price`; `account` и `pair` обязательны.

```python
class SignalVerdictModelTests(TestCase):
    def test_defaults_and_reverse_relation(self):
        verdict = SignalVerdict.objects.create(
            proposal=self.proposal, account=self.account,
            decision='REJECT', confidence=0.8, risk_level='HIGH',
            reasoning='Вход против режима', provider='google',
            model_name='gemini-2.5-flash', prompt_version='v1',
            input_digest='abc', input_snapshot={'pair': 'BTC/USDT:USDT'},
            pair_symbol='BTC/USDT:USDT', strategy='triple_supertrend',
            timeframe='1d', side='LONG',
        )
        self.assertEqual(self.proposal.ai_verdict.decision, 'REJECT')
        self.assertEqual(verdict.attempts, 1)
        self.assertEqual(verdict.raw_response, '')

    def test_second_verdict_for_same_proposal_is_rejected(self):
        SignalVerdict.objects.create(
            proposal=self.proposal, account=self.account, decision='APPROVE',
            pair_symbol='BTC/USDT:USDT', strategy='triple_supertrend',
            timeframe='1d', side='LONG',
        )
        with self.assertRaises(IntegrityError), transaction.atomic():
            SignalVerdict.objects.create(
                proposal=self.proposal, account=self.account, decision='REJECT',
                pair_symbol='BTC/USDT:USDT', strategy='triple_supertrend',
                timeframe='1d', side='LONG',
            )
```

- [ ] **Step 2: Убедиться, что тест падает**

Run: `& ".venv\Scripts\python.exe" manage.py test apps.decision.tests_verdicts.SignalVerdictModelTests --parallel 1`
Expected: FAIL — `ImportError: cannot import name 'SignalVerdict'`

- [ ] **Step 3: Добавить модель и настройки**

`SignalVerdict`: `proposal = models.OneToOneField('execution.TradeProposal', on_delete=models.CASCADE, related_name='ai_verdict')`; `account = models.ForeignKey('exchanges.ExchangeAccount', on_delete=models.CASCADE, related_name='ai_verdicts')`; `decision = models.CharField(max_length=16, choices=[('APPROVE','Одобрить'),('REJECT','Отклонить'),('UNAVAILABLE','Недоступно')], db_index=True)`; `confidence = models.FloatField(null=True, blank=True)`; `risk_level = models.CharField(max_length=8, blank=True, default='')`; `reasoning = models.TextField(blank=True)`; `provider = models.CharField(max_length=32, blank=True, default='')`; `model_name = models.CharField(max_length=64, blank=True, default='')`; `prompt_version = models.CharField(max_length=16, blank=True, default='')`; `latency_ms = models.PositiveIntegerField(null=True, blank=True)`; `attempts = models.PositiveSmallIntegerField(default=1)`; `error = models.TextField(blank=True, default='')`; `input_digest = models.CharField(max_length=64, blank=True, default='', db_index=True)`; `input_snapshot = models.JSONField(default=dict, blank=True)`; `raw_response = models.TextField(blank=True, default='')`; `pair_symbol = models.CharField(max_length=64, blank=True, default='')`; `strategy = models.CharField(max_length=64, blank=True, default='')`; `timeframe = models.CharField(max_length=8, blank=True, default='')`; `side = models.CharField(max_length=8, blank=True, default='')`; `created_at = models.DateTimeField(auto_now_add=True)`; `updated_at = models.DateTimeField(auto_now=True)`.

`Meta`: индексы `(account, decision)` и `(pair_symbol, strategy, timeframe)`, `verbose_name = 'Вердикт ИИ по сигналу'`.

В `SystemGlobalSettings` перед `updated_at`: `ai_verdict_enabled = models.BooleanField(default=False, help_text="Оценивать карточки сигналов теневым вердиктом ИИ")`, `ai_verdict_batch_size = models.PositiveSmallIntegerField(default=10, help_text="Сколько карточек оценивать за один проход")`, `ai_verdict_timeout_sec = models.PositiveSmallIntegerField(default=20, help_text="Таймаут одного вызова провайдера, секунды")`, `ai_verdict_budget_sec = models.PositiveSmallIntegerField(default=60, help_text="Бюджет прохода по настенным часам, секунды")`.

- [ ] **Step 4: Сгенерировать миграции и применить**

Run: `& ".venv\Scripts\python.exe" manage.py makemigrations decision accounts`
Run: `& ".venv\Scripts\python.exe" manage.py migrate`
Expected: `0004_signalverdict` и `0024_ai_verdict_settings` созданы, миграция применяется.

- [ ] **Step 5: Убедиться, что тесты проходят**

Run: `& ".venv\Scripts\python.exe" manage.py test apps.decision.tests_verdicts.SignalVerdictModelTests --parallel 1`
Expected: OK

- [ ] **Step 6: Коммит**

```bash
git add apps/decision/models.py apps/decision/migrations apps/accounts/models.py apps/accounts/migrations apps/decision/tests_verdicts.py
git commit -m "feat(decision): модель вердикта ИИ и настройки теневого прохода"
```

---

### Task 3: Вход вердикта на момент сигнала

**Files:**
- Create: `apps/decision/verdicts.py`
- Modify: `apps/decision/historical_stats.py` (`compute_setup_base_rates` — параметр `now`)
- Test: `apps/decision/tests_verdicts.py`

**Interfaces:**
- Consumes: `indicator_snapshot(pair, timeframe, now)` из Task 1.
- Produces: `SignalVerdictService.build_input(proposal) -> dict`; `SignalVerdictService.input_digest(snapshot: dict) -> str`; константа `PROMPT_VERSION = 'v1'`.
- Produces: `HistoricalStatsService.compute_setup_base_rates(..., now=None)` — обратная совместимость сохранена.

- [ ] **Step 1: Написать падающий тест**

Вспомогательные методы класса: `_proposal(pair=None, take_profit=110, strategy='triple_supertrend', timeframe='1h')` создаёт `TradeProposal(account=self.account, pair=pair or self.pair, mode='MANUAL', status='PENDING', side='LONG', entry_price=100, stop_loss_price=95, take_profit_price=take_profit, size_usd=1000, expires_at=timezone.now() + timedelta(hours=4))` и проставляет `created_at` вручную через `update()`; `self.proposal` — результат `_proposal()` в `setUp`; `_add_candle(close, timestamp)` создаёт `Candle(pair=self.pair, timeframe='1h', ...)` с заданными `open/high/low` вокруг `close`. Имена полей карточки — фактические: `entry_price`, `stop_loss_price`, `take_profit_price`.

В `setUp` построить 240 свечей 1h с шагом час, закрытие 150 у всех; `self.proposal.created_at = последняя созданная свеча + 1 час`. Затем добавить ещё 20 свечей с закрытием 9999 после этой точки.

**Якорь сдвинут в прошлое на 340 часов, и это не косметика.** Если 240 «чистых» свечей заканчиваются прямо перед текущим часом, то 20 «отравленных» попадают в будущее относительно настенных часов, и тест проходит даже без `now=proposal.created_at`: отсечка по текущему времени тоже их отсекает. Тогда главное свойство задачи не защищено ничем. `anchor = timezone.now().replace(minute=0, second=0, microsecond=0) - timedelta(hours=340)` ставит `created_at` примерно на 100 часов в прошлое, и «отравленные» свечи оказываются между `created_at` и текущим моментом — без `now=` снимок увидит 9999 и тест покраснеет.

```python
class VerdictInputTests(TestCase):
    def test_input_uses_signal_moment_not_now(self):
        # свечи 1h: до отсечки закрытие ровно 150, после — 9999
        # карточка создана через час после последней «чистой» свечи,
        # а «отравленные» лежат между created_at и текущим моментом
        snapshot = SignalVerdictService.build_input(self.proposal)
        self.assertEqual(snapshot['indicators']['close'], 150.0)

    def test_digest_is_stable_for_same_snapshot(self):
        snap = SignalVerdictService.build_input(self.proposal)
        self.assertEqual(
            SignalVerdictService.input_digest(snap),
            SignalVerdictService.input_digest(json.loads(json.dumps(snap))),
        )

    def test_input_survives_missing_take_profit_and_no_candles(self):
        bare_pair = TradingPair.objects.create(
            exchange=self.account, symbol='NEW/USDT:USDT',
            base_asset='NEW', quote_asset='USDT', is_active=True,
        )
        proposal = self._proposal(pair=bare_pair, take_profit=None)
        snap = SignalVerdictService.build_input(proposal)  # свечей по паре нет вообще
        self.assertIsNone(snap['take_profit'])
        self.assertIsNone(snap['rr_ratio'])
        self.assertEqual(snap['indicators']['bars'], 0)

    def test_input_survives_base_rates_failure(self):
        # сбой вспомогательного сервиса не роняет вход: базовые ставки становятся заглушкой
        with patch.object(
            HistoricalStatsService, 'compute_setup_base_rates', side_effect=RuntimeError('нет истории'),
        ):
            snap = SignalVerdictService.build_input(self.proposal)
        self.assertEqual(
            snap['base_rates'],
            {'available': False, 'sample_size': 0, 'summary_line': ''},
        )
        self.assertEqual(snap['indicators']['close'], 150.0)

    def test_input_survives_indicator_failure(self):
        # то же для снимка индикаторов: пустой снимок вместо падения прохода
        with patch('apps.decision.verdicts.indicator_snapshot', side_effect=RuntimeError('битые свечи')):
            snap = SignalVerdictService.build_input(self.proposal)
        self.assertEqual(snap['indicators']['bars'], 0)
        self.assertIsNone(snap['indicators']['close'])
        self.assertEqual(snap['side'], 'LONG')

    def test_short_rr_ratio_flips_the_denominator(self):
        # SHORT: (entry - tp) / (stop - entry) = (100 - 90) / (105 - 100) = 2.0
        # берём карточку из setUp: вторая PENDING по той же паре нарушит
        # uniq_pending_proposal_per_pair
        short = self.proposal
        short.side = 'SHORT'
        short.take_profit_price = 90
        short.stop_loss_price = 105
        short.save()
        snap = SignalVerdictService.build_input(short)
        self.assertAlmostEqual(snap['rr_ratio'], 2.0, places=6)
```

- [ ] **Step 2: Убедиться, что тест падает**

Run: `& ".venv\Scripts\python.exe" manage.py test apps.decision.tests_verdicts.VerdictInputTests --parallel 1`
Expected: FAIL — `ModuleNotFoundError: apps.decision.verdicts`

Дополнительно понадобятся импорты в тестовом файле: `from unittest.mock import patch` и `from apps.decision.historical_stats import HistoricalStatsService` (для `patch.object`).

- [ ] **Step 3: Реализовать `build_input` и `input_digest`**

`build_input` собирает плоский словарь: `pair`, `side`, `strategy`, `timeframe`, `entry_price`, `stop_loss`, `take_profit`, `stop_pct`, `rr_ratio`, `rules_reason`, `signal_at`, `derivatives` (`funding_rate_pct`, `oi_usd`, `oi_change_24h_pct` из `proposal.signal['metrics']`), `indicators` (результат `indicator_snapshot(proposal.pair, timeframe, now=proposal.created_at)`), `base_rates` (`available`, `sample_size`, `summary_line` из `HistoricalStatsService.compute_setup_base_rates(..., timeframe=timeframe, now=proposal.created_at)` в `try/except`, при ошибке `{'available': False, 'sample_size': 0, 'summary_line': ''}`).

`atr_pct` в `derivatives` не дублируется. Причин две. Первая: для рабочего набора его в `metrics` нет — сигналы Studio кладут только `funding_rate_pct` (`apps/strategies/studio.py:1051`), а связки плана идут через `apps/strategies/resolver.py:181`. Вторая, важнее: старый `moderate_trend` (`apps/strategies/services.py:321,347,370,386`) кладёт свой ATR, посчитанный по его собственным барам и умноженный на 100. Два ATR из разных источников под одним именем в одном входе модели — хуже, чем один канонический. Канонический — `indicators['atr_pct']`, он считается на момент сигнала из свечей и совпадает с тем, что видит панель качества данных (`apps/market_data/quality.py:224`).

Все значения приводятся к JSON-совместимым: `Decimal` → `float`, `datetime` → ISO-строка. `rr_ratio` считается как `(tp - entry) / (entry - stop)` для `LONG` и `(entry - tp) / (stop - entry)` для `SHORT`; `None`, если тейк или стоп отсутствуют либо знаменатель нулевой.

`_as_float` не проверяет пустую строку отдельно: `float('')` и так бросает `ValueError`, и та же ветка вернёт `None`. Отдельное условие `value == ''` создаёт ложное впечатление особого случая.

`indicator_snapshot` вызывается так же защищённо, как и `compute_setup_base_rates`: `try/except Exception` и при сбое — пустой снимок `{'close': None, 'ema200': None, 'ema50': None, 'rsi14': None, 'supertrend': [None, None, None], 'atr_pct': None, 'bars': 0, 'last_candle_at': None}` (ровно контракт пустого ряда из Task 1), `logger.debug`. Причина та же, что у базовых ставок: одна битая свеча не должна ронять весь теневой проход. Тесты на оба сбоя — в Step 1.

`input_digest(snapshot)` = `hashlib.sha256(json.dumps(snapshot, sort_keys=True, ensure_ascii=False, default=str).encode('utf-8')).hexdigest()`.

В `historical_stats.py` добавить параметр `now: datetime | None = None` в `compute_setup_base_rates` и передать его в `closed_candle_cutoff(timeframe, now=now)`.

- [ ] **Step 4: Убедиться, что тесты проходят**

Run: `& ".venv\Scripts\python.exe" manage.py test apps.decision.tests_verdicts.VerdictInputTests apps.decision.tests_macro_analogs --parallel 1`
Expected: OK

- [ ] **Step 5: Коммит**

```bash
git add apps/decision/verdicts.py apps/decision/historical_stats.py apps/decision/tests_verdicts.py
git commit -m "feat(decision): вход вердикта на момент сигнала"
```

---

### Task 4: Вызов провайдера и запись вердикта

**Files:**
- Modify: `apps/decision/verdicts.py`
- Test: `apps/decision/tests_verdicts.py`

**Interfaces:**
- Consumes: `build_input`, `input_digest`, `PROMPT_VERSION` из Task 3.
- Produces: `SignalVerdictService.evaluate(proposal, force: bool = False) -> SignalVerdict`; `SignalVerdictService.is_configured() -> bool`; `SignalVerdictService.resolve_provider() -> tuple[str, str, str]` (провайдер, модель, ключ); исключение `VerdictProviderError`.

- [ ] **Step 1: Написать падающий тест**

Вспомогательные методы и `setUp` уже есть в `VerdictInputTests` (Task 3). Вынеси их в общий базовый класс `VerdictTestBase(TestCase)` в том же файле, а `VerdictInputTests` и новый `VerdictEvaluateTests` унаследуй от него. Иначе тесты этой задачи придётся копировать, и два набора фикстур разойдутся. Поведение существующих трёх тестов не меняется — они просто наследуют фикстуры.

```python
class VerdictEvaluateTests(VerdictTestBase):
    @patch('apps.decision.verdicts._call_provider', return_value='{"is_approved": false, "confidence": 0.8, "risk_level": "HIGH", "reasoning": "Против режима"}')
    def test_reject_is_saved_with_provenance(self, _call):
        verdict = SignalVerdictService.evaluate(self.proposal)
        self.assertEqual(verdict.decision, 'REJECT')
        self.assertEqual(verdict.prompt_version, 'v1')
        self.assertEqual(verdict.attempts, 1)
        self.assertEqual(verdict.pair_symbol, 'BTC/USDT:USDT')
        self.assertEqual(len(verdict.input_digest), 64)

    @patch('apps.decision.verdicts._call_provider', side_effect=VerdictProviderError('нет ключа'))
    def test_failure_is_unavailable_not_reject(self, _call):
        verdict = SignalVerdictService.evaluate(self.proposal)
        self.assertEqual(verdict.decision, 'UNAVAILABLE')
        self.assertIn('нет ключа', verdict.error)

    @patch('apps.decision.verdicts._call_provider', return_value='```json\n{"is_approved": true, "confidence": 0.7, "risk_level": "LOW", "reasoning": "Ок"}\n```')
    def test_markdown_wrapped_json_is_parsed(self, _call):
        self.assertEqual(SignalVerdictService.evaluate(self.proposal).decision, 'APPROVE')

    @patch('apps.decision.verdicts._call_provider', return_value='не json вовсе')
    def test_garbage_answer_is_unavailable(self, _call):
        self.assertEqual(SignalVerdictService.evaluate(self.proposal).decision, 'UNAVAILABLE')

    @patch('apps.decision.verdicts._call_provider', return_value='{"is_approved": true, "confidence": 0.7, "risk_level": "LOW", "reasoning": "Ок"}')
    def test_second_call_without_force_keeps_first_verdict(self, call):
        first = SignalVerdictService.evaluate(self.proposal)
        second = SignalVerdictService.evaluate(self.proposal)
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(call.call_count, 1)

    @patch('apps.decision.verdicts._call_provider', side_effect=VerdictProviderError('сбой'))
    def test_retry_increments_attempts_on_same_row(self, _call):
        first = SignalVerdictService.evaluate(self.proposal)
        second = SignalVerdictService.evaluate(self.proposal)
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(second.attempts, 2)

    @patch('apps.decision.verdicts._call_provider', side_effect=VerdictProviderError('сбой'))
    def test_third_failure_stops_calling_provider(self, call):
        # потолок попыток: после третьей неудачи провайдер больше не дёргается
        SignalVerdictService.evaluate(self.proposal)
        SignalVerdictService.evaluate(self.proposal)
        third = SignalVerdictService.evaluate(self.proposal)
        fourth = SignalVerdictService.evaluate(self.proposal)
        self.assertEqual(third.attempts, 3)
        self.assertEqual(fourth.attempts, 3)
        self.assertEqual(call.call_count, 3)

    @patch('apps.decision.verdicts._call_provider', side_effect=VerdictProviderError('сбой'))
    def test_failure_writes_provenance(self, _call):
        verdict = SignalVerdictService.evaluate(self.proposal)
        self.assertEqual(verdict.decision, 'UNAVAILABLE')
        self.assertEqual(len(verdict.input_digest), 64)
        self.assertEqual(verdict.input_snapshot['pair'], 'BTC/USDT:USDT')
        self.assertEqual(verdict.input_snapshot['side'], 'LONG')

    def test_success_after_failures_keeps_attempts_monotonic(self):
        # два сбоя, потом успех: счётчик не сбрасывается в 1
        calls = {'n': 0}

        def flaky(*args, **kwargs):
            calls['n'] += 1
            if calls['n'] < 3:
                raise VerdictProviderError('сбой')
            return '{"is_approved": true, "confidence": 0.7, "risk_level": "LOW", "reasoning": "Ок"}'

        with patch('apps.decision.verdicts._call_provider', side_effect=flaky):
            SignalVerdictService.evaluate(self.proposal)
            SignalVerdictService.evaluate(self.proposal)
            third = SignalVerdictService.evaluate(self.proposal)
        self.assertEqual(third.decision, 'APPROVE')
        self.assertEqual(third.attempts, 3)
```

- [ ] **Step 2: Убедиться, что тесты падают**

Run: `& ".venv\Scripts\python.exe" manage.py test apps.decision.tests_verdicts.VerdictEvaluateTests --parallel 1`
Expected: FAIL — `AttributeError: type object 'SignalVerdictService' has no attribute 'evaluate'`

- [ ] **Step 3: Реализовать вызов и запись**

`VerdictProviderError(Exception)` — единственный тип сбоя, который превращается в `UNAVAILABLE`.

`SYSTEM_PROMPT` — модульная константа рядом с `PROMPT_VERSION`, на русском. Смысл: «ты — второй фильтр по уже сформированному сигналу правил; решай, входить или нет; смотри на согласованность тренда, волатильность, funding, тонкость базовых ставок; сомнение трактуй как отказ; отвечай строго JSON `{is_approved, confidence, risk_level, reasoning}`». Точные формулировки — на усмотрение исполнителя, но промпт обязан запрещать добавление ключей и требовать `reasoning` на русском.

`user_content` — короткая русская шапка «Сетап на момент сигнала» и ниже `json.dumps(snapshot, ensure_ascii=False, indent=2, default=str)`. Снимок передаётся целиком, без сокращений: модель должна видеть те же числа, что сохранены в `input_snapshot`.

`resolve_provider()`: провайдер и модель из `SystemGlobalSettings.get_settings()` (`default_llm_provider`, `default_model_name`); ключ — `AdvisorCredential.get_key()`, иначе переменная окружения по провайдеру (`GEMINI_API_KEY`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`). Для провайдера `local` ключа нет: `_call_provider` бросает `VerdictProviderError('Провайдер local не поддерживается теневым проходом')`, `is_configured()` возвращает `False`. Персональные ключи профилей не используются.

`evaluate` не проверяет наличие ключа сам. Пустой ключ — это забота `_call_provider`: он бросает `VerdictProviderError('Ключ провайдера не задан')`, и `evaluate` пишет `UNAVAILABLE`. Одна ветка вместо двух: иначе проверка ключа в `evaluate` дублирует проверку в `_call_provider`, а тесты, подменяющие `_call_provider`, молча получали бы `UNAVAILABLE` вместо вердикта. `is_configured()` существует только для экрана.

`_call_provider(provider, model_name, api_key, system_prompt, user_content, timeout_sec) -> str` — модульная функция (её подменяют тесты). `timeout_sec` берётся из `SystemGlobalSettings.get_settings().ai_verdict_timeout_sec`. Google: `genai.Client(api_key=..., http_options={'timeout': timeout_sec * 1000})`, `response_mime_type='application/json'`. OpenAI: `OpenAI(api_key=..., timeout=timeout_sec)`, `response_format={'type': 'json_object'}`. Anthropic: `Anthropic(api_key=..., timeout=timeout_sec)`. Любое исключение SDK → `VerdictProviderError(str(exc))`.

`_parse_payload(raw: str) -> VerdictPayload` — срезать markdown-обёртку, взять от первого `{` до последнего `}`, `json.loads`, провалидировать pydantic-моделью `VerdictPayload(is_approved: bool, confidence: float, risk_level: str, reasoning: str)`. `confidence` зажимается в `0..1`, `risk_level` приводится к верхнему регистру и проверяется на `LOW`/`MEDIUM`/`HIGH` (иначе `MEDIUM`). Невалидный JSON → `VerdictProviderError`.

`evaluate(proposal, force=False)`:
1. Существующую запись брать **из базы**, а не через обратную связь: `existing = SignalVerdict.objects.filter(proposal=proposal).first()`. `getattr(proposal, 'ai_verdict', None)` читает кэш обратной связи один-к-одному, а `update_or_create` обновляет только строку вердикта и кэш карточки не сбрасывает. С одним переиспользуемым объектом карточки это даёт застой счётчика: третья попытка читает закэшированное `attempts=2` и пишет `2` снова, потолок в три вызова не срабатывает никогда, а платный провайдер опрашивается без ограничения. Второе следствие того же кэша: после `force=True`, перезаписавшего успех на `UNAVAILABLE`, следующий обычный вызов вернёт закэшированный `APPROVE`, которого в базе уже нет.
2. Если запись есть, `not force` и `decision != 'UNAVAILABLE'` — вернуть как есть.
3. Если запись есть, `attempts >= 3` и `not force` — вернуть как есть.
4. Собрать `snapshot` и `digest`, замерить `time.monotonic()`.
5. Вызвать `_call_provider`; на `VerdictProviderError` записать `decision='UNAVAILABLE'`, `error=str(exc)`.
6. На успехе записать `decision='APPROVE'/'REJECT'`, `confidence`, `risk_level`, `reasoning`, `raw_response[:4000]`, `latency_ms`, `error=''`.
7. `attempts` — монотонный счётчик вызовов провайдера: `(существующее значение или 0) + 1`, и на успехе, и на сбое. Сбрасывать в 1 на успехе нельзя: после пары сбоев и успеха счётчик соврёт о числе попыток.
8. `input_snapshot` и `input_digest` пишутся в обоих случаях — провенанс нужен и у неудачной попытки, иначе повтор её затрёт.
9. Денормализованные поля `account`, `pair_symbol`, `strategy`, `timeframe`, `side`, `provider`, `model_name`, `prompt_version` заполняются из снимка и `resolve_provider()`. `model_name` — **действующая** модель: если настройка пуста, `_call_provider` подставляет свою по умолчанию, и запись обязана хранить ту, что реально отвечала, иначе провенанс врёт.
10. `SystemGlobalSettings.get_settings()` вызывается один раз и передаётся в `resolve_provider(settings)` — не два запроса на сигнал.
11. Сохранение — `update_or_create(proposal=proposal, defaults={...})`, чтобы повторная попытка писала в ту же строку.

`_parse_payload` берёт объект через `json.JSONDecoder().raw_decode` от первого `{`, а не срезом до последней `}`: у Anthropic нет режима строгого JSON, и фигурная скобка в тексте после объекта сломала бы разбор валидного ответа.

`is_configured()` — `bool(resolve_provider()[2]) and provider in _SUPPORTED_PROVIDERS`, где `_SUPPORTED_PROVIDERS = ('google', 'openai', 'anthropic')`. Формула в брифе была `bool(resolve_provider()[2])`, но она врёт для `deepseek`: провайдер выбирается в настройках, ключ может лежать в `AdvisorCredential`, а ветки вызова нет — экран показал бы «настроено», а каждый вызов вернул бы `UNAVAILABLE`. Советник ведёт себя так же: `deepseek` у него падает в режим отказа. Экран не должен обещать то, чего система не умеет.

- [ ] **Step 4: Убедиться, что тесты проходят**

Run: `& ".venv\Scripts\python.exe" manage.py test apps.decision.tests_verdicts --parallel 1`
Expected: OK

- [ ] **Step 5: Коммит**

```bash
git add apps/decision/verdicts.py apps/decision/tests_verdicts.py
git commit -m "feat(decision): вызов провайдера и запись теневого вердикта"
```

---

### Task 5: Проход по очереди с бюджетом

**Files:**
- Modify: `apps/decision/verdicts.py`
- Test: `apps/decision/tests_verdicts.py`

**Interfaces:**
- Consumes: `evaluate`, `is_configured` из Task 4.
- Produces: `SignalVerdictService.run(account=None, limit: int | None = None, budget_sec: int | None = None) -> dict` с ключами `enabled`, `evaluated`, `approved`, `rejected`, `unavailable`, `skipped_budget`, `expired`; `SignalVerdictService.pending_count(account=None) -> int`.

- [ ] **Step 1: Написать падающий тест**

Вспомогательные методы класса: `_make_card(**kwargs)` собирает словарь значений по умолчанию `{'account': self.account, 'pair': self.pair, 'mode': 'MANUAL', 'status': 'PENDING', 'side': 'LONG', 'entry_price': 100, 'stop_loss_price': 95, 'take_profit_price': 110, 'size_usd': 1000, 'expires_at': timezone.now() + timedelta(hours=4)}`, накладывает на него `kwargs` и передаёт результат в `TradeProposal(**values).save()`; писать `TradeProposal(mode='MANUAL', ..., **kwargs)` нельзя — при `mode='PAPER'` в `kwargs` Python бросит `TypeError: got multiple values for keyword argument 'mode'`. `created_at` извлекается из `kwargs` до создания и проставляется после сохранения через `filter(pk=...).update(created_at=...)` — поле `auto_now_add`, и `create(created_at=...)` его молча проигнорирует. Метод возвращает объект, перечитанный из базы (`refresh_from_db()`), чтобы `created_at` в памяти совпадал с базой. `_make_cards(n)` создаёт **отдельную пару на каждую карточку** и вызывает `_make_card(pair=...)` `n` раз с разными `created_at`. `self.settings_row` — `SystemGlobalSettings.get_settings()` в `setUp`, в нём `ai_verdict_enabled = True`, `ai_verdict_batch_size = 10`, `ai_verdict_budget_sec = 60`. Тест выключенного флага выставляет `ai_verdict_enabled = False` сам.

**Почему пара на карточку, а не общая.** На `TradeProposal` стоит `UniqueConstraint(fields=['account', 'pair'], condition=Q(status='PENDING'), name='uniq_pending_proposal_per_pair')` (`apps/execution/models.py:219-223`). Вторая `PENDING`-карточка по той же паре падает с `IntegrityError`, и `_make_cards(5)` не создаст ничего. Отдельные пары — не обход ограничения, а честная модель: в рабочем наборе 12 связок на разных парах.

Часы для теста бюджета: в модуле `verdicts.py` завести `_monotonic = time.monotonic` и в `run` звать `_monotonic()`. Тест подменяет `apps.decision.verdicts._monotonic`, а не `time.monotonic`. Подменять `time.monotonic` бесполезно: `_monotonic` связывается с исходной функцией в момент импорта модуля, и патч атрибута модуля `time` до неё не достаёт — бюджет не сработает, тест покажет `evaluated == 5` и `skipped_budget == False`. Заодно подмена глобальных часов меняет поведение всего процесса на время блока, включая Django.

```python
class VerdictRunTests(TestCase):
    def test_disabled_flag_writes_nothing(self):
        self.settings_row.ai_verdict_enabled = False
        self.settings_row.save()
        result = SignalVerdictService.run(account=self.account)
        self.assertFalse(result['enabled'])
        self.assertEqual(result['evaluated'], 0)
        self.assertFalse(SignalVerdict.objects.exists())

    @patch('apps.decision.verdicts._call_provider', return_value='{"is_approved": true, "confidence": 0.7, "risk_level": "LOW", "reasoning": "Ок"}')
    def test_limit_caps_cards_per_run(self, call):
        self._make_cards(5)
        result = SignalVerdictService.run(account=self.account, limit=2)
        self.assertEqual(result['evaluated'], 2)
        self.assertEqual(call.call_count, 2)

    @patch('apps.decision.verdicts._call_provider', return_value='{"is_approved": true, "confidence": 0.7, "risk_level": "LOW", "reasoning": "Ок"}')
    def test_budget_stops_midway_and_leaves_rest_pending(self, call):
        self._make_cards(5)
        # часы: каждый вызов провайдера съедает 30 секунд
        clock = {'t': 0.0}

        def slow_call(*args, **kwargs):
            clock['t'] += 30.0
            return '{"is_approved": true, "confidence": 0.7, "risk_level": "LOW", "reasoning": "Ок"}'

        call.side_effect = slow_call
        with patch('apps.decision.verdicts._monotonic', side_effect=lambda: clock['t']):
            result = SignalVerdictService.run(account=self.account, limit=5, budget_sec=60)
        self.assertTrue(result['skipped_budget'])
        self.assertEqual(result['evaluated'], 2)
        self.assertEqual(SignalVerdictService.pending_count(self.account), 3)

    def test_cards_older_than_week_get_terminal_too_old(self):
        old = self._make_card(created_at=timezone.now() - timedelta(days=8))
        result = SignalVerdictService.run(account=self.account)
        self.assertEqual(result['expired'], 1)
        # читаем из базы: обратная связь на объекте карточки может быть закэширована
        verdict = SignalVerdict.objects.get(proposal=old)
        self.assertEqual(verdict.error, 'TOO_OLD')
        # провайдер не вызывался ни разу — счётчик обязан это отражать
        self.assertEqual(verdict.attempts, 0)
        self.assertEqual(verdict.input_snapshot, {})
        self.assertEqual(verdict.input_digest, '')
        self.assertEqual(result['evaluated'], 0)

    @patch('apps.decision.verdicts._call_provider', side_effect=VerdictProviderError('сбой'))
    def test_unavailable_card_is_retried_until_three_attempts(self, call):
        self._make_card()
        first = SignalVerdictService.run(account=self.account, limit=1)
        second = SignalVerdictService.run(account=self.account, limit=1)
        third = SignalVerdictService.run(account=self.account, limit=1)
        self.assertEqual(call.call_count, 3)
        self.assertEqual(first['unavailable'], 1)
        self.assertEqual(second['unavailable'], 1)
        self.assertEqual(third['unavailable'], 1)
        self.assertEqual(SignalVerdictService.pending_count(self.account), 0)

    @patch('apps.decision.verdicts._call_provider', return_value='{"is_approved": true, "confidence": 0.7, "risk_level": "LOW", "reasoning": "Ок"}')
    def test_approved_counter_is_reported(self, _call):
        self._make_card()
        result = SignalVerdictService.run(account=self.account, limit=1)
        self.assertEqual(result['approved'], 1)
        self.assertEqual(result['rejected'], 0)

    @patch('apps.decision.verdicts._call_provider', return_value='{"is_approved": false, "confidence": 0.8, "risk_level": "HIGH", "reasoning": "Против тренда"}')
    def test_rejected_counter_is_reported(self, _call):
        self._make_card()
        result = SignalVerdictService.run(account=self.account, limit=1)
        self.assertEqual(result['rejected'], 1)
        self.assertEqual(result['approved'], 0)

    @patch('apps.decision.verdicts._call_provider', return_value='{"is_approved": true, "confidence": 0.7, "risk_level": "LOW", "reasoning": "Ок"}')
    def test_broken_card_does_not_stop_the_pass(self, call):
        # signal не словарь: карточка получает UNAVAILABLE, но проход идёт дальше
        cards = self._make_cards(2)
        TradeProposal.objects.filter(pk=cards[0].pk).update(signal=['не', 'словарь'])
        result = SignalVerdictService.run(account=self.account, limit=2)
        self.assertEqual(call.call_count, 1)
        self.assertEqual(result['evaluated'], 2)
        self.assertEqual(result['unavailable'], 1)
        self.assertEqual(result['approved'], 1)

    @patch('apps.decision.verdicts._call_provider', return_value='{"is_approved": true, "confidence": 0.7, "risk_level": "LOW", "reasoning": "Ок"}')
    def test_stale_cards_do_not_escape_the_budget(self, call):
        # бюджет покрывает и проход по просроченным: часы уже в конце бюджета
        self._make_card(created_at=timezone.now() - timedelta(days=8))
        # первый вызов задаёт deadline (0 + 60), дальше часы уже за пределами
        ticks = iter([0.0] + [999.0] * 10)
        with patch('apps.decision.verdicts._monotonic', side_effect=lambda: next(ticks)):
            result = SignalVerdictService.run(account=self.account, budget_sec=60)
        self.assertTrue(result['skipped_budget'])
        self.assertEqual(result['expired'], 0)
        self.assertEqual(call.call_count, 0)

    def test_only_manual_cards_are_selected(self):
        self._make_card(mode='PAPER')
        self.assertEqual(SignalVerdictService.pending_count(self.account), 0)
```

- [ ] **Step 2: Убедиться, что тесты падают**

Run: `& ".venv\Scripts\python.exe" manage.py test apps.decision.tests_verdicts.VerdictRunTests --parallel 1`
Expected: FAIL — `AttributeError: ... has no attribute 'run'`

- [ ] **Step 3: Реализовать `run` и `pending_count`**

Общий queryset «нужен вердикт» — модульная функция `_pending_queryset(account=None)`: `TradeProposal.objects.filter(mode='MANUAL')`, `select_related('pair', 'account')`, фильтр `Q(ai_verdict__isnull=True) | Q(ai_verdict__decision='UNAVAILABLE', ai_verdict__attempts__lt=3)`, исключение `ai_verdict__error='TOO_OLD'`, сортировка `created_at` по возрастанию.

**Фильтра по `status` нет, и это осознанно.** Карточка, которая успела истечь до прохода, всё равно должна получить вердикт. Вход собирается из свечей, обрезанных на `proposal.created_at` (Task 3), поэтому поздняя оценка видит ровно то, что видела система в момент сигнала, — заглядывания в будущее нет. А без этого не будет и теневой статистики: завершённые сделки по определению уже не `PENDING`, и фильтр `status='PENDING'` оставил бы `shadow_summary` на нуле навсегда. Не «исправляй» это добавлением статуса.

`run`:
1. `global_settings = SystemGlobalSettings.get_settings()`. Если `not ai_verdict_enabled` — вернуть `{'enabled': False, ... нули}` и ничего не писать.
2. `limit` — `if limit is None: limit = ai_verdict_batch_size` (ноль остаётся нулём: «оценивать нечего» — осмысленный лимит). Бюджет — `budget_sec or ai_verdict_budget_sec or DEFAULT_VERDICT_BUDGET_SEC`, где `DEFAULT_VERDICT_BUDGET_SEC = 60`. Ноль в бюджете не валиден: `ai_verdict_budget_sec` — `PositiveSmallIntegerField` в админке, ноль там выставляется случайно, а последствие молчаливое — `deadline` наступает сразу, проход не делает ничего и так навсегда, без единой строки в логе. Поэтому ноль и `None` у бюджета означают одно: брать умолчание.
3. `deadline = _monotonic() + budget` считается **до** любых записей. Бюджет покрывает весь проход, а не только вызовы провайдера.
4. Просрочка: карточки старше 7 дней из очереди получают терминальный вердикт. `account` в `SignalVerdict` обязателен, а `update_or_create` при отсутствии строки создаёт её — поэтому `defaults` несёт `account=proposal.account`, `pair_symbol`, `strategy`, `timeframe`, `side`, `provider`, `model_name`, `prompt_version`, `decision='UNAVAILABLE'`, `error='TOO_OLD'`, плюс явные пустые провенансы (`input_digest=''`, `input_snapshot={}`, `raw_response=''`, `latency_ms=None`, `confidence=None`, `reasoning=''`). Без явных пустых полей повторная запись по строке, у которой уже была настоящая попытка, оставила бы снимок и дайджест от старого провайдера рядом с новым `provider`/`model_name` — провенанс начал бы противоречить сам себе. Снимок и дайджест для просроченной карточки не считаются: вход не нужен. `attempts=0`, а не 3: провайдер не вызывался ни разу, и счётчик обязан это отражать — терминальность обеспечивает `error='TOO_OLD'`, которую исключает `_pending_queryset`. Счётчик `expired`. В цикле просрочки тоже проверяется бюджет: `if _monotonic() >= deadline: result['skipped_budget'] = True; break`. Иначе первый проход после включения флага на существующей базе выгребет весь накопленный архив просроченных карточек одним куском, по два запроса на карточку, и никакой бюджет его не остановит. Пропущенные просроченные карточки остаются в очереди до следующего прохода.
5. Обход очереди: перед каждой карточкой `if _monotonic() >= deadline: skipped_budget = True; break`. Просроченная карточка не должна попасть ни в `evaluated`, ни в `unavailable`: она уже получила терминальный вердикт на шаге 4, и второй проход по ней только запутает счётчики.
6. Каждая карточка через `evaluate` в `try/except Exception` с `logger.warning`: одна битая карточка (например, `signal` не словарь) не должна ронять проход и не должна навсегда заслонять собой остальные — очередь отсортирована по `created_at`, и падающая карточка встала бы в ту же позицию при каждом прогоне.
7. Подсчёт по `decision`: `APPROVE` → `approved`, `REJECT` → `rejected`, остальное → `unavailable`.

`evaluate` тоже не должен падать целиком из-за одной карточки: в `evaluate` перед `build_input` добавь `if not isinstance(proposal.signal or {}, dict): raise VerdictProviderError('Сигнал карточки повреждён: ожидался объект')` — это переводит битую карточку в штатный `UNAVAILABLE` с сохранением строки, а не в необработанное исключение. `run` всё равно оборачивает вызов в `try/except Exception`, но второй рубеж не заменяет первый: без явной проверки битая карточка оставила бы после себя только `logger.warning` и запись без вердикта.

Порог попыток `MAX_ATTEMPTS = 3` — модульная константа, и `evaluate` обязан брать его оттуда же, а не хардкодить `>= 3`: иначе правка константы разведёт фильтр очереди и потолок повторов.

`pending_count` — `_pending_queryset(account).count()`.

- [ ] **Step 4: Убедиться, что тесты проходят**

Run: `& ".venv\Scripts\python.exe" manage.py test apps.decision.tests_verdicts --parallel 1`
Expected: OK

- [ ] **Step 5: Коммит**

```bash
git add apps/decision/verdicts.py apps/decision/tests_verdicts.py
git commit -m "feat(decision): проход по очереди с бюджетом и лимитом попыток"
```

---

### Task 6: Команда и запуск после цикла

**Files:**
- Create: `apps/decision/management/__init__.py`, `apps/decision/management/commands/__init__.py`
- Create: `apps/decision/management/commands/run_verdicts.py`
- Create: `apps/decision/tests_run_verdicts_command.py`
- Modify: `apps/market_data/management/commands/run_scheduler.py:97-99`
- Test: `apps/market_data/tests_scheduler.py`

**Interfaces:**
- Consumes: `SignalVerdictService.run` из Task 5.
- Produces: команда `manage.py run_verdicts --limit N --account ID`; функция `run_verdicts()` в `run_scheduler.py`.

- [ ] **Step 1: Написать падающий тест**

```python
def test_run_full_cycle_calls_verdict_pass(self):
    with patch('apps.market_data.management.commands.run_scheduler.run_market_data_scheduler', return_value=0), \
         patch('apps.market_data.management.commands.run_scheduler.run_verdicts') as verdicts, \
         patch('apps.market_data.management.commands.run_scheduler.sync_rss'), \
         patch('apps.market_data.management.commands.run_scheduler.backfill_funding'), \
         patch('apps.market_data.management.commands.run_scheduler.maybe_rotate_pairs', return_value=0):
        run_scheduler_cmd.run_full_cycle(force_secondary=True)
    verdicts.assert_called_once()

def test_verdict_failure_does_not_break_cycle(self):
    # Сантехника ловится в run_verdicts, поэтому рвём сервис, а не обёртку.
    # Вызов идёт напрямую в run_full_cycle, а не через call_command: в
    # Command.handle весь цикл обёрнут в try/except, и тест через него
    # проходил бы даже при полностью сломанной обработке ошибки.
    with patch('apps.market_data.management.commands.run_scheduler.run_market_data_scheduler', return_value=0), \
         patch('apps.decision.verdicts.SignalVerdictService.run', side_effect=RuntimeError('сбой')), \
         patch('apps.market_data.management.commands.run_scheduler.sync_rss') as rss, \
         patch('apps.market_data.management.commands.run_scheduler.backfill_funding') as funding, \
         patch('apps.market_data.management.commands.run_scheduler.maybe_rotate_pairs', return_value=0):
        run_scheduler_cmd.run_full_cycle(force_secondary=True)  # не бросает
    rss.assert_called_once()
    funding.assert_called_once()

def test_verdict_pass_runs_before_rss(self):
    # Порядок «данные -> вердикт -> RSS» осознан, но без теста съедет
    # при первой же правке функции.
    order = []
    with patch('apps.market_data.management.commands.run_scheduler.run_market_data_scheduler', return_value=0), \
         patch('apps.market_data.management.commands.run_scheduler.run_verdicts', side_effect=lambda: order.append('verdicts')), \
         patch('apps.market_data.management.commands.run_scheduler.sync_rss', side_effect=lambda: order.append('rss')), \
         patch('apps.market_data.management.commands.run_scheduler.backfill_funding'), \
         patch('apps.market_data.management.commands.run_scheduler.maybe_rotate_pairs', return_value=0):
        run_scheduler_cmd.run_full_cycle(force_secondary=True)
    self.assertEqual(order, ['verdicts', 'rss'])
```

**Тест на сбой обязан проверять, что цикл продолжился.** Без `rss.assert_called_once()` и `funding.assert_called_once()` он проверяет только «не бросило», а это выполняется и тогда, когда проход молча съел весь цикл. Два утверждения превращают его в проверку «сбой в тени не отменил сбор данных».

**Ни один тест здесь не идёт через `call_command`.** `Command.handle` оборачивает `run_full_cycle` в `try/except Exception` (`run_scheduler.py:159-163`), поэтому через него исключение не выйдет наружу ни при каком дефекте. Вызов напрямую — единственный способ проверить саму обработку.

**`memory/scheduler_worker.json` — рабочий файл, тесты не должны его трогать.** `Command.handle` при `NAUTILUS_SCHEDULER_SOURCE=worker` вызывает `register_worker_pid()`, а тот перезаписывает файл запуска текущим PID. Проверено на живой машине: полный прогон `SchedulerTasksTests` оставляет в файле PID тестового раннера, сохраняя исходный как `launcher_pid`. После этого `stop_worker()` сравнивает чужой PID с heartbeat и отказывает в остановке, а `spawn_worker()` считает запуск свежим. Отказ от `call_command` в этих двух тестах закрывает проблему полностью; отдельно патчить `register_worker_pid` не нужно.

- [ ] **Step 2: Убедиться, что тест падает**

Run: `& ".venv\Scripts\python.exe" manage.py test apps.market_data.tests_scheduler.SchedulerTasksTests.test_run_full_cycle_calls_verdict_pass --parallel 1`
Expected: FAIL — `AttributeError: <module ...> does not have the attribute 'run_verdicts'`

Перед коммитом проверить, что тесты не трогают файл запуска:

```
git status --porcelain memory/
```
Expected: пусто. Файл в `.gitignore`, поэтому вместо `git status` допустимо сверить содержимое `memory/scheduler_worker.json` до и после прогона — оно обязано совпасть.

- [ ] **Step 3: Реализовать команду и хук**

`run_scheduler.py`: добавить функцию

```python
def run_verdicts():
    """Теневой проход ИИ по карточкам сигналов. Сбой не роняет цикл."""
    from apps.decision.verdicts import SignalVerdictService
    try:
        result = SignalVerdictService.run()
    except Exception as exc:
        logger.warning("AI verdict pass failed: %s", exc)
        return {}

    if not result.get('enabled'):
        return result
    if result.get('evaluated') or result.get('expired'):
        logger.info("AI verdicts: %s", result)
    # Молчаливо пустой проход — тоже событие: чаще всего это исчерпанный бюджет
    # или отсутствие ключа. Без строки в логе проход выглядит как «работает».
    if result.get('skipped_budget'):
        logger.warning("AI verdicts: budget exhausted, queue is not empty: %s", result)
    return result
```

Вызов — в `run_full_cycle` сразу после `count = run_market_data_scheduler()` и `now_mono = time.monotonic()`.

Логируются три состояния, а не одно. Проход, который ничего не сделал из-за бюджета, обязан оставить след: иначе «тишина в логе» одинаково означает и «очередь пуста», и «бюджет кончился на первой карточке».

Команда `run_verdicts.py`: `--limit` (int, по умолчанию `None`), `--account` (int, по умолчанию `None`); в `handle` резолвить аккаунт через `ExchangeAccount.objects.filter(id=...)`, вызывать `SignalVerdictService.run(account=..., limit=...)`, писать в stdout счётчики; при выключенном флаге — сообщение «Теневой проход ИИ выключен в настройках».

**`--limit` валидируется.** Отрицательное значение отклонить в `add_arguments` или в начале `handle`: `CommandError("Лимит не может быть отрицательным.")`. Иначе `--limit -1` даёт `processed >= limit` на первой карточке, команда печатает нули и «Проход завершён», а оператор решит, что очередь пуста.

**Вывод команды покрывается тестом.** Ручной прогон не воспроизводим в CI, а два пути — выключенный флаг и несуществующий аккаунт — проверяются без сети и без ключа. Отдельный файл `apps/decision/tests_run_verdicts_command.py`, класс на `TestCase`:

```python
class RunVerdictsCommandTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='op', password='x')
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='Op', exchange_id='bybit',
            balance_usdt=Decimal('1000.00'), is_testnet=False, is_active=True,
        )

    def test_disabled_flag_reports_and_exits(self):
        # get_settings() берёт первую строку, а не id=1: правим именно её,
        # иначе тест создал бы вторую настройку и проверял не тот объект
        s = SystemGlobalSettings.get_settings()
        s.ai_verdict_enabled = False
        s.save()
        out = StringIO()
        call_command('run_verdicts', stdout=out)
        self.assertIn('выключен в настройках', out.getvalue())

    def test_unknown_account_raises_command_error(self):
        with self.assertRaises(CommandError):
            call_command('run_verdicts', account=999999, stdout=StringIO())

    def test_negative_limit_is_rejected(self):
        with self.assertRaises(CommandError):
            call_command('run_verdicts', limit=-1, stdout=StringIO())
```

**Проверка лимита идёт до `run()`.** Иначе при выключенном флаге `run` вернёт нули раньше, чем дойдёт до валидации, и тест на отрицательный лимит проверял бы не то. Порядок в `handle`: флаг не проверяется отдельно, сначала валидация аргументов, затем разрешение аккаунта, затем `run`.

**Файл оканчивается переводом строки.** `git diff` помечает отсутствие `\ No newline at end of file`, и линтеры считают это дефектом.

**Логи в `run_verdicts()` — на одном языке.** В файле `run_scheduler.py` все сообщения английские (`Funding backfill failed...`, `Post-RSS knowledge pipeline failed...`), значит и новые должны быть английскими: `"AI verdicts: budget exhausted, queue is not empty: %s"`. Русский текст в логах файла, где всё остальное английское, читается как случайная вставка, а логи — не пользовательский интерфейс, требование «на русском» к ним не относится.

- [ ] **Step 4: Убедиться, что тесты проходят**

Run: `& ".venv\Scripts\python.exe" manage.py test apps.market_data.tests_scheduler apps.decision.tests_run_verdicts_command --parallel 1`
Expected: OK

- [ ] **Step 5: Коммит**

```bash
git add apps/decision/management apps/decision/tests_run_verdicts_command.py apps/market_data/management/commands/run_scheduler.py apps/market_data/tests_scheduler.py
git commit -m "feat(decision): команда run_verdicts и запуск после цикла"
```

---

### Task 7: Статистика: живая с фильтром и теневая

**Files:**
- Create: `apps/execution/verdict_stats.py`
- Modify: `apps/execution/views.py:1493-1550` (удалить `_plan_live_counts` и `_live_profit_factor`, импортировать новые)
- Test: `apps/execution/tests_verdict_stats.py`

**Interfaces:**
- Consumes: `TradeProposal`, `FINAL_OUTCOME_STATUSES`.
- Produces: `count_outcomes(account, *, verdict_filter: str = 'exclude_reject') -> dict` (ключ `(symbol, strategy, timeframe)`); `profit_factor(bucket) -> float | None`; `verdict_counts(account) -> dict`; `shadow_summary(account) -> dict` с ключами `per_link` и `total`.

- [ ] **Step 1: Написать падающий тест**

Вспомогательный метод класса `_finalized(*, r, pnl, decision=None, failure_reason='', strategy='triple_supertrend')`: создаёт `TradeProposal(account=self.account, pair=self.pair, mode='MANUAL', status='EXPIRED', side='LONG', entry_price=100, stop_loss_price=95, take_profit_price=110, size_usd=1000, expires_at=timezone.now(), signal={'strategy': strategy, 'timeframe': '1d'}, outcome_is_final=True, outcome_status='TP_HIT' при pnl > 0 иначе 'SL_HIT', outcome_pnl_usd=pnl, outcome_r=r, outcome_failure_reason=failure_reason)`; при `decision` создаёт `SignalVerdict(proposal=..., account=self.account, decision=decision, pair_symbol=self.pair.symbol, strategy=strategy, timeframe='1d')`. В `setUp` завести `self.key = (self.pair.symbol, 'triple_supertrend', '1d')`.

**`strategy` — параметр, а не константа.** Последний тест сравнивает сводку по двум разным связкам, и ему нужны две группы с разным профит-фактором. С общей стратегией обе группы слились бы в одну.

**`signal` обязателен.** `count_outcomes` группирует по `signal['strategy']` и `signal['timeframe']`, а `TradeProposal.signal` по умолчанию — пустой словарь (`apps/execution/models.py`). Без явного `signal` все карточки попадут в группу `(symbol, 'unknown', '')`, и каждый тест упадёт с `KeyError` на `self.key`. Проверь фактические имена полей исхода в `apps/execution/models.py` (`outcome_failure_reason` — `CharField(max_length=24)`); используй существующие.

```python
class VerdictStatsTests(TestCase):
    def test_reject_is_excluded_from_live_and_counted_in_shadow(self):
        self._finalized(r=1.0, pnl=10, decision='REJECT')
        self._finalized(r=-1.0, pnl=-10, decision='APPROVE')
        live = count_outcomes(self.account)
        shadow = count_outcomes(self.account, verdict_filter='only_reject')
        self.assertEqual(live[self.key]['count'], 1)
        self.assertEqual(shadow[self.key]['count'], 1)

    def test_unavailable_and_missing_verdict_count_as_live(self):
        self._finalized(r=1.0, pnl=10, decision='UNAVAILABLE')
        self._finalized(r=1.0, pnl=10, decision=None)
        self.assertEqual(count_outcomes(self.account)[self.key]['count'], 2)

    def test_unavailable_is_not_counted_as_approved_in_shadow(self):
        # теневое сравнение — только по карточкам, которые ИИ решил
        self._finalized(r=1.0, pnl=10, decision='UNAVAILABLE')
        self._finalized(r=1.0, pnl=10, decision=None)
        self._finalized(r=1.0, pnl=10, decision='APPROVE')
        self.assertEqual(
            count_outcomes(self.account, verdict_filter='only_approve')[self.key]['count'], 1,
        )

    def test_shadow_summary_not_ready_below_thirty(self):
        for _ in range(12):
            self._finalized(r=-1.0, pnl=-10, decision='REJECT')
        summary = shadow_summary(self.account)
        self.assertFalse(summary['total']['ready'])
        self.assertIn('12 из 30', summary['total']['verdict_text'])

    def test_shadow_summary_ready_and_reports_rejects_losing(self):
        # отклонённые: 30 минусов; одобренные: 30 плюсов и 5 мелких минусов
        for _ in range(30):
            self._finalized(r=-1.0, pnl=-10, decision='REJECT')
        for _ in range(30):
            self._finalized(r=1.0, pnl=10, decision='APPROVE')
        for _ in range(5):
            self._finalized(r=-1.0, pnl=-1, decision='APPROVE')
        summary = shadow_summary(self.account)
        self.assertTrue(summary['total']['ready'])
        self.assertEqual(summary['total']['verdict_tone'], 'good')

    def test_shadow_summary_flags_filter_cutting_profit(self):
        # отклонённые прибыльны: 30 плюсов против 5 мелких минусов
        for _ in range(30):
            self._finalized(r=1.0, pnl=10, decision='REJECT')
        for _ in range(5):
            self._finalized(r=-1.0, pnl=-1, decision='REJECT')
        summary = shadow_summary(self.account)
        self.assertTrue(summary['total']['ready'])
        self.assertEqual(summary['total']['verdict_tone'], 'bad')

    def test_duplicates_and_invalid_risk_still_excluded(self):
        self._finalized(r=1.0, pnl=10, decision='REJECT', failure_reason='DUPLICATE')
        self.assertEqual(count_outcomes(self.account, verdict_filter='only_reject'), {})

    def test_alarm_when_rejects_exceed_half_of_verdicts(self):
        for _ in range(8):
            self._finalized(r=-1.0, pnl=-10, decision='REJECT')
        for _ in range(2):
            self._finalized(r=1.0, pnl=10, decision='APPROVE')
        summary = shadow_summary(self.account)
        self.assertTrue(summary['total']['alarm'])
        self.assertEqual(summary['total']['reject_share'], 0.8)

    def test_no_alarm_when_rejects_are_minority(self):
        for _ in range(3):
            self._finalized(r=-1.0, pnl=-10, decision='REJECT')
        for _ in range(7):
            self._finalized(r=1.0, pnl=10, decision='APPROVE')
        self.assertFalse(shadow_summary(self.account)['total']['alarm'])

    def test_all_wins_rejects_are_worst_case_not_unknown(self):
        # У отклонённых нет ни одного убытка: profit_factor вернёт None.
        # Это не «сравнение невозможно», а худший случай фильтра.
        for _ in range(30):
            self._finalized(r=1.0, pnl=10, decision='REJECT')
        summary = shadow_summary(self.account)
        self.assertTrue(summary['total']['ready'])
        self.assertIsNone(summary['total']['rejected_pf'])
        self.assertEqual(summary['total']['verdict_tone'], 'bad')
        self.assertIn('только прибыльные', summary['total']['verdict_text'])

    def test_total_profit_factor_sums_buckets_not_averages_links(self):
        # Связка А: 30 плюсов по 10, убытков нет — своего PF не даёт.
        # Связка Б: один плюс на 1 и один минус на 50 — PF 0,02.
        # Среднее по связкам дало бы 0,02 и «сравнение невозможно»;
        # сумма бакетов даёт 301 / 50 = 6,02 и вердикт «режет заработок».
        for _ in range(30):
            self._finalized(r=1.0, pnl=10, decision='REJECT')
        self._finalized(r=1.0, pnl=1, decision='REJECT', strategy='trend_breakout')
        self._finalized(r=-1.0, pnl=-50, decision='REJECT', strategy='trend_breakout')
        summary = shadow_summary(self.account)
        self.assertEqual(summary['total']['rejected_finished'], 32)
        self.assertEqual(summary['total']['rejected_pf'], 6.02)
        self.assertEqual(summary['total']['verdict_tone'], 'bad')

    def test_approved_only_link_appears_with_zero_rejected(self):
        # Связка есть только среди одобренных: она обязана быть в per_link,
        # иначе задача 8 не сможет единообразно смотреть словарь.
        self._finalized(r=1.0, pnl=10, decision='APPROVE')
        summary = shadow_summary(self.account)
        self.assertIn(self.key, summary['per_link'])
        self.assertEqual(summary['per_link'][self.key]['rejected'], 0)
        self.assertIsNone(summary['per_link'][self.key]['pf'])

    def test_link_with_rejects_but_no_finished_trades_is_still_listed(self):
        # Ради этого случая и вводился rejected_total: ИИ отклонил карточки,
        # ни одна ещё не закрылась. Ключи из одних только групп сделок его
        # потеряли бы, и на экране не было бы «отклонено 3 · завершено 0».
        for _ in range(3):
            self._finalized(r=0.0, pnl=0, decision='REJECT', final=False)
        summary = shadow_summary(self.account)
        self.assertIn(self.key, summary['per_link'])
        self.assertEqual(summary['per_link'][self.key]['rejected'], 0)
        self.assertEqual(summary['per_link'][self.key]['rejected_total'], 3)

    def test_broken_signal_does_not_crash_live_stats(self):
        # Карточка с signal=[] не должна ронять страницу: она открывается
        # каждым запросом, и одна битая строка в архиве её обрушит.
        proposal = self._finalized(r=1.0, pnl=10, decision='REJECT')
        TradeProposal.objects.filter(pk=proposal.pk).update(signal=[])
        stats = count_outcomes(self.account, verdict_filter='only_reject')
        self.assertEqual(stats[('BTC/USDT:USDT', 'unknown', '')]['count'], 1)

    def test_rejected_total_matches_broken_signal_key(self):
        # Ключ отклонённых обязан совпадать с ключом сделки, иначе счётчик
        # «отклонено N» читается нулём именно у битых карточек.
        for _ in range(2):
            proposal = self._finalized(r=1.0, pnl=10, decision='REJECT', final=False)
            TradeProposal.objects.filter(pk=proposal.pk).update(signal=[])
        summary = shadow_summary(self.account)
        self.assertIn(('BTC/USDT:USDT', 'unknown', ''), summary['per_link'])
        self.assertEqual(
            summary['per_link'][('BTC/USDT:USDT', 'unknown', '')]['rejected_total'], 2,
        )

    def test_rejected_total_merges_signal_groups_of_one_link(self):
        # values('proposal__signal') группирует по всему JSON: карточки одной
        # связки с разными прочими ключами сигнала приходят разными строками.
        # Счётчик обязан сложить их, а не перезаписать последней группой.
        first = self._finalized(r=1.0, pnl=10, decision='REJECT', final=False)
        second = self._finalized(r=1.0, pnl=10, decision='REJECT', final=False)
        TradeProposal.objects.filter(pk=first.pk).update(
            signal={'strategy': 'triple_supertrend', 'timeframe': '1d', 'entry_price': 100},
        )
        TradeProposal.objects.filter(pk=second.pk).update(
            signal={'strategy': 'triple_supertrend', 'timeframe': '1d', 'entry_price': 101},
        )
        summary = shadow_summary(self.account)
        self.assertEqual(summary['per_link'][self.key]['rejected_total'], 2)

    def test_rejected_total_excludes_junk_cards(self):
        # Дубли, отказы риска и ошибки исполнения не станут сделками никогда.
        # Если считать их в rejected_total, разница «отклонено − завершено»
        # перестанет означать «ещё в работе» и смешается с мусором.
        for reason in ('DUPLICATE', 'INVALID_RISK', 'EXEC_ERROR'):
            self._finalized(r=0.0, pnl=0, decision='REJECT', final=False,
                            failure_reason=reason)
        self._finalized(r=0.0, pnl=0, decision='REJECT', final=False)
        summary = shadow_summary(self.account)
        self.assertEqual(summary['per_link'][self.key]['rejected_total'], 1)
```

**Два теста обязаны падать при откате реализации — проверь мутацией.** Первый ловит подмену ключа на денормализованные поля вердикта. Второй ловит присваивание вместо накопления в `_rejected_totals`. Без этой проверки правка пройдёт зелёной, будучи неверной: в первом раунде так и случилось — нормализовали `strategy`, тест на битый сигнал проверял только `count_outcomes`, и расхождение ключей осталось незамеченным.

**`_finalized` получает `final=True`.** Тест на связку без завершённых сделок создаёт карточки с `outcome_is_final=False`, а помощник из брифа всегда ставит `True`. Параметр нужен, иначе тест не воспроизведёт случай «отклонено 3, завершено 0»: все три карточки попадут в завершённые, и проверка `rejected == 0` провалится по противоположной причине. При `final=False` занули `outcome_status`, `outcome_pnl_usd` и `outcome_r` — незавершённая карточка не имеет исхода.

- [ ] **Step 2: Убедиться, что тесты падают**

Run: `& ".venv\Scripts\python.exe" manage.py test apps.execution.tests_verdict_stats --parallel 1`
Expected: FAIL — `ModuleNotFoundError: apps.execution.verdict_stats`

- [ ] **Step 3: Реализовать модуль**

`count_outcomes` — тот же запрос, что в текущем `_plan_live_counts`, плюс `'ai_verdict__decision'` в `values_list`. Тело цикла — как в исходной функции (строки 1512–1537 `views.py`), плюс:

```python
if verdict_filter == 'exclude_reject' and decision == 'REJECT':
    continue
if verdict_filter == 'only_reject' and decision != 'REJECT':
    continue
if verdict_filter == 'only_approve' and decision != 'APPROVE':
    continue
```

Три фильтра, а не два. `exclude_reject` — это живая статистика связки: там карточки без вердикта и с `UNAVAILABLE` считаются обычными, потому что сбой ИИ не должен молча уменьшать выборку. Теневое сравнение — другое: там сравниваются ровно две группы, которые ИИ решил, иначе в «одобренные» попадут карточки, которых ИИ не видел, и сравнение покажет разницу между «отклонёнными» и «всеми остальными», а не качество фильтра. Поэтому `shadow_summary` берёт `only_reject` и `only_approve`.

`profit_factor` — как `_live_profit_factor`, перенести без изменений.

`verdict_counts(account)` — `SignalVerdict.objects.filter(account=account).values('decision').annotate(n=Count('id'))`, вернуть словарь `{'APPROVE': n, 'REJECT': n, 'UNAVAILABLE': n}` с нулями по умолчанию.

Сложение бакетов — отдельная функция, чтобы её можно было прочитать и проверить:

```python
def _merge_buckets(buckets) -> dict:
    """Почленное сложение бакетов: сумма денег, а не среднее коэффициентов."""
    merged = {
        'count': 0, 'wins': 0, 'losses': 0, 'breakeven': 0,
        'total_pnl': 0.0, 'total_r': 0.0,
        'gross_win': 0.0, 'gross_loss': 0.0,
    }
    for bucket in buckets:
        for field in merged:
            merged[field] += bucket.get(field) or 0
    return merged
```

`signal` может быть не словарём (битая карточка) — `count_outcomes` уже защищён в исходном теле (`payload = sig if isinstance(sig, dict) else {}`), проверь, что при переносе эта защита не потерялась: без неё одна карточка с `signal=[]` уронит страницу, а страница открывается каждым запросом.

`shadow_summary(account)`:
- `rejected = count_outcomes(account, verdict_filter='only_reject')`, `approved = count_outcomes(account, verdict_filter='only_approve')`.
- `per_link` — ключи из **объединения трёх источников**: `rejected`, `approved` и `_rejected_totals` (одним проходом, без третьего запроса по карточкам): `{'rejected': N, 'rejected_total': M, 'pf': float|None}`, где `N` — `count` из `rejected` (завершённые отклонённые сделки), `M` — сколько сигналов ИИ отклонил по этой связке вообще, `pf = profit_factor(bucket)` по группе отклонённых. Если по связке нет отклонённых, `rejected = 0` и `pf = None`.

**Объединение обязано включать `_rejected_totals`, а не только две группы сделок.** `rejected` и `approved` — словари `count_outcomes`, где лежат **только завершённые** сделки. Связка, у которой ИИ отклонил 50 карточек и ни одна ещё не закрылась, отсутствует в обоих словарях целиком. Если брать ключи только оттуда, эта связка не появится в `per_link` вообще, и на экране не будет ни «отклонено 50», ни «завершено 0» — ровно тот случай, ради которого `rejected_total` и вводился. Ключи: `list(rejected) + [k for k in approved if k not in rejected] + [k for k in rejected_totals if k not in rejected and k not in approved]`.

**Ключ берётся из карточки, а не из полей вердикта.** `SignalVerdict` хранит денормализованные `pair_symbol`/`strategy`/`timeframe`, и кажется естественным сгруппировать по ним — один простой запрос, без join на JSON. Это ошибка. `count_outcomes` строит ключ из `signal` карточки: `(symbol, signal['strategy'] or 'unknown', signal['timeframe'] or '')`. У карточки с битым `signal` (`signal=[]`) таймфрейма в сигнале нет, а в вердикте он настоящий. Ключи расходятся, и `rejected_total` читается нулём именно у тех карточек, ради которых счётчик и вводился. Согласовывать отдельные поля бесполезно: ключ составляется из трёх, достаточно расхождения в одном.

Правильно — **один источник ключа**: `_rejected_totals` берёт символ и `signal` из карточки.

```python
rows = (
    SignalVerdict.objects.filter(account=account, decision='REJECT')
    .values('proposal__pair__symbol', 'proposal__signal')
    .annotate(n=Count('id'))
)
for row in rows:
    payload = row.get('proposal__signal')
    payload = payload if isinstance(payload, dict) else {}
    key = (
        row.get('proposal__pair__symbol') or '',
        str(payload.get('strategy') or 'unknown'),
        str(payload.get('timeframe') or ''),
    )
    totals[key] = totals.get(key, 0) + int(row.get('n') or 0)
```

**Накопление, а не присваивание.** `values('proposal__signal')` группирует по всему JSON целиком, а не по двум полям внутри него. Две карточки одной связки с разными остальными ключами сигнала (например разный `entry_price` в снимке) приходят разными строками с одинаковым `(sym, strategy, tf)`. `totals[key] = n` потеряло бы все группы кроме последней; нужно `totals.get(key, 0) + n`.

Защита `isinstance(payload, dict)` здесь так же обязательна, как в `count_outcomes`: карточка с `signal=[]` роняет и этот запрос.

**`rejected` и `rejected_total` — разные числа, и путать их нельзя.** `rejected` — это сделки с завершённым исходом, они идут в профит-фактор. `rejected_total` — все отклонённые карточки, включая те, что ещё не завершились. На экране нужны оба: «отклонено: 50, завершено: 12» читается однозначно, а «отклонено: 12» рядом со строкой «живых сделок: 3» создаёт ложное впечатление, что ИИ отклонил всего двенадцать сигналов.

**`rejected_total` исключает те же три причины, что и `count_outcomes`.** Разница `M − N` обязана означать ровно «ещё не завершились». Если считать все отклонённые подряд, туда попадут дубли, отказы риска и ошибки исполнения — карточки, которые в профит-фактор не войдут никогда. На рабочей базе таких 68 из 290. Тогда «отклонено 50 · завершено 12» оператор прочитает как «38 в работе», хотя часть из них — мусор, который не закроется. Запрос получает то же исключение:

```python
.exclude(proposal__outcome_failure_reason__in=('DUPLICATE', 'INVALID_RISK', 'EXEC_ERROR'))
```

`M` берётся одним запросом, а не на связку.
- `total` — суммы по всем связкам: `rejected_finished`, `approved_finished`, `rejected_pf`, `approved_pf`, `ready = rejected_finished >= 30`, `verdict_text`, `verdict_tone`, плюс `reject_share` и `alarm` из `verdict_counts(account)`: `decided = APPROVE + REJECT`, `reject_share = round(REJECT / decided, 2)` или `0.0` при `decided == 0`, `alarm = decided >= 10 and reject_share > 0.5`. Порог в 10 решённых карточек нужен, чтобы две отклонённые из двух не поднимали тревогу.

**Сводный профит-фактор складывается по бакетам, а не усредняется по связкам.** `rejected_finished` — сумма `count` по связкам, `rejected_pf = profit_factor(суммарный_бакет)`, где суммарный бакет — почленное сложение `gross_win` и `gross_loss` по всем связкам, и только потом деление. Усреднение готовых PF — грубая ошибка: связка с одной сделкой и PF 300 уравняется в весе со связкой на сто сделок, и сводка покажет прибыльный фильтр там, где он убыточен. Готовые `profit_factor(bucket)` по каждой связке остаются только в `per_link`, для разбора. Бакеты обеих групп берутся из одного прохода по `count_outcomes`: `rejected` и `approved` — уже готовые словари, складывать нужно их значения, а не пересчитывать запрос.

Правило текста. Порядок проверок важен, и он выведен из арифметики, а не из вкуса:

- `not ready` → `verdict_text = f"Тень: {n} из 30 отклонённых сделок завершено. Данных для вывода о фильтре пока нет."`, `verdict_tone = 'muted'`.
- `ready` и `rejected_pf is None` → у отклонённых нет ни одной убыточной сделки, значит фильтр отбрасывает только прибыль. `"Фильтр отклоняет только прибыльные сделки: убыточных среди отклонённых нет."`, `'bad'`. Эта ветка обязана стоять **до** любых сравнений: `profit_factor` возвращает `None` именно при нулевом валовом убытке, и трактовать это как «сравнение невозможно» — значит назвать худший случай фильтра неопределённостью.
- `ready` и `rejected_pf > 1.2` → `"Фильтр отклоняет прибыльные сделки: профит-фактор отклонённых {rejected_pf}. Он режет заработок."`, `'bad'`. Проверка идёт до проверки на `approved_pf is None`: убыточность отклонённой группы видна и без второй группы, а `test_shadow_summary_flags_filter_cutting_profit` состоит только из отклонённых карточек — при обратном порядке тест получил бы «Сравнение невозможно» вместо «режет заработок».
- `ready` и `approved_pf is None` → `"Сравнение невозможно: среди одобренных ещё нет убыточных сделок."`, `'muted'`.
- `ready` и `rejected_pf < 1.0` и `approved_pf >= 1.2` → `"Фильтр помогает: отклонённые PF {rejected_pf} против одобренных {approved_pf}."`, `'good'`.
- иначе → `"Разница между группами не выражена: отклонённые PF {rejected_pf}, одобренные PF {approved_pf}."`, `'warn'`. Сюда попадают случаи вроде «отклонённые 1,1 против одобренных 1,15»: разница есть, но она внутри шума, и объявлять её пользой фильтра нельзя.

В `views.py` заменить `_plan_live_counts`/`_live_profit_factor` на импорт `count_outcomes as _plan_live_counts` и `profit_factor as _live_profit_factor` — вызовы на строках 2445 и 2479 не меняются.

- [ ] **Step 4: Убедиться, что тесты проходят и старая статистика не сломалась**

Run: `& ".venv\Scripts\python.exe" manage.py test apps.execution.tests_verdict_stats apps.execution.tests_signals apps.execution.tests_outcomes --parallel 1`
Expected: OK

- [ ] **Step 5: Коммит**

```bash
git add apps/execution/verdict_stats.py apps/execution/tests_verdict_stats.py apps/execution/views.py
git commit -m "feat(execution): живая статистика с фильтром вердикта и теневая сводка"
```

---

### Task 8: Блок «Рабочий набор» — теневые счётчики

**Files:**
- Modify: `apps/execution/views.py` (около 2445–2500)
- Modify: `templates/signals_desk.html:338-399`
- Test: `apps/execution/tests_signals.py`

**Interfaces:**
- Consumes: `shadow_summary` из Task 7; `SignalVerdictService.is_configured`, `pending_count` из Tasks 4–5.
- Produces: ключи контекста `plan_rows[*].ai_rejected`, `plan_rows[*].ai_rejected_total`, `plan_rows[*].ai_rejected_pf`, `ai_shadow` (словарь `total`), `ai_configured` (bool), `ai_pending` (int).

- [ ] **Step 1: Написать падающий тест**

`setUp` класса: пользователь, счёт, `TradingPair`, `SignalPlanLink(pair=..., strategy='triple_supertrend', timeframe='1d', is_enabled=True)`, `self.client.force_login(self.user)`. Карточка для счётчиков — `TradeProposal(account=self.account, pair=self.pair, mode='MANUAL', status='EXPIRED', side='LONG', entry_price=100, stop_loss_price=95, take_profit_price=110, size_usd=1000, expires_at=timezone.now(), outcome_is_final=True, outcome_status='SL_HIT', outcome_pnl_usd=-10, outcome_r=-1.0, signal={'strategy': 'triple_supertrend', 'timeframe': '1d'})` плюс `SignalVerdict(proposal=..., account=self.account, decision='REJECT', pair_symbol=self.pair.symbol, strategy='triple_supertrend', timeframe='1d')`.

```python
class PlanShadowStatsTests(TestCase):
    @patch('apps.decision.verdicts.SignalVerdictService.is_configured', return_value=False)
    def test_plan_block_shows_shadow_counters(self, _configured):
        # карточка с REJECT и завершённым исходом по первой связке плана
        response = self.client.get('/signals/', {'account_id': self.account.id})
        self.assertContains(response, 'Тень: 1 из 30')
        row = response.context['plan_rows'][0]
        self.assertEqual(row['ai_rejected'], 1)
        self.assertEqual(row['ai_rejected_total'], 1)

    @patch('apps.decision.verdicts.SignalVerdictService.is_configured', return_value=False)
    def test_plan_block_says_ai_not_configured(self, _configured):
        response = self.client.get('/signals/', {'account_id': self.account.id})
        self.assertContains(response, 'ИИ не настроен')
        self.assertFalse(response.context['ai_configured'])
```

- [ ] **Step 2: Убедиться, что тест падает**

Run: `& ".venv\Scripts\python.exe" manage.py test apps.execution.tests_signals.PlanShadowStatsTests.test_plan_block_shows_shadow_counters --parallel 1`
Expected: FAIL — `KeyError: 'ai_rejected'`

- [ ] **Step 3: Собрать контекст и разметку**

В `signals_desk_view` рядом с `live_counts`: `ai_shadow = shadow_summary(account)`. Отдельный запрос по отклонённым не нужен — `ai_shadow['per_link']` уже содержит их. Ленивый импорт `from apps.decision.verdicts import SignalVerdictService` для `ai_configured = SignalVerdictService.is_configured()` и `ai_pending = SignalVerdictService.pending_count(account)`; оба в `try/except`, при ошибке `False`/`0`.

В `plan_rows.append` добавить `'ai_rejected': int((ai_shadow['per_link'].get(key) or {}).get('rejected') or 0)`, `'ai_rejected_total': int((ai_shadow['per_link'].get(key) or {}).get('rejected_total') or 0)` и `'ai_rejected_pf': (ai_shadow['per_link'].get(key) or {}).get('pf')`, где `key = (link.pair.symbol, link.strategy, link.timeframe)`.

Шаблон: после колонки «Живых сделок» — колонка «ИИ отклонил» с ячейкой `{{ row.ai_rejected_total }}{% if row.ai_rejected %}<span class="ds-muted"> · завершено {{ row.ai_rejected }}</span>{% endif %}{% if row.ai_rejected_pf %} · PF {{ row.ai_rejected_pf }}{% endif %}`, пустое состояние «нет».

Два числа, а не одно: «отклонено 50 · завершено 12» показывает и объём работы фильтра, и вес доказательства. Одно число заставило бы оператора гадать, о чём оно.

**`<th>` тоже добавляется.** В шапке таблицы сейчас восемь колонок (`templates/signals_desk.html:344-351`), и без нового `<th>` заголовки съедут на одну ячейку относительно строк: «Живых сделок» встанет над колонкой ИИ, и оператор прочитает числа не под теми подписями. Порядок: `<th>Живых сделок</th>`, затем `<th>ИИ отклонил</th>`, затем `<th>Гейт</th>` — и точно так же в `<tbody>`. Над таблицей — строка состояния, и она показывает состояние данных всегда, независимо от ключа: бейдж `ai_shadow.total.verdict_text` с классом по `ai_shadow.total.verdict_tone`. Дополнительно: при `not ai_configured` — бейдж `ds-badge-muted` «ИИ не настроен: нет ключа провайдера»; если `ai_configured and ai_pending` — бейдж «Без вердикта ИИ: {{ ai_pending }}»; если `ai_shadow.total.alarm` — бейдж `ds-badge-warn` «ИИ отклоняет больше половины сигналов: {{ ai_shadow.total.reject_share|floatformat:2 }}».

Счётчик теней не прячется за отсутствием ключа: он говорит о состоянии данных, а бейдж настройки — о состоянии конфигурации. Иначе на счёте без ключа оператор не увидит, сколько отклонённых сделок уже накопилось.

- [ ] **Step 4: Убедиться, что тесты проходят**

Run: `& ".venv\Scripts\python.exe" manage.py test apps.execution.tests_signals --parallel 1`
Expected: OK

- [ ] **Step 5: Коммит**

```bash
git add apps/execution/views.py templates/signals_desk.html apps/execution/tests_signals.py
git commit -m "feat(execution): теневые счётчики ИИ в блоке рабочего набора"
```

---

### Task 9: Колонка вердикта в радаре

**Files:**
- Modify: `apps/execution/views.py` (2133–2139 запрос, 2322–2336 `_append_live_scan`)
- Modify: `templates/signals_desk.html:1055-1120`
- Test: `apps/execution/tests_signals.py`

**Interfaces:**
- Consumes: `SignalVerdict` через `matched_prop.ai_verdict`.
- Produces: `live_scans[*].ai` — `None` либо словарь `{'state', 'label', 'reasoning', 'confidence'}`.

- [ ] **Step 1: Написать падающий тест**

`setUp` класса: пользователь, счёт, `TradingPair`, `SignalPlanLink(pair=..., strategy='triple_supertrend', timeframe='1d')`, `RadarSnapshot(account=..., pair=..., strategy_mode='WATCHLIST', scan_payload={'links': [{'strategy': 'triple_supertrend', 'timeframe': '1d', 'action': 'LONG', 'signal_at': ...}]})`, `self.client.force_login(self.user)`. Карточку `setUp` **не создаёт** — второй тест проверяет радар без неё. Помощник `_make_card()` создаёт `TradeProposal(account=self.account, pair=self.pair, mode='MANUAL', status='PENDING', side='LONG', entry_price=100, stop_loss_price=95, take_profit_price=110, size_usd=1000, expires_at=timezone.now() + timedelta(hours=4), signal={'strategy': 'triple_supertrend', 'timeframe': '1d'})` и `SignalVerdict(proposal=..., account=self.account, decision='REJECT', reasoning='Вход против режима', pair_symbol=self.pair.symbol, strategy='triple_supertrend', timeframe='1d')`; вызывается только в первом тесте.

```python
class RadarVerdictColumnTests(TestCase):
    def test_radar_row_shows_verdict_only_with_current_card(self):
        self._make_card()  # карточка PENDING по связке с вердиктом REJECT
        response = self.client.get('/signals/', {
            'account_id': self.account.id, 'radar_strategy': 'WATCHLIST', 'radar_tf': 'ALL',
        })
        row = next(r for r in response.context['live_scans'] if r['ai'])
        self.assertEqual(row['ai']['label'], 'не входи')
        self.assertContains(response, 'не входи')

    def test_radar_row_without_card_has_no_verdict(self):
        response = self.client.get('/signals/', {
            'account_id': self.account.id, 'radar_strategy': 'WATCHLIST', 'radar_tf': 'ALL',
        })
        self.assertTrue(all(r['ai'] is None for r in response.context['live_scans']))
```

- [ ] **Step 2: Убедиться, что тест падает**

Run: `& ".venv\Scripts\python.exe" manage.py test apps.execution.tests_signals.RadarVerdictColumnTests.test_radar_row_shows_verdict_only_with_current_card --parallel 1`
Expected: FAIL — `KeyError: 'ai'`

- [ ] **Step 3: Добавить вердикт в строку радара**

В запрос `raw_proposals` добавить `.select_related('ai_verdict')`. В `_append_live_scan` собрать вердикт так, чтобы отсутствие связи не бросало исключение:

```python
verdict = None
if matched_prop is not None:
    try:
        verdict = matched_prop.ai_verdict
    except ObjectDoesNotExist:
        verdict = None
```

`ObjectDoesNotExist` — из `django.core.exceptions`. `getattr(matched_prop, 'ai_verdict', None)` тоже работает, но полагается на то, что у обратной связи один-к-одному `RelatedObjectDoesNotExist` наследует `AttributeError`; явный `try` не ломается, если это когда-нибудь изменится.

Положить `'ai'` в словарь строки: `None`, если карточки или вердикта нет; иначе `{'state': decision.lower(), 'label': {...}[decision], 'reasoning': reasoning, 'confidence': confidence}` с метками `APPROVE → 'входи'`, `REJECT → 'не входи'`, `UNAVAILABLE → 'нет ответа'`.

Шаблон: четвёртая колонка «ИИ». Пусто → «нет карточки»; `UNAVAILABLE` → бейдж «нет ответа» с `title` из `reasoning`; иначе бейдж с меткой, `title` из `reasoning` и уверенностью.

**`<th>` добавляется в шапку.** В радаре сейчас три колонки (`templates/signals_desk.html:1057-1061`). Без четвёртого `<th>` подписи съедут на ячейку, и «Сигнал, время и оценка» встанет над колонкой ИИ. Проверь и `<td colspan>`, если такие есть в таблице.

- [ ] **Step 4: Убедиться, что тесты проходят**

Run: `& ".venv\Scripts\python.exe" manage.py test apps.execution.tests_signals --parallel 1`
Expected: OK

- [ ] **Step 5: Коммит**

```bash
git add apps/execution/views.py templates/signals_desk.html apps/execution/tests_signals.py
git commit -m "feat(execution): колонка вердикта ИИ в радаре"
```

---

### Task 10: Живая проверка и документация

**Files:**
- Modify: `D:\Рабочие файлы\Obsidian\Nautilus\Nautilus торговый терминал\Changelog\2026-12.md`
- Modify: `...\Работы\01 — Сделано.md`, `...\Работы\02 — В работе.md`, `...\Обзор страниц\02 — Сигналы.md`

- [ ] **Step 1: Полный прогон тестов**

Run: `& ".venv\Scripts\python.exe" manage.py test apps.decision apps.execution apps.market_data apps.strategies --parallel 1`
Expected: OK, ни одного FAIL.

- [ ] **Step 2: Включить флаг на рабочей базе и прогнать проход без ключа**

Run: `& ".venv\Scripts\python.exe" manage.py shell -c "from apps.accounts.models import SystemGlobalSettings as S; s=S.get_settings(); s.ai_verdict_enabled=True; s.save()"`
Run: `& ".venv\Scripts\python.exe" manage.py run_verdicts --account 20 --limit 1`
Expected: `unavailable == 1`, карточка получила вердикт `UNAVAILABLE` с текстом про ключ, исключений нет.

**`--account 20` обязателен.** Без него проход идёт по всем счетам, и проверка исправности задевает чужие очереди. На рабочей базе один счёт, но привычка «проверять без ограничения» однажды сработает там, где счетов несколько.

**Проход заодно проставит `TOO_OLD` старым карточкам — это ожидаемо, но запись настоящая.** Очередь не фильтруется по статусу, и карточки старше семи дней получат терминальный `UNAVAILABLE`. Так и задумано: такие карточки всё равно не должны оцениваться, а без отметки они висели бы в очереди вечно. Но перед прогоном полезно знать, сколько их: `manage.py shell -c "from apps.execution.models import TradeProposal as P; from django.utils import timezone; from datetime import timedelta; print(P.objects.filter(mode='MANUAL', created_at__lt=timezone.now()-timedelta(days=7)).count())"`. Если число большое, бюджет в 60 секунд оборвёт проход на середине, и остаток доедет следующим циклом — это нормальный ход, а не сбой.

**Затем флаг обязательно выключить обратно:**

Run: `& ".venv\Scripts\python.exe" manage.py shell -c "from apps.accounts.models import SystemGlobalSettings as S; s=S.get_settings(); s.ai_verdict_enabled=False; s.save()"`

Причина строгая. По проекту `UNAVAILABLE` после трёх попыток терминален: карточка уходит из очереди навсегда. Если оставить флаг включённым без ключа, каждый цикл будет штамповать `UNAVAILABLE` по всем карточкам, и к моменту появления ключа вся история окажется испорченной — оценённых карточек не будет ни одной, а теневую статистику собирать будет не на чем. Поэтому проверка идёт с `--limit 1` (одна карточка, не пять), и флаг возвращается в `False`. Включать его — отдельное решение в момент, когда ключ появится.

Ту же мысль записать в проектном документе рядом с настройками: `ai_verdict_enabled` остаётся `False` до появления ключа, проверка исправности не является основанием включать проход.

- [ ] **Step 3: Проверить страницу в браузере Orca**

Открыть `http://127.0.0.1:8000/signals/?account_id=20&radar_strategy=WATCHLIST&radar_tf=ALL`, снять скриншот и убедиться: в блоке набора виден бейдж «ИИ не настроен: нет ключа провайдера», в радаре колонка «ИИ» показывает «нет карточки» либо «нет ответа», консоль браузера чистая.

- [ ] **Step 4: Записать в Obsidian**

Changelog — запись «Теневой вердикт ИИ по сигналам» с типом `feat`, тем что и зачем, как проверено и коммитами. «Сделано» — строка про теневой проход. «В работе» — пункт «Накопить 30 завершённых отклонённых сделок» с оговоркой, что без ключа провайдера качество не проверяется. «Сигналы» — описание колонки и бейджей.

- [ ] **Step 5: Коммит**

```bash
git add -A
git commit -m "docs: теневой вердикт ИИ в базе знаний"
```

---

## Проверка плана против проекта

- Модель вердикта и провенанс — Task 2, 4.
- Метрики на момент сигнала — Task 1, 3.
- Бюджет прохода и лимит карточек — Task 5.
- Отказ как `UNAVAILABLE`, не как отказ во входе — Task 4, 7.
- Один вердикт на карточку — Task 2 (`OneToOne`), Task 4 (`update_or_create`).
- Запуск после цикла и команда — Task 6.
- Живая статистика без `REJECT` — Task 7.
- Теневая статистика по счёту и порог 30 — Task 7, 8.
- Сигнал тревоги «отклоняет больше половины» — Task 7, 8.
- Колонка радара только по текущей карточке — Task 9.
- Работа без ключа — Task 4, 5, 6, 10.
