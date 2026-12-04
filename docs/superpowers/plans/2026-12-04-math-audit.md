# Аудит математики оценки — план реализации

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Дать честные числа по трём вопросам — DSR при реальном числе испытаний, распределение профит-фактора и просадки бутстрэпом, нормальность серий убытков — не меняя ни гейт, ни пороги, ни строки `BacktestResult`.

**Architecture:** У `run_walk_forward` появляется `persist=False`, при котором движок считает всё, но не пишет в базу и возвращает словарь вместо модели. Расчёты живут в отдельном модуле `math_audit.py` чистыми функциями. Команда `audit_math` обходит 12 связок рабочего набора, пересчитывает и печатает таблицу плюс файл в `docs/`.

**Tech Stack:** Python 3.13, Django 6.1, `statistics`, `random`, `math`. Без numpy и scipy — их нет в проекте.

**Spec:** `docs/superpowers/specs/2026-12-04-math-audit-design.md`

## Global Constraints

- Ответы и тексты отчёта — на русском, без иероглифов и emoji.
- Порог `min_deflated_sharpe`, `ResearchGate`, `allow_live_trading` и риск 1 % не меняются.
- `persist=True` — значение по умолчанию; все существующие вызовы `run_walk_forward` работают как прежде.
- Формула DSR не меняется: меняется только вход `trials`.
- Новых зависимостей нет.
- Тесты запускаются так:
  `cd D:\qrconsult_backup\nautilus; $env:PYTHONPATH=(Get-Location).Path; $env:PYTHONIOENCODING="utf-8"; & ".venv\Scripts\python.exe" manage.py test apps.strategies.tests_math_audit --parallel 1`
  Признак успеха — `Ran N tests` и `OK` в **stderr**, код возврата 0.
- `LANGUAGE_CODE='ru-ru'` локализует дробную часть в запятую: в тестах не сравнивать форматированные строки с точкой.

## Review Focus

- **Связка без сохранённого результата.** Команда должна взять параметры фолдов по умолчанию и явно пометить строку, а не упасть.
- **Ноль или одна сделка в прогоне.** Бутстрэп обязан вернуть пустой результат с причиной, а не делить на ноль.
- **Все сделки прибыльные.** Профит-фактор уходит в бесконечность — ограничить как в `_metrics` (99.0), иначе медиана и процентили станут `inf`.
- **Все сделки убыточные.** Профит-фактор 0, знаменатель не ноль — проверить, что деление не даёт `ZeroDivisionError`.
- **Недостаточно данных.** `persist=False` на коротком ряду возвращает словарь со статусом `INSUFFICIENT` и не создаёт строку.

---

### Task 1: Вынести DSR и доходности в отдельные функции

**Files:**
- Modify: `apps/strategies/backtest.py:367-439` (`_metrics`), вставить две функции перед ним
- Test: `apps/strategies/tests_math_audit.py` (создать)

**Interfaces:**
- Consumes: ничего.
- Produces:
  - `_curve_returns(curve: list[tuple[object, float]]) -> list[float]` — периодические доходности, пропускает шаги с `prev <= 0`.
  - `_deflated_sharpe(returns: list[float], trials: int) -> float` — ровно текущая логика из `_metrics`.

- [ ] **Step 1: Написать падающий тест**

