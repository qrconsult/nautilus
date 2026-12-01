# Рабочий набор: реализация

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Сузить работу терминала до 12 проверенных бэктестом связок «пара + стратегия + таймфрейм» и копить по ним живые исходы, не ослабляя защиту реальных денег.

**Architecture:** Рабочий набор хранится отдельной моделью `SignalPlanLink`. Новый режим `WATCHLIST` в резолвере читает связки пары из плана и возвращает сигналы только по ним; планировщик, радар и терминал получают это без изменений в своих циклах. Флаг `ExchangeAccount.research_only` разделяет «создавать карточки» и «пускать в LIVE», чтобы исследовательский аккаунт собирал статистику, но не мог торговать деньгами.

**Tech Stack:** Django 5, SQLite, Django TestCase, Django templates (без JavaScript для нового блока).

**Spec:** `docs/superpowers/specs/2026-12-01-working-set-design.md`

## Global Constraints

- Ответы, комментарии в коде, тексты интерфейса и документация — на русском, без иероглифов и emoji.
- Риск 1 % на сделку не менять. Лимит карточек, лимит пар по ликвидности, сбор свечей `1h`/`4h` не трогать.
- `allow_live_trading`, `ResearchGate` на исполнении и `RiskGuard` не ослаблять ни при каких условиях.
- Режим `WATCHLIST` — дополнение, а не замена: остальные значения `strategy_mode` работают как раньше.
- Запуск тестов (из корня worktree, `PYTHONPATH` обязателен, своего `.venv` в worktree нет):

```powershell
$env:PYTHONPATH=(Get-Location).Path
& "D:\qrconsult_backup\nautilus\.venv\Scripts\python.exe" manage.py test <label> -v 2 --parallel 1
```

- Миграции применять к рабочей базе только через `manage.py migrate` с `$env:DATABASE_PATH="D:/qrconsult_backup/nautilus/db.sqlite3"`.
- PowerShell `Add-Content`/`Out-File` без `-Encoding utf8` портит кириллицу. Файлы создавать инструментом записи, не через `Out-File`.

## Review Focus

Проверить, что эти условия не ломают программу (у каждого ниже есть тест в своём задании):

1. Пара, которой нет в плане, — `evaluate_active_strategy` возвращает HOLD, а не падает с исключением.
2. План пуст (ни одной включённой связки) — цикл идёт, `required_candle_timeframes` возвращает непустой кортеж, сбор свечей не прекращается.
3. Связка указывает на пару другого аккаунта — она не срабатывает для этого аккаунта.
4. Аккаунт без флага `research_only` — гейт блокирует карточку как раньше; флаг не протекает на другие аккаунты.
5. Неизвестная стратегия в связке (опечатка в админке) — связка пропускается, остальные работают.

---

### Task 1: Модель рабочей связки и флаг исследовательского аккаунта

**Files:**
- Modify: `apps/strategies/models.py` (после `PairRanking`, в конец файла)
- Modify: `apps/exchanges/models.py:22` (рядом с `is_testnet`)
- Modify: `apps/accounts/models.py:19-30` (`STRATEGY_MODE_CHOICES`)
- Create: `apps/strategies/migrations/0014_signalplanlink.py`
- Create: `apps/exchanges/migrations/0008_exchangeaccount_research_only.py`
- Create: `apps/accounts/migrations/0023_alter_systemglobalsettings_strategy_mode.py`
- Test: `apps/strategies/tests_watchlist.py`

**Interfaces:**
- Consumes: `TradingPair` из `apps.exchanges.models`.
- Produces: модель `SignalPlanLink` с полями `pair` (FK), `strategy: str`, `timeframe: str`, `priority: int`, `is_enabled: bool`, `note: str`, `created_at`, `updated_at`; `unique_together = ('pair', 'strategy', 'timeframe')`, `ordering = ('priority', 'id')`, `related_name='signal_plan_links'`. Поле `ExchangeAccount.research_only: bool` (default `False`). Значение `'WATCHLIST'` в `SystemGlobalSettings.STRATEGY_MODE_CHOICES` с подписью `Рабочий набор — только связки из плана`.

- [ ] **Step 1: Написать падающие тесты**

Файл `apps/strategies/tests_watchlist.py`:

```python
from decimal import Decimal

from django.test import TestCase

from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.strategies.models import SignalPlanLink


class SignalPlanLinkModelTests(TestCase):
    def setUp(self):
        self.account = ExchangeAccount.objects.create(
            name='Research', exchange_id='binance',
            balance_usdt=Decimal('0'), is_testnet=False,
        )
        self.pair = TradingPair.objects.create(
            symbol='BTC/USDT:USDT', exchange=self.account, base_asset='BTC',
        )

    def test_duplicate_link_is_rejected(self):
        SignalPlanLink.objects.create(
            pair=self.pair, strategy='trend_breakout', timeframe='1d',
        )
        with self.assertRaises(Exception):
            SignalPlanLink.objects.create(
                pair=self.pair, strategy='trend_breakout', timeframe='1d',
            )

    def test_ordering_puts_lower_priority_first(self):
        SignalPlanLink.objects.create(
            pair=self.pair, strategy='volatility_squeeze', timeframe='12h', priority=10,
        )
        SignalPlanLink.objects.create(
            pair=self.pair, strategy='trend_breakout', timeframe='1d', priority=0,
        )
        self.assertEqual(
            [link.strategy for link in SignalPlanLink.objects.all()],
            ['trend_breakout', 'volatility_squeeze'],
        )

    def test_account_is_research_only_by_default_false(self):
        self.assertFalse(self.account.research_only)
```