```python
"""Тесты аудита математики: DSR, бутстрэп по сделкам, проверка серий."""

from django.test import SimpleTestCase

from apps.strategies.backtest import _curve_returns, _deflated_sharpe, _metrics


class DeflatedSharpeTests(SimpleTestCase):
    def _returns(self, n=40):
        # Чередование плюс-минус с медленным дрейфом вверх.
        return [0.01 if i % 3 else -0.005 for i in range(n)]

    def test_curve_returns_skips_non_positive_prev(self):
        curve = [(1, 100.0), (2, 110.0), (3, 0.0), (4, 0.0)]
        # Шаг 110 -> 0 даёт -100 %, шаг с нулевым prev пропускается.
        self.assertEqual(_curve_returns(curve), [0.1, -1.0])

    def test_short_series_gives_zero(self):
        self.assertEqual(_deflated_sharpe([0.01] * 10, 16), 0.0)

    def test_matches_metrics_for_same_input(self):
        returns = self._returns()
        equity = 100.0
        curve = [(0, equity)]
        for r in returns:
            equity *= (1.0 + r)
            curve.append((len(curve), equity))
        expected = _metrics(curve, [], 100.0, '1d', trials=16)['deflated_sharpe']
        self.assertAlmostEqual(_deflated_sharpe(_curve_returns(curve), 16), expected, places=4)

    def test_more_trials_lowers_score(self):
        returns = self._returns()
        self.assertGreater(
            _deflated_sharpe(returns, 1),
            _deflated_sharpe(returns, 776),
        )
```

- [ ] **Step 2: Запустить тест и убедиться, что падает**

Run: команда теста из Global Constraints
Expected: FAIL — `ImportError: cannot import name '_curve_returns'`.

- [ ] **Step 3: Реализовать функции в `apps/strategies/backtest.py`**

Перенести тело расчёта из `_metrics` дословно, без изменения формулы.

```python
def _curve_returns(curve: list[tuple[object, float]]) -> list[float]:
    returns = []
    for i in range(1, len(curve)):
        prev = curve[i - 1][1]
        if prev > 0:
            returns.append(curve[i][1] / prev - 1.0)
    return returns


def _deflated_sharpe(returns: list[float], trials: int) -> float:
    ...
```

В `_metrics` заменить блок вычисления `returns` и блок `deflated` на вызовы этих функций, оставив остальную логику без изменений.

- [ ] **Step 4: Запустить тест и убедиться, что проходит**

Expected: PASS, 4 теста.

- [ ] **Step 5: Прогнать существующие тесты стратегий**

Run: `manage.py test apps.strategies.tests_compact_folds apps.strategies.tests --parallel 1`
Expected: OK, ни одно прежнее значение метрик не изменилось.

- [ ] **Step 6: Коммит**

```bash
git add apps/strategies/backtest.py apps/strategies/tests_math_audit.py
git commit -m "refactor(strategies): вынести DSR и доходности в отдельные функции"
```

---

### Task 2: Режим `persist=False` и поля риска в сделке

**Files:**
- Modify: `apps/strategies/backtest.py:972-1220` (`simulate`), `:1506-1691` (`run_walk_forward`)
- Test: `apps/strategies/tests_math_audit.py`

**Interfaces:**
- Consumes: `_curve_returns`, `_deflated_sharpe` из Task 1.
- Produces:
  - `run_walk_forward(..., persist: bool = True) -> BacktestResult | dict`
  - при `persist=False` словарь с ключами: `pair_symbol`, `strategy`, `timeframe`, `folds`, `combined_curve`, `combined_trades`, `metrics`, `status`, `failure_reason`, `train_days`, `test_days`, `step_days`. У `INSUFFICIENT` оба списка пустые.
  - в словаре сделки появляются `risk_usd` и `stop_pct`.

- [ ] **Step 1: Написать падающий тест**

Дописать в начало `tests_math_audit.py` импорты, которых требует этот блок:

```python
from apps.strategies.backtest import BacktestEngine
from apps.strategies.models import BacktestResult
from apps.strategies.tests import ResearchTestBase
```