- [ ] **Step 2: Убедиться, что тесты падают**

Run: `manage.py test apps.strategies.tests_watchlist -v 2`
Expected: FAIL — `ImportError: cannot import name 'SignalPlanLink'`.

- [ ] **Step 3: Добавить модель**

В `apps/strategies/models.py` в конец файла — класс `SignalPlanLink` с `verbose_name = 'Рабочая связка'`, `verbose_name_plural = 'Рабочие связки'`, полями и `Meta` из блока Interfaces. `__str__` возвращает `f"{self.pair.symbol} {self.strategy} ({self.timeframe})"`.

В `apps/exchanges/models.py` после `is_testnet` добавить:

```python
research_only = models.BooleanField(
    default=False,
    help_text=(
        "Исследовательский аккаунт: карточки сигналов создаются без "
        "research-гейта, исполнение всегда PAPER. LIVE для него запрещён."
    ),
)
```

В `apps/accounts/models.py` в `STRATEGY_MODE_CHOICES` последним элементом перед закрывающей скобкой:

```python
('WATCHLIST', 'Рабочий набор — только связки из плана'),
```

- [ ] **Step 4: Создать миграции**

Run: `manage.py makemigrations strategies exchanges accounts`
Expected: три новые миграции. Если Django предложит имена с суффиксами — переименовать в `0014_signalplanlink.py`, `0008_exchangeaccount_research_only.py`, `0023_alter_systemglobalsettings_strategy_mode.py`.

- [ ] **Step 5: Прогнать тесты**

Run: `manage.py test apps.strategies.tests_watchlist -v 2`
Expected: PASS, 3 теста.

- [ ] **Step 6: Коммит**

```bash
git add apps/strategies/models.py apps/exchanges/models.py apps/accounts/models.py \
  apps/strategies/migrations/0014_signalplanlink.py \
  apps/exchanges/migrations/0008_exchangeaccount_research_only.py \
  apps/accounts/migrations/0023_alter_systemglobalsettings_strategy_mode.py \
  apps/strategies/tests_watchlist.py
git commit -m "feat(research): модель рабочей связки и флаг исследовательского аккаунта"
```

---

### Task 2: Резолвер учит режим WATCHLIST

**Files:**
- Create: `apps/strategies/watchlist.py`
- Modify: `apps/strategies/resolver.py:83-117` (ветка в `_builtin_strategies`), `:296-354` (`evaluate_active_strategy_multitf`), `:357-369` (`required_candle_timeframes`)
- Test: `apps/strategies/tests_watchlist.py` (дополнить)

**Interfaces:**
- Consumes: `SignalPlanLink` из Task 1.
- Produces:
  - `watchlist.enabled_links(account) -> list[SignalPlanLink]` — включённые связки аккаунта, отсортированные по `priority`, `id`; кэшируется в `_active_cache()` под ключом `('watchlist', account.id)`.
  - `watchlist.links_for_symbol(account, symbol) -> list[SignalPlanLink]` — подмножество по символу пары.
  - `watchlist.plan_timeframes(account) -> tuple[str, ...]` — уникальные таймфреймы включённых связок в порядке `('1h', '4h', '12h', '1d')`; при пустом плане `('1h', '4h')`.
  - `watchlist.PLAN_STRATEGY_LABELS: dict[str, str]` — русские подписи: `trend_breakout` → `Пробой канала`, `triple_supertrend` → `Triple SuperTrend`, `volatility_squeeze` → `Сжатие волатильности`, `mean_reversion` → `Возврат к среднему`.
  - `required_candle_timeframes(strategy_mode, account=None) -> tuple[str, ...]` — у функции появляется необязательный `account`.

- [ ] **Step 1: Написать падающие тесты**

Дополнить `apps/strategies/tests_watchlist.py`:

```python
from unittest.mock import patch

from apps.strategies.resolver import (
    evaluate_active_strategy,
    evaluate_active_strategy_multitf,
    required_candle_timeframes,
)
from apps.strategies.watchlist import enabled_links, plan_timeframes


class WatchlistResolverTests(TestCase):
    def setUp(self):
        self.account = ExchangeAccount.objects.create(
            name='Research', exchange_id='binance',
            balance_usdt=Decimal('0'), is_testnet=False,
        )
        self.btc = TradingPair.objects.create(
            symbol='BTC/USDT:USDT', exchange=self.account, base_asset='BTC',
        )
        self.doge = TradingPair.objects.create(
            symbol='DOGE/USDT:USDT', exchange=self.account, base_asset='DOGE',
        )
        SignalPlanLink.objects.create(
            pair=self.btc, strategy='trend_breakout', timeframe='1d', priority=0,
        )
        SignalPlanLink.objects.create(
            pair=self.btc, strategy='triple_supertrend', timeframe='1d', priority=5,
        )
        SignalPlanLink.objects.create(
            pair=self.doge, strategy='volatility_squeeze', timeframe='12h', priority=10,
        )

    def test_plan_timeframes_returns_link_timeframes(self):
        self.assertEqual(plan_timeframes(self.account), ('12h', '1d'))

    def test_plan_timeframes_is_not_empty_without_links(self):
        SignalPlanLink.objects.all().delete()
        self.assertEqual(plan_timeframes(self.account), ('1h', '4h'))

    def test_required_candle_timeframes_watchlist_uses_account(self):
        self.assertEqual(
            required_candle_timeframes('WATCHLIST', account=self.account),
            ('12h', '1d'),
        )

    def test_links_are_scoped_to_account(self):
        other = ExchangeAccount.objects.create(
            name='Other', exchange_id='bybit', is_testnet=True,
        )
        self.assertEqual(enabled_links(other), [])

    @patch('apps.strategies.services.TrendBreakoutStrategy.analyze')
    def test_watchlist_returns_link_strategy_with_its_timeframe(self, mock_analyze):
        mock_analyze.return_value = {
            'action': 'LONG', 'strategy': 'trend_breakout', 'timeframe': '1d',
            'entry_price': 100.0, 'stop_loss': 95.0, 'take_profit': 110.0,
        }
        res = evaluate_active_strategy(
            self.btc, self.account, timeframe='1h', strategy_mode='WATCHLIST',
        )
        self.assertEqual(res['action'], 'LONG')
        self.assertEqual(res['timeframe'], '1d')

    def test_pair_outside_plan_returns_hold(self):
        stranger = TradingPair.objects.create(
            symbol='XRP/USDT:USDT', exchange=self.account, base_asset='XRP',
        )
        res = evaluate_active_strategy(
            stranger, self.account, strategy_mode='WATCHLIST',
        )
        self.assertEqual(res['action'], 'HOLD')

    def test_unknown_strategy_in_plan_is_skipped(self):
        SignalPlanLink.objects.create(
            pair=self.doge, strategy='no_such_strategy', timeframe='1d', priority=0,
        )
        res = evaluate_active_strategy(
            self.doge, self.account, strategy_mode='WATCHLIST',
        )
        self.assertIn(res['action'], ('HOLD', 'LONG', 'SHORT'))

    def test_multitf_watchlist_returns_single_evaluation_without_matrix(self):
        res = evaluate_active_strategy_multitf(
            self.doge, self.account, strategy_mode='WATCHLIST',
        )
        self.assertEqual(res['tf_matrix'], [])
        self.assertEqual(res['evals_by_tf'], {})

    @patch('apps.strategies.resolver.StrategyStudioService.get_active_strategy')
    def test_watchlist_takes_precedence_over_custom_studio_recipe(self, mock_active):
        mock_active.return_value = {
            'id': 'custom_x', 'name': 'Custom', 'builtin': False, 'timeframe': '4h',
        }
        res = evaluate_active_strategy(
            self.btc, self.account, strategy_mode='WATCHLIST',
        )
        self.assertNotEqual(res.get('source'), 'studio')
```

- [ ] **Step 2: Убедиться, что тесты падают**

Run: `manage.py test apps.strategies.tests_watchlist -v 2`
Expected: FAIL — `ModuleNotFoundError: No module named 'apps.strategies.watchlist'`.

- [ ] **Step 3: Создать `apps/strategies/watchlist.py`**

Файл содержит `PLAN_STRATEGY_LABELS` из Interfaces и три функции. `enabled_links` сначала смотрит в `_active_cache()`, затем запрашивает `SignalPlanLink.objects.filter(pair__exchange=account, is_enabled=True).select_related('pair').order_by('priority', 'id')`. `plan_timeframes` фильтрует по порядку `('1h', '4h', '12h', '1d')` и возвращает `('1h', '4h')`, если план пуст.

- [ ] **Step 4: Добавить ветку WATCHLIST в `_builtin_strategies`**

В `apps/strategies/resolver.py` перед `return []` в конце `_builtin_strategies`:

```python
if strategy_mode == 'WATCHLIST':
    from apps.strategies.watchlist import links_for_symbol

    items: list[tuple[object, str]] = []
    for link in links_for_symbol(account, symbol):
        tf_link = link.timeframe
        if link.strategy == 'trend_breakout':
            strat = TrendBreakoutStrategy(tf_link)
        elif link.strategy == 'triple_supertrend':
            strat = TripleSuperTrendStrategy(timeframe=tf_link)
        elif link.strategy == 'volatility_squeeze':
            strat = VolatilitySqueezeStrategy(tf_link)
        elif link.strategy == 'mean_reversion':
            strat = MeanReversionStrategy(tf_link)
        else:
            continue
        items.append((strat, f'{PLAN_STRATEGY_LABELS[link.strategy]} ({tf_link})'))
    return items
```

`PLAN_STRATEGY_LABELS` импортируется в начале `resolver.py` вместе с остальными импортами `apps.strategies.watchlist` (цикла нет: `watchlist.py` не импортирует `resolver.py`).

Важно: `tf = timeframe if timeframe in VALID_RADAR_TIMEFRAMES else '4h'` в начале функции для этой ветки не используется — таймфрейм задаёт связка, а не вызывающий код.

- [ ] **Step 5: Дать WATCHLIST приоритет над рецептом Studio**

В `evaluate_active_strategy` условие `use_studio` получает первым слагаемым `mode != 'WATCHLIST'`:

```python
use_studio = mode != 'WATCHLIST' and (
    mode == 'STUDIO_ACTIVE'
    or (strategy_mode is None and active_studio and not active_studio.get('builtin', False))
)
```

Без этого активный пользовательский рецепт Studio перехватывал бы оценку раньше рабочего набора, и режим `WATCHLIST` молча работал бы как `STUDIO_ACTIVE`.

- [ ] **Step 6: Добавить ранний выход в `evaluate_active_strategy_multitf`**

В начале функции, после `gs = global_settings or SystemGlobalSettings.get_settings():`, до `with evaluation_cache():`:

```python
mode = str(strategy_mode or gs.strategy_mode or '').upper()
if mode == 'WATCHLIST':
    res = evaluate_active_strategy(
        pair, account, gs, strategy_mode='WATCHLIST',
    )
    res['tf_matrix'] = []
    res['evals_by_tf'] = {}
    return res
```

- [ ] **Step 7: Добавить account в `required_candle_timeframes`**

Сигнатура: `def required_candle_timeframes(strategy_mode: str | None, account=None) -> tuple[str, ...]`. В начале тела:

```python
if str(strategy_mode or '').upper() == 'WATCHLIST':
    from apps.strategies.watchlist import plan_timeframes

    return plan_timeframes(account) if account is not None else ('12h', '1d')
```

- [ ] **Step 8: Прогнать тесты**

Run: `manage.py test apps.strategies.tests_watchlist -v 2`
Expected: PASS, 12 тестов.

- [ ] **Step 9: Коммит**

```bash
git add apps/strategies/watchlist.py apps/strategies/resolver.py apps/strategies/tests_watchlist.py
git commit -m "feat(research): режим WATCHLIST в резолвере стратегий"
```

---

### Task 3: Гейт и автопилот — флаг research_only

**Files:**
- Modify: `apps/market_data/tasks.py:167-176` (проверка гейта при создании карточки), `:672-690` (блок LIVE в автопилоте), `:478` (передача account)
- Modify: `apps/strategies/gate.py:44-55` (словарь `STRATEGY_BY_MODE`)
- Modify: `apps/execution/terminal_api.py:897` (передача account)
- Test: `apps/execution/tests_signals.py` (дополнить)

**Interfaces:**
- Consumes: `ExchangeAccount.research_only` из Task 1, `required_candle_timeframes(mode, account)` из Task 2.
- Produces: поведение, не новых имён. Гейт пропускается только при `account.research_only`; автопилот для такого аккаунта всегда PAPER.

- [ ] **Step 1: Написать падающие тесты**

В `apps/execution/tests_signals.py` рядом с `test_research_gate_blocks_signal_card_creation`:

```python
@patch("apps.market_data.tasks.ResearchGate.evaluate")
@patch("apps.market_data.tasks.TelegramNotifier.send_signal_alert", return_value=True)
@patch("apps.market_data.tasks.CryptoCollector")
def test_research_only_account_creates_card_without_gate(
    self, mock_collector_cls, mock_tg, mock_gate,
):
    gs = SystemGlobalSettings.get_settings()
    gs.execution_mode = "SIGNALS"
    gs.strategy_mode = "TRIPLE_SUPERTREND"
    gs.save()
    self.account.is_testnet = False
    self.account.research_only = True
    self.account.save(update_fields=["is_testnet", "research_only"])

    self._seed_4h_uptrend_with_fresh_flip()
    metric = DerivativesMetric.objects.filter(pair=self.pair).first()
    mock_collector = mock_collector_cls.return_value
    mock_collector.fetch_and_save_derivatives.return_value = metric
    mock_collector.fetch_and_save_candles.return_value = 0
    mock_gate.return_value = SimpleNamespace(allowed=False, reason="нет бэктеста")

    run_market_data_scheduler()

    self.assertEqual(TradeProposal.objects.count(), 1)
    mock_gate.assert_not_called()


@patch("apps.market_data.tasks.ResearchGate.evaluate")
@patch("apps.market_data.tasks.CryptoCollector")
def test_non_research_account_still_goes_through_gate(self, mock_collector_cls, mock_gate):
    gs = SystemGlobalSettings.get_settings()
    gs.execution_mode = "SIGNALS"
    gs.strategy_mode = "TRIPLE_SUPERTREND"
    gs.save()
    self.account.is_testnet = False
    self.account.research_only = False
    self.account.save(update_fields=["is_testnet", "research_only"])

    self._seed_4h_uptrend_with_fresh_flip()
    mock_collector = mock_collector_cls.return_value
    mock_collector.fetch_and_save_derivatives.return_value = (
        DerivativesMetric.objects.filter(pair=self.pair).first()
    )
    mock_collector.fetch_and_save_candles.return_value = 0
    mock_gate.return_value = SimpleNamespace(allowed=False, reason="нет бэктеста")

    run_market_data_scheduler()

    self.assertEqual(TradeProposal.objects.count(), 0)
    mock_gate.assert_called()
```