```python
class PersistModeTests(ResearchTestBase):
    # Синтетика ResearchTestBase создаёт только часовые свечи, а trend_breakout
    # на ней не открывает ни одной сделки. Поэтому берём funding_squeeze с
    # явной сеткой из одного набора: так сделки гарантированы.
    GRID = [{
        'high_threshold': 0.0003, 'low_threshold': -1.0,
        'sl_pct': 0.01, 'tp_pct': 0.02, 'max_hold_bars': 1,
    }]

    def setUp(self):
        super().setUp()
        self.seed_history(bars=420)

    def _run(self, **kwargs):
        defaults = dict(
            strategy='funding_squeeze', train_days=7, test_days=2,
            step_days=2, min_train_bars=50, min_test_bars=10,
            persist=False, store_curves=True, grid=self.GRID,
        )
        defaults.update(kwargs)
        return BacktestEngine.run_walk_forward(self.pair, **defaults)

    def test_persist_false_creates_no_row_and_returns_dict(self):
        before = BacktestResult.objects.count()
        payload = self._run()
        self.assertIsInstance(payload, dict)
        self.assertEqual(BacktestResult.objects.count(), before)
        self.assertIn('combined_curve', payload)
        self.assertIn('combined_trades', payload)

    def test_trades_carry_risk_usd_and_stop_pct(self):
        payload = self._run()
        self.assertTrue(payload['combined_trades'], 'прогон должен дать хотя бы одну сделку')
        for trade in payload['combined_trades']:
            self.assertGreater(trade['risk_usd'], 0.0)
            self.assertGreater(trade['stop_pct'], 0.0)

    def test_insufficient_data_returns_dict_without_row(self):
        before = BacktestResult.objects.count()
        payload = self._run(train_days=3650, test_days=30, step_days=30)
        self.assertEqual(payload['status'], 'INSUFFICIENT')
        self.assertEqual(payload['combined_trades'], [])
        self.assertEqual(BacktestResult.objects.count(), before)
```

- [ ] **Step 2: Запустить и убедиться, что падает**

Expected: FAIL — `TypeError: run_walk_forward() got an unexpected keyword argument 'persist'`.

- [ ] **Step 3: Добавить поля в `simulate`**

`risk_usd` в сделке — фактический риск позиции после ограничений плеча и размера, а не намеренный 1 % от капитала: `notional` может быть урезан, и тогда намеренный риск завысил бы R-мультипликатор. Поэтому в словарь позиции (там, где уже лежат `notional`, `entry_fee`, `risk_dist`) добавить:

```python
'risk_usd': notional * stop_pct,
'stop_pct': stop_pct,
```

а в оба места создания словаря сделки — при обычном выходе и при закрытии в конце данных — добавить:

```python
'risk_usd': position['risk_usd'],
'stop_pct': position['stop_pct'],
```

- [ ] **Step 4: Реализовать `persist` в `run_walk_forward`**

Добавить параметр `persist: bool = True` последним. Завести приватный помощник, который для четырёх ранних выходов либо создаёт строку, либо возвращает словарь:

```python
@classmethod
def _insufficient(cls, pair, strategy, timeframe, reason, persist,
                  data_start=None, data_end=None):
    if persist:
        return BacktestResult.objects.create(...)   # как сейчас
    return {
        'pair_symbol': pair.symbol, 'strategy': strategy, 'timeframe': timeframe,
        'folds': [], 'combined_curve': [], 'combined_trades': [], 'metrics': {},
        'status': 'INSUFFICIENT', 'failure_reason': reason,
        'train_days': train_days, 'test_days': test_days, 'step_days': step_days,
    }
```

Четыре ранних выхода перевести на него: нет конфигурации Studio, мало свечей, нет истории funding, не построилось ни одного фолда.

В конце функции: если `persist` — всё как сейчас; иначе вернуть словарь с `folds`, `combined_curve`, `combined_trades`, `metrics`, `status`, `failure_reason=''` и тремя параметрами фолдов.

- [ ] **Step 5: Запустить тесты**

Expected: PASS, 3 теста Task 2 плюс 4 теста Task 1.

- [ ] **Step 6: Прогнать тесты стратегий и лаборатории**

Run: `manage.py test apps.strategies --parallel 1`
Expected: OK. Если что-то падает — значит поведение по умолчанию изменилось, и это дефект.

- [ ] **Step 7: Коммит**

```bash
git add apps/strategies/backtest.py apps/strategies/tests_math_audit.py
git commit -m "feat(strategies): режим persist=False для прогона без записи в базу"
```