- [ ] **Step 2: Убедиться, что тесты падают**

Run: `manage.py test apps.execution.tests_signals.SignalCoPilotTests.test_research_only_account_creates_card_without_gate -v 2`
Expected: FAIL — карточка не создана (`0 != 1`), потому что гейт вызван и заблокировал.

- [ ] **Step 3: Пропустить гейт для исследовательского аккаунта**

В `apps/market_data/tasks.py`, в `_create_manual_signal_proposal`, условие на строке 167 становится:

```python
if not getattr(account, 'is_testnet', True) and not getattr(account, 'research_only', False):
```

Комментарий над блоком дополнить одной строкой: `research_only` — аккаунт для сбора статистики, гейт на создание карточки для него не применяется, LIVE всё равно закрыт отдельно.

- [ ] **Step 4: Принудительный PAPER в автопилоте**

В цикле `for prof in profiles:` после блока `if trade_mode == 'LIVE' and not global_settings.allow_live_trading:` добавить:

```python
if trade_mode == 'LIVE' and getattr(acc, 'research_only', False):
    logger.warning(
        f"Аккаунт {acc.name} помечен как исследовательский: "
        f"LIVE запрещён, сделка исполнена в PAPER."
    )
    trade_mode = 'PAPER'
```

- [ ] **Step 5: Добавить WATCHLIST в словарь гейта**

В `apps/strategies/gate.py`, `STRATEGY_BY_MODE`:

```python
'WATCHLIST': 'trend_breakout',
```

Значение — запасной вариант на случай, если по какой-то причине сигнал пришёл без имени стратегии. В рабочем пути `_signal_gate_strategy` вернёт конкретную стратегию связки.

- [ ] **Step 6: Передать account в `required_candle_timeframes`**

`apps/market_data/tasks.py:478` → `required_candle_timeframes(strategy_mode, account=acc)`.
`apps/execution/terminal_api.py:897` → `required_candle_timeframes(global_settings.strategy_mode, account=account)`.

- [ ] **Step 7: Прогнать тесты**

Run: `manage.py test apps.execution.tests_signals -v 2`
Expected: PASS, включая два новых теста и существующие тесты гейта.

- [ ] **Step 8: Коммит**

```bash
git add apps/market_data/tasks.py apps/strategies/gate.py apps/execution/terminal_api.py apps/execution/tests_signals.py
git commit -m "feat(research): исследовательский аккаунт собирает карточки без гейта, LIVE закрыт"
```

---

### Task 4: Команда наполнения плана

**Files:**
- Create: `apps/strategies/management/commands/seed_watchlist.py`
- Test: `apps/strategies/tests_watchlist.py` (дополнить)

**Interfaces:**
- Consumes: `SignalPlanLink` (Task 1), `ResearchGate.evaluate` (существующий).
- Produces: management-команда `seed_watchlist` с аргументами `--account` (по умолчанию `Research`), `--dry-run`. Возвращает число созданных и обновлённых связок в stdout.

- [ ] **Step 1: Написать падающие тесты**