---

### Task 3: Бутстрэп по сделкам

**Files:**
- Create: `apps/strategies/math_audit.py`
- Test: `apps/strategies/tests_math_audit.py`

**Interfaces:**
- Consumes: словари сделок из Task 2 с полями `pnl`, `risk_usd`, `return_pct`.
- Produces: `bootstrap_trades(trades: list[dict], risk_pct: float = 1.0, iterations: int = 1000, seed: int = 20261204) -> dict` с ключами `iterations`, `pf_p5`, `pf_p50`, `pf_p95`, `dd_p95`, `prob_pf_below_1`, `prob_dd_above_20`, `prob_ruin_50`, `sample`.

- [ ] **Step 1: Написать падающий тест**

```python
from apps.strategies.math_audit import bootstrap_trades


class BootstrapTests(SimpleTestCase):
    def _trade(self, r):
        return {'pnl': r * 100.0, 'risk_usd': 100.0, 'return_pct': r * 100.0}

    def test_known_profit_factor_centred_on_itself(self):
        trades = [self._trade(2.0)] * 60 + [self._trade(-1.0)] * 40
        out = bootstrap_trades(trades, iterations=2000, seed=7)
        # PF = 120 / 40 = 3.0
        self.assertAlmostEqual(out['pf_p50'], 3.0, delta=0.35)
        self.assertLess(out['pf_p5'], out['pf_p50'])
        self.assertLess(out['pf_p50'], out['pf_p95'])

    def test_all_wins_caps_profit_factor(self):
        out = bootstrap_trades([self._trade(1.0)] * 30, iterations=200, seed=7)
        self.assertEqual(out['pf_p50'], 99.0)
        self.assertEqual(out['prob_pf_below_1'], 0.0)

    def test_all_losses_gives_zero_factor_and_ruin(self):
        # R=-3 при риске 1 % за 30 сделок даёт капитал 0,97^30 = 0,40,
        # то есть порог разорения 0,5 действительно пробит.
        out = bootstrap_trades([self._trade(-3.0)] * 30, iterations=200, seed=7)
        self.assertEqual(out['pf_p50'], 0.0)
        self.assertEqual(out['prob_ruin_50'], 1.0)

    def test_empty_and_single_trade_are_safe(self):
        self.assertEqual(bootstrap_trades([])['iterations'], 0)
        self.assertEqual(bootstrap_trades([self._trade(1.0)])['iterations'], 0)

    def test_losing_system_shows_high_ruin_probability(self):
        trades = [self._trade(1.0)] * 40 + [self._trade(-2.5)] * 60
        out = bootstrap_trades(trades, iterations=1000, seed=7)
        self.assertGreater(out['prob_pf_below_1'], 0.5)
```

- [ ] **Step 2: Запустить и убедиться, что падает**

Expected: FAIL — `ModuleNotFoundError: apps.strategies.math_audit`.

- [ ] **Step 3: Реализовать `bootstrap_trades`**

Правила, которые тест не определяет и которые нужно соблюсти:

- R сделки = `pnl / risk_usd`; сделки с `risk_usd <= 0` отбрасываются.
- Меньше двух пригодных сделок — вернуть все числовые поля как `0.0`, `iterations: 0`, `sample: 0`.
- Профит-фактор по выборке: `sum(R>0) / abs(sum(R<0))`; при нулевом знаменателе и положительном числителе — `99.0`, при нулевом числителе — `0.0`.
- Кривая капитала: `equity = 1.0`, затем `equity *= (1.0 + risk_pct/100 * R)`.
- Просадка в процентах от пика.
- Разорение — `equity <= 0.5`.
- Процентили считать сортировкой с линейной интерполяцией по индексу.

- [ ] **Step 4: Запустить тесты**

Expected: PASS, 5 тестов.

- [ ] **Step 5: Коммит**