```python
from io import StringIO

from django.core.management import call_command


class SeedWatchlistCommandTests(TestCase):
    def setUp(self):
        self.account = ExchangeAccount.objects.create(
            name='Research BINANCE_VISION', exchange_id='binance',
            balance_usdt=Decimal('0'), is_testnet=False,
        )
        for symbol in (
            'BTC/USDT:USDT', 'ETH/USDT:USDT', 'BNB/USDT:USDT', 'DOGE/USDT:USDT',
            'AVAX/USDT:USDT', 'SOL/USDT:USDT', 'XLM/USDT:USDT', 'AAVE/USDT:USDT',
        ):
            TradingPair.objects.create(
                symbol=symbol, exchange=self.account, base_asset=symbol.split('/')[0],
            )

    def test_seed_creates_twelve_links(self):
        out = StringIO()
        call_command('seed_watchlist', stdout=out)
        self.assertEqual(SignalPlanLink.objects.count(), 12)

    def test_seed_is_idempotent(self):
        call_command('seed_watchlist', stdout=StringIO())
        call_command('seed_watchlist', stdout=StringIO())
        self.assertEqual(SignalPlanLink.objects.count(), 12)

    def test_seed_skips_missing_pairs_without_failing(self):
        TradingPair.objects.filter(symbol='AAVE/USDT:USDT').delete()
        out = StringIO()
        call_command('seed_watchlist', stdout=out)
        self.assertEqual(SignalPlanLink.objects.count(), 11)
        self.assertIn('AAVE', out.getvalue())

    def test_dry_run_creates_nothing(self):
        call_command('seed_watchlist', '--dry-run', stdout=StringIO())
        self.assertEqual(SignalPlanLink.objects.count(), 0)
```

- [ ] **Step 2: Убедиться, что тесты падают**

Run: `manage.py test apps.strategies.tests_watchlist.SeedWatchlistCommandTests -v 2`
Expected: FAIL — `CommandError: Unknown command: 'seed_watchlist'`.

- [ ] **Step 3: Написать команду**

Константа в модуле команды:

```python
PLAN_LINKS = [
    ('BTC/USDT:USDT', 'trend_breakout', '1d', 0),
    ('BTC/USDT:USDT', 'triple_supertrend', '1d', 1),
    ('ETH/USDT:USDT', 'trend_breakout', '1d', 0),
    ('ETH/USDT:USDT', 'triple_supertrend', '1d', 1),
    ('BNB/USDT:USDT', 'trend_breakout', '1d', 0),
    ('BNB/USDT:USDT', 'triple_supertrend', '1d', 1),
    ('DOGE/USDT:USDT', 'triple_supertrend', '1d', 1),
    ('DOGE/USDT:USDT', 'volatility_squeeze', '12h', 10),
    ('AVAX/USDT:USDT', 'volatility_squeeze', '12h', 10),
    ('SOL/USDT:USDT', 'volatility_squeeze', '12h', 10),
    ('XLM/USDT:USDT', 'volatility_squeeze', '12h', 10),
    ('AAVE/USDT:USDT', 'volatility_squeeze', '12h', 10),
]
```

`handle` проходит по `TradingPair.objects.filter(exchange__name__startswith=options['account'])`, ищет пару по символу, при отсутствии печатает `Нет пары {symbol} у аккаунта {name}` и идёт дальше. Для найденной делает `SignalPlanLink.objects.update_or_create(pair=..., strategy=..., timeframe=..., defaults={'priority': priority, 'is_enabled': True})`. При `--dry-run` печатает строку `создать {symbol} {strategy} {timeframe}` и не пишет в базу.

После прохода — таблица по всем связкам аккаунта: пара, стратегия, таймфрейм, сделок, PF, просадка, статус гейта. Данные брать из `BacktestResult.objects.filter(pair=..., strategy=..., timeframe=...).order_by('-created_at').first()`, статус — через `ResearchGate.evaluate_result`. Если результата нет — прочерки и `нет бэктеста`.

- [ ] **Step 4: Прогнать тесты**

Run: `manage.py test apps.strategies.tests_watchlist -v 2`
Expected: PASS, 15 тестов.

- [ ] **Step 5: Дымовой прогон на копии базы**

```powershell
$env:DATABASE_PATH="$env:TEMP\nautilus_measure.sqlite3"
& "D:\qrconsult_backup\nautilus\.venv\Scripts\python.exe" manage.py seed_watchlist --dry-run
```

Expected: 12 строк `создать ...`, таблица со статусами гейта; в базе ничего не изменилось.

- [ ] **Step 6: Коммит**

```bash
git add apps/strategies/management/commands/seed_watchlist.py apps/strategies/tests_watchlist.py
git commit -m "feat(research): команда наполнения рабочего набора"
```

---

### Task 5: Админка и переключатель режима

**Files:**
- Modify: `apps/strategies/admin.py` (импорт и новый `ModelAdmin`)
- Modify: `apps/exchanges/admin.py:5-9` (поля `ExchangeAccountAdmin`)
- Modify: `apps/execution/views.py:1528-1531` (`valid_radar_strategies`)
- Test: `apps/strategies/tests_watchlist.py` (дополнить)

**Interfaces:**
- Consumes: `SignalPlanLink` (Task 1), `ExchangeAccount.research_only` (Task 1), значение `WATCHLIST` в `STRATEGY_MODE_CHOICES` (Task 1).
- Produces: `SignalPlanLink` виден в админке с редактированием `is_enabled` и `priority` прямо из списка; `research_only` виден и фильтруется в админке аккаунтов; `/signals/` принимает `radar_strategy=WATCHLIST`.

- [ ] **Step 1: Написать падающие тесты**

Дополнить `apps/strategies/tests_watchlist.py`. Добавить импорты `from django.contrib.auth.models import User` и `from apps.accounts.models import SystemGlobalSettings`:

```python
class WatchlistAdminAndSelectorTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username='staff-user', password='x', is_staff=True,
        )
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='Research', exchange_id='binance',
            balance_usdt=Decimal('0'), is_testnet=False,
        )
        self.pair = TradingPair.objects.create(
            symbol='BTC/USDT:USDT', exchange=self.account, base_asset='BTC',
        )
        SignalPlanLink.objects.create(
            pair=self.pair, strategy='trend_breakout', timeframe='1d',
        )

    def test_watchlist_mode_is_persisted_by_signals_desk(self):
        self.client.force_login(self.user)
        resp = self.client.post('/signals/', {
            'action': 'set_strategy_mode',
            'account_id': self.account.id,
            'scan_strategy': 'WATCHLIST',
        })
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(SystemGlobalSettings.get_settings().strategy_mode, 'WATCHLIST')

    def test_signals_desk_renders_watchlist_mode(self):
        gs = SystemGlobalSettings.get_settings()
        gs.strategy_mode = 'WATCHLIST'
        gs.save(update_fields=['strategy_mode'])
        self.client.force_login(self.user)
        resp = self.client.get(
            f'/signals/?account_id={self.account.id}&radar_strategy=WATCHLIST',
        )
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'WATCHLIST')
```

- [ ] **Step 2: Убедиться, что тесты падают**

Run: `manage.py test apps.strategies.tests_watchlist.WatchlistAdminAndSelectorTests -v 2`
Expected: FAIL — режим не сохраняется, страница откатывает `radar_strategy` на прежний.

- [ ] **Step 3: Расширить `valid_radar_strategies`**

`apps/execution/views.py:1528` — добавить `'WATCHLIST'` в кортеж.

- [ ] **Step 4: Админка связок**

`apps/strategies/admin.py`: добавить `SignalPlanLink` в импорт и зарегистрировать с `list_display = ('pair', 'strategy', 'timeframe', 'priority', 'is_enabled', 'note')`, `list_filter = ('strategy', 'timeframe', 'is_enabled')`, `list_editable = ('priority', 'is_enabled')`, `search_fields = ('pair__symbol',)`, `ordering = ('priority', 'id')`.

- [ ] **Step 5: Админка аккаунтов**

`apps/exchanges/admin.py`: в `list_display` добавить `'research_only'`, в `list_filter` — `'research_only'`.

- [ ] **Step 6: Прогнать тесты**

Run: `manage.py test apps.strategies.tests_watchlist apps.execution.tests_signals -v 2`
Expected: PASS.

- [ ] **Step 7: Коммит**

```bash
git add apps/strategies/admin.py apps/exchanges/admin.py apps/execution/views.py apps/strategies/tests_watchlist.py
git commit -m "feat(research): админка рабочего набора и выбор режима на пульте сигналов"
```

---

### Task 6: Блок «Рабочий набор» на странице сигналов

**Files:**
- Modify: `apps/execution/views.py` (`signals_desk_view`, контекст шаблона)
- Modify: `templates/signals_desk.html:205` (вставить блок после `</div>` заголовка, перед вкладками бирж)
- Test: `apps/execution/tests_signals.py` (дополнить)

**Interfaces:**
- Consumes: `SignalPlanLink` (Task 1), `ResearchGate.evaluate_result` (существующий).
- Produces: в контексте шаблона ключ `plan_rows` — список словарей с полями `symbol`, `strategy`, `strategy_label`, `timeframe`, `trades`, `profit_factor`, `max_drawdown_pct`, `gate_allowed`, `gate_reason`, `is_enabled`.

- [ ] **Step 1: Написать падающий тест**

```python
def test_signals_desk_shows_working_set_block(self):
    from apps.strategies.models import SignalPlanLink
    SignalPlanLink.objects.create(
        pair=self.pair, strategy='trend_breakout', timeframe='1d',
    )
    self.user.is_staff = True
    self.user.save(update_fields=['is_staff'])
    self.client.force_login(self.user)

    resp = self.client.get(f'/signals/?account_id={self.account.id}')

    self.assertEqual(resp.status_code, 200)
    self.assertContains(resp, 'Рабочий набор')
    self.assertContains(resp, 'trend_breakout')
    self.assertContains(resp, '1d')
```

- [ ] **Step 2: Убедиться, что тест падает**

Run: `manage.py test apps.execution.tests_signals.SignalCoPilotTests.test_signals_desk_shows_working_set_block -v 2`
Expected: FAIL — `'Рабочий набор' not found in response`.

- [ ] **Step 3: Собрать `plan_rows` во вьюхе**