```bash
git add apps/strategies/math_audit.py apps/strategies/tests_math_audit.py
git commit -m "feat(strategies): бутстрэп по сделкам для интервалов PF и просадки"
```

---

### Task 4: Проверка серий

**Files:**
- Modify: `apps/strategies/math_audit.py`
- Test: `apps/strategies/tests_math_audit.py`

**Interfaces:**
- Produces: `runs_test(wins: list[bool]) -> dict` с ключами `runs`, `expected`, `z`, `p_value`, `verdict`, где `verdict` — одно из `normal`, `too_many`, `too_few`, `insufficient`.

- [ ] **Step 1: Написать падающий тест**

```python
from apps.strategies.math_audit import runs_test


class RunsTestTests(SimpleTestCase):
    def test_alternating_series_has_too_many_runs(self):
        wins = [i % 2 == 0 for i in range(100)]
        out = runs_test(wins)
        self.assertEqual(out['verdict'], 'too_many')
        # 100 серий из 100 наблюдений, ожидание 51, z около +9,85.
        self.assertEqual(out['runs'], 100)
        self.assertAlmostEqual(out['expected'], 51.0, places=6)
        self.assertAlmostEqual(out['z'], 9.8499, delta=0.001)
        self.assertLess(out['p_value'], 1e-20)

    def test_clustered_series_has_too_few_runs(self):
        wins = [True] * 50 + [False] * 50
        out = runs_test(wins)
        self.assertEqual(out['verdict'], 'too_few')
        # Две серии, ожидание 51, z около -9,85.
        self.assertEqual(out['runs'], 2)
        self.assertAlmostEqual(out['expected'], 51.0, places=6)
        self.assertAlmostEqual(out['z'], -9.8499, delta=0.001)

    def test_random_looking_series_is_normal(self):
        import random
        rng = random.Random(11)
        wins = [rng.random() < 0.5 for _ in range(400)]
        out = runs_test(wins)
        self.assertEqual(out['verdict'], 'normal')
        # Зерно фиксировано: 212 серий, ожидание 200,92, z около 1,11.
        self.assertEqual(out['runs'], 212)
        self.assertAlmostEqual(out['expected'], 200.92, delta=0.01)
        self.assertAlmostEqual(out['z'], 1.1098, delta=0.001)
        self.assertGreater(out['p_value'], 0.05)

    def test_short_series_is_insufficient(self):
        out = runs_test([True, False, True])
        self.assertEqual(out['verdict'], 'insufficient')
        self.assertEqual(out['runs'], 0)
        self.assertEqual(out['expected'], 0.0)
        self.assertEqual(out['z'], 0.0)
        self.assertEqual(out['p_value'], 0.0)
```

- [ ] **Step 2: Запустить и убедиться, что падает**

Expected: FAIL — `ImportError: cannot import name 'runs_test'`.

- [ ] **Step 3: Реализовать `runs_test`**

Правила:

- Меньше 10 побед или меньше 10 поражений — `insufficient`, числовые поля `0.0`.
- Серия — подряд идущие одинаковые значения.
- Ожидаемое число серий: `2*n1*n2/n + 1`.
- Дисперсия: `2*n1*n2*(2*n1*n2 - n) / (n**2 * (n - 1))`.
- `z = (runs - expected) / sqrt(var)`; при `var <= 0` — `insufficient`.
- Двустороннее p: `2 * (1 - Phi(|z|))`, где Phi — функция нормального распределения. Использовать `math.erfc`: `p = math.erfc(abs(z) / math.sqrt(2.0))`.
- `z > 1.96` → `too_many`, `z < -1.96` → `too_few`, иначе `normal`.

- [ ] **Step 4: Запустить тесты**

Expected: PASS, 4 теста.

- [ ] **Step 5: Коммит**

```bash
git add apps/strategies/math_audit.py apps/strategies/tests_math_audit.py
git commit -m "feat(strategies): проверка серий Вальда-Вольфовица"
```

---

### Task 5: Команда `audit_math`

**Files:**
- Create: `apps/strategies/management/commands/audit_math.py`
- Modify: `apps/strategies/math_audit.py` — добавить `build_report(rows, meta) -> str`
- Test: `apps/strategies/tests_math_audit.py`

**Interfaces:**
- Consumes: `run_walk_forward(..., persist=False)`, `bootstrap_trades`, `runs_test`, `_deflated_sharpe`, `_curve_returns`.
- Produces: команда `manage.py audit_math`; `build_report(rows: list[dict], meta: dict) -> str`.

Каждая строка `rows` — словарь с ключами: `symbol`, `strategy`, `timeframe`, `trades`, `status`, `dsr_grid`, `dsr_campaign`, `dsr_combos`, `pf_p5`, `pf_p50`, `pf_p95`, `dd_p95`, `prob_pf_below_1`, `prob_dd_above_20`, `prob_ruin_50`, `runs_verdict`, `note`.

- [ ] **Step 1: Написать падающий тест**

```python
import os
import tempfile

from django.core.management import call_command

from apps.strategies.math_audit import build_report
from apps.strategies.models import SignalPlanLink


class AuditCommandTests(ResearchTestBase):
    def setUp(self):
        super().setUp()
        self.seed_history(bars=420)
        SignalPlanLink.objects.create(
            pair=self.pair, strategy='funding_squeeze', timeframe='1h',
            priority=0,
        )
    def test_report_contains_header_and_all_rows(self):
        rows = [{
            'symbol': 'BTC/USDT:USDT', 'strategy': 'trend_breakout', 'timeframe': '1d',
            'trades': 199, 'status': 'PASSED',
            'dsr_grid': 0.9993, 'dsr_campaign': 0.95, 'dsr_combos': 0.9,
            'pf_p5': 1.1, 'pf_p50': 1.33, 'pf_p95': 1.6, 'dd_p95': 22.0,
            'prob_pf_below_1': 0.01, 'prob_dd_above_20': 0.08, 'prob_ruin_50': 0.0,
            'runs_verdict': 'normal', 'note': '',
        }]
        text = build_report(rows, {'trials_campaign': 776, 'iterations': 1000})
        self.assertIn('BTC/USDT:USDT', text)
        self.assertIn('776', text)
        self.assertIn('нижняя граница', text)

    def test_report_survives_empty_rows(self):
        self.assertIn('Нет данных', build_report([], {'trials_campaign': 776}))

    def test_command_runs_with_limit_without_writing_results(self):
        before = BacktestResult.objects.count()
        out_path = os.path.join(tempfile.gettempdir(), 'audit_test.md')
        call_command('audit_math', '--limit', '1', '--iterations', '50',
                     '--out', out_path)
        # Аудит не должен оставлять строку в базе: иначе он сам сдвинет гейт.
        self.assertEqual(BacktestResult.objects.count(), before)
        # И должен действительно записать отчёт, а не просто не упасть.
        with open(out_path, encoding='utf-8') as fh:
            written = fh.read()
        self.assertIn('BTC/USDT:USDT', written)
```

- [ ] **Step 2: Запустить и убедиться, что падает**

Expected: FAIL — команда `audit_math` не найдена.

- [ ] **Step 3: Реализовать `build_report`**

Markdown-отчёт: заголовок с датой и параметрами, раздел «Как читать», таблица строк, раздел «Оговорки» с фразой про нижнюю границу просадки. Пустой список строк — строка «Нет данных».

- [ ] **Step 4: Реализовать команду**

Порядок работы:

1. Взять включённые `SignalPlanLink`, упорядоченные по `priority, id`; `--limit` ограничивает число.
2. Для каждой связки найти последний `BacktestResult` по `(pair, strategy, timeframe)`. Окна фолдов в модели не хранятся как поля, поэтому вычислить их из дат `fold_results`: `train_days = (train_end - train_start).days`, `test_days = (test_end - test_start).days`, а `step_days` — разница `train_start` двух соседних фолдов (движок сдвигает окно ровно на `step_days`). Если фолдов меньше двух, `step_days = test_days`. Если результата нет или `fold_results` пуст — 90/30/30 и пометка в `note`.
3. Вызвать `run_walk_forward(..., persist=False, store_curves=True)`. Флаг `store_curves=True` обязателен: без него `combined_curve` окажется пустой и DSR считать будет не из чего.
4. Посчитать DSR при трёх значениях испытаний: `n_grid = payload['metrics'].get('trials', 1)` (это `len(grid)` прогона), `--trials-campaign` (776), `--trials-combos` (12416). `dsr_grid` берётся из `payload['metrics']['deflated_sharpe']`, два других — через `_deflated_sharpe(_curve_returns(payload['combined_curve']), N)`.
5. Бутстрэп и тест серий по `payload['combined_trades']`, победы — `pnl > 0` в хронологическом порядке. Число пересборок бутстрэпа берётся из `--iterations` (по умолчанию 1000).
6. Напечатать таблицу и записать отчёт в `--out` (по умолчанию `docs/MATH_AUDIT_<YYYY-MM-DD>.md` относительно `BASE_DIR`).

`note` собирается из `status` и `metrics`, а НЕ из `failure_reason`: в режиме `persist=False` поле `failure_reason` всегда пустое (см. возврат `run_walk_forward`), и опора на него дала бы пустые пометки у всех проблемных строк. Правило:
- `PASSED` → пустая строка;
- `FAILED` → «OOS net ≤ 0» и фактические `net_return_pct` и `trades` из `metrics`;
- `INSUFFICIENT` → «сделок меньше порога» и `metrics['trades']`;
- результата не было → к причине дописывается «окна 90/30/30 по умолчанию».

`--account-id` у команды нет: набор задаётся связками, и свечи читаются по той строке пары, на которую указывает связка.

- [ ] **Step 5: Запустить тесты**

Expected: PASS, 3 теста.

- [ ] **Step 6: Коммит**

```bash
git add apps/strategies/math_audit.py apps/strategies/management/commands/audit_math.py apps/strategies/tests_math_audit.py
git commit -m "feat(strategies): команда audit_math с отчётом в docs"
```

---

### Task 6: Живой прогон и база знаний

**Files:**
- Create: `docs/MATH_AUDIT_<YYYY-MM-DD>.md` (создаёт команда)
- Modify: `D:\Рабочие файлы\Obsidian\Nautilus\Nautilus торговый терминал\Стратегии\08 — Математический аппарат.md`
- Modify: `D:\Рабочие файлы\Obsidian\Nautilus\Nautilus торговый терминал\Проблемы\01 — Открытые проблемы.md`
- Modify: `D:\Рабочие файлы\Obsidian\Nautilus\Nautilus торговый терминал\Changelog\2026-12.md`

**Interfaces:**
- Consumes: всё предыдущее.
- Produces: отчёт с реальными числами и обновлённая база знаний.

- [ ] **Step 1: Прогнать команду на 12 связках**

Run: `manage.py audit_math`
Expected: таблица по 12 строкам, файл `docs/MATH_AUDIT_<дата>.md`, ни одной новой строки в `BacktestResult`.

- [ ] **Step 2: Проверить, что база не изменилась**

Снять `count(*)` до и после, сравнить. Также убедиться, что `approved_for_live` ни у одной строки не изменился.

- [ ] **Step 3: Вписать результат в базу знаний**

В `08 — Математический аппарат` заменить раздел «Где дыра» на фактические числа: сколько связок проходит при `N=16`, `N=776`, `N=12416`; медианный интервал PF; вероятность разорения. В `П11` добавить фактический итог. В Changelog — запись по шаблону.

- [ ] **Step 4: Проверить кодировку**

UTF-8 без BOM, ноль символов замены в изменённых файлах.

- [ ] **Step 5: Коммит**

```bash
git add docs/MATH_AUDIT_*.md
git commit -m "docs: результаты аудита математики оценки"
```