В `signals_desk_view` перед `return render(...)` добавить сборку списка: по `SignalPlanLink.objects.filter(pair__exchange=account).select_related('pair').order_by('priority', 'id')` для каждой связки взять последний `BacktestResult` по тройке, посчитать `gate = ResearchGate.evaluate_result(result, global_settings)` при наличии результата. Метка стратегии — из `apps.strategies.watchlist.PLAN_STRATEGY_LABELS`. Числа приводить к `float` и округлять: PF до 2 знаков, просадку до 1.

- [ ] **Step 4: Добавить блок в шаблон**

После закрывающего `</div>` заголовка (строка 205) и перед комментарием `<!-- Exchange Profile Tabs -->` — секция с заголовком `Рабочий набор` и таблицей колонок: Пара, Стратегия, ТФ, Сделок, PF, Просадка, Гейт. Если `plan_rows` пуст — строка `План не заполнен. Наполните его командой seed_watchlist.` Кнопка «Включить рабочий набор» — форма `POST` с `action=set_strategy_mode` и скрытым `scan_strategy=WATCHLIST`, показывать только при `request.user.is_staff`. Без JavaScript, классы — как у остальных таблиц страницы (`ds-badge`, `small muted`).

- [ ] **Step 5: Прогнать тесты**

Run: `manage.py test apps.execution.tests_signals -v 2`
Expected: PASS.

- [ ] **Step 6: Коммит**

```bash
git add apps/execution/views.py templates/signals_desk.html apps/execution/tests_signals.py
git commit -m "feat(research): блок рабочего набора на пульте сигналов"
```

---

### Task 7: Живая проверка и запись итога

**Files:**
- Modify: `docs/superpowers/plans/2026-11-30-archive-truth.md` (раздел журнала)
- Create: `docs/WORKING_SET.md`

**Interfaces:**
- Consumes: всё предыдущее.
- Produces: применённые миграции на рабочей базе, заполненный план, включённый режим `WATCHLIST`, письменная инструкция «что включено и почему».

- [ ] **Step 1: Применить миграции к рабочей базе**

```powershell
$env:DATABASE_PATH="D:/qrconsult_backup/nautilus/db.sqlite3"
& "D:\qrconsult_backup\nautilus\.venv\Scripts\python.exe" manage.py migrate
```

Expected: обе новые миграции применены без ошибок.

- [ ] **Step 2: Пометить исследовательский аккаунт и наполнить план**

```powershell
& "D:\qrconsult_backup\nautilus\.venv\Scripts\python.exe" manage.py shell -c "from apps.exchanges.models import ExchangeAccount; ExchangeAccount.objects.filter(name__startswith='Research').update(research_only=True)"
& "D:\qrconsult_backup\nautilus\.venv\Scripts\python.exe" manage.py seed_watchlist
```

Expected: 12 связок, в таблице 4 зелёных статуса гейта и 8 заблокированных с причиной.

- [ ] **Step 3: Включить режим и дождаться цикла**

```powershell
& "D:\qrconsult_backup\nautilus\.venv\Scripts\python.exe" manage.py shell -c "from apps.accounts.models import SystemGlobalSettings; s=SystemGlobalSettings.get_settings(); s.strategy_mode='WATCHLIST'; s.save(update_fields=['strategy_mode'])"
```

Дождаться одного цикла воркера (до 5 минут). Проверить в логе `logs/scheduler_batch.log`: оценки идут только по парам из плана, `database is locked` не появился, `Traceback` не появился.

- [ ] **Step 4: Проверить страницы**

`/signals/` — 200, блок «Рабочий набор» виден, 12 строк, статусы гейта совпадают с шагом 2. `/research/` — 200. Радар показывает только пары из плана.

- [ ] **Step 5: Написать `docs/WORKING_SET.md`**

Короткий документ: что включено (таблица 12 связок), почему именно эти, что показывает замер пересечений (7 %), сколько ждать до 100 живых сделок (2–3 года, промежуточный срез на 30 сделках через 8–9 месяцев), как выключить связку (`is_enabled` в админке), как вернуть прежний режим (`strategy_mode` на `STUDIO_ACTIVE`).

- [ ] **Step 6: Отметить в журнале работ**

В `docs/superpowers/plans/2026-11-30-archive-truth.md` добавить пункт: рабочий набор внедрён, режим `WATCHLIST`, 12 связок, ссылка на `docs/WORKING_SET.md`.

- [ ] **Step 7: Полный прогон тестов и коммит**

Run: `manage.py test apps --parallel 1`
Expected: PASS, не меньше 730 тестов.

```bash
git add docs/WORKING_SET.md docs/superpowers/plans/2026-11-30-archive-truth.md
git commit -m "docs: рабочий набор внедрён, итог и инструкция"
```

---

## Проверка после выполнения

- `manage.py test apps --parallel 1` — зелёный.
- `/signals/` отдаёт 200, блок плана на месте, кнопка включения работает для staff.
- В логе воркера нет `Traceback`, `database is locked` не вырос.
- `SignalPlanLink.objects.filter(is_enabled=True).count() == 12`.
- Аккаунт `Research BINANCE_VISION`: `research_only=True`, `is_testnet=False`.
