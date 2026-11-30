# Массовый walk-forward по всем парам: план работ

**Ветка:** `fix/archive-truth`
**Дата:** 01.12.2026
**Проект:** `docs/superpowers/specs/2026-12-01-mass-walkforward-all-pairs-design.md`
**Цель:** один честный прогон по всем парам с историей и вердикт по критерию
пользователя: **≥ 100 сделок, профит-фактор > 1,2, просадка ≤ 20 %**.

## Что выяснено перед планом (факты, а не предположения)

| Факт | Значение | Чем подтверждено |
|---|---|---|
| Пар с историей 2022–2026 | 25 (24 активных + `CSPR`) | запрос к рабочей базе |
| Свечей `1h` у 23 пар | по 42 757 | запрос к базе |
| Нативные `1d` уходят в 2012–2020 | да | `BTC` с 2012-01-01, `ADA` с 2017-11-09 |
| Старых результатов `BacktestResult` | 1051 | запрос к базе |
| Занято `fold_results` | **559 МБ** из 1,2 ГБ базы | `LENGTH(fold_results)` |
| Кто читает `fold_results` | **никто**: ни страницы, ни гейт | grep по проекту |
| Замер `1h`, `trend_breakout` | 27,9 с | прогон на копии базы |
| Замер `1h`, `funding_squeeze` | 80,7 с | то же |
| Замер `1h`, `moderate_trend` | 87,9 с | то же |
| Замер `4h`, `volatility_squeeze` | 6,4 с | то же |
| Замер `1d`, `mean_reversion` | 2,8 с | то же |

Два следствия, которые меняют проект в деталях:

1. **Прогон в рабочую базу писать можно.** Раньше это стоило бы ~450 МБ
   JSON — ровно того, что уже лежит в базе и никто не читает. Если движок
   перестанет писать кривые и списки сделок в массовом режиме, 800 новых
   записей займут ~2–3 МБ. Копия базы и импорт не нужны, а живой воркер
   продолжает работать.
2. **Цифры `1d` не будут совпадать с отчётом 27.11.** Тогда `1d`
   собирался ресемплингом из `1h` и начинался с 2022 года; сейчас в базе
   нативные дневные свечи с 2012–2020. Это не ошибка, но сравнивать
   «до/после» по `1d` нельзя — в отчёте напишем это прямо.

## Архитектура

| Файл | Что делает |
|---|---|
| `apps/strategies/backtest.py` | правка: `store_curves=False` — хранить фолды без кривых и списков сделок, но с суммами выигрышей/проигрышей |
| `apps/strategies/walkforward_report.py` | новый: чистая арифметика сводки (профит-фактор по сделкам, медианы, вердикт) и вёрстка Markdown |
| `scripts/run_full_walkforward.py` | новый: запуск по всем парам, чекпойнт, JSON + MD |
| `apps/strategies/tests_compact_folds.py` | новый: тесты `store_curves` и `_gross_split` |
| `apps/strategies/tests_walkforward_report.py` | новый: тесты сводки |
| `docs/BACKTEST_2026-12-01.md` | новый: итог прогона для чтения человеком |

Арифметика вердикта живёт отдельно от скрипта, потому что именно ей
доверяет пользователь. Её проверяют тесты, а не глаза.

## Task 1. Компактное хранение фолдов

**Зачем:** массовый прогон не должен писать сотни мегабайт JSON, который
никто не читает. Второй раз наступать на те же 559 МБ нельзя.

**Файл:** `apps/strategies/backtest.py`

1. Рядом с `_metrics` добавить две чистые функции:

```python
def _gross_split(trades: list[dict]) -> tuple[float, float]:
    """Сумма выигрышей и сумма проигрышей в процентах от сделки.

    Нужны, чтобы профит-фактор по пулу считался по сделкам, а не
    усреднением готовых PF по парам.
    """
    win = sum(t['return_pct'] for t in trades if t['return_pct'] > 0)
    loss = sum(t['return_pct'] for t in trades if t['return_pct'] < 0)
    return round(win, 4), round(loss, 4)


def _compact_folds(folds: list[dict]) -> list[dict]:
    """Фолды без кривых капитала и списков сделок.

    Массовый прогон на 800 связок писал бы ~450 МБ JSON, а `fold_results`
    не читает ни одна страница и ни один гейт.
    """
    keep = (
        'train_start', 'train_end', 'test_start', 'test_end', 'params',
        'trials', 'oos_net_return_pct', 'oos_max_drawdown_pct', 'oos_sharpe',
        'oos_trades', 'oos_deflated_sharpe', 'confidence',
        'oos_gross_win_pct', 'oos_gross_loss_pct',
    )
    return [{k: fold[k] for k in keep if k in fold} for fold in folds]
```

2. В `run_walk_forward` добавить параметр в конец списка аргументов:

```python
        min_test_bars: int = 10,
        store_curves: bool = True,
```

3. В словарь фолда (там, где `'oos_trade_list'`) добавить две строки —
   **всегда**, независимо от `store_curves`:

```python
                    'oos_gross_win_pct': _gross_split(sim['trades'])[0],
                    'oos_gross_loss_pct': _gross_split(sim['trades'])[1],
```

4. При сохранении результата:

```python
            folds=len(folds), params=folds[-1]['params'], metrics=metrics,
            fold_results=folds if store_curves else _compact_folds(folds),
```

Поведение по умолчанию не меняется: все существующие вызовы получают
кривые, как раньше.

**Тесты:** `apps/strategies/tests_compact_folds.py`

```python
class GrossSplitTests(SimpleTestCase):
    def test_splits_wins_and_losses(self):
        trades = [{'return_pct': 2.0}, {'return_pct': -1.0}, {'return_pct': 0.0}]
        self.assertEqual(_gross_split(trades), (2.0, -1.0))

    def test_empty_trades(self):
        self.assertEqual(_gross_split([]), (0.0, 0.0))


class CompactFoldStorageTests(ResearchTestBase):
    def test_store_curves_false_drops_curve_and_trades(self):
        self.seed_history(bars=420)
        result = BacktestEngine.run_walk_forward(
            self.pair, strategy='trend_breakout', train_days=7, test_days=2,
            step_days=2, min_train_bars=50, min_test_bars=10,
            store_curves=False,
        )
        self.assertGreater(result.folds, 0)
        for fold in result.fold_results:
            self.assertNotIn('oos_curve', fold)
            self.assertNotIn('oos_trade_list', fold)
            self.assertIn('oos_gross_win_pct', fold)
            self.assertIn('oos_gross_loss_pct', fold)
        self.assertIn('profit_factor', result.metrics)

    def test_default_keeps_curves(self):
        self.seed_history(bars=420)
        result = BacktestEngine.run_walk_forward(
            self.pair, strategy='trend_breakout', train_days=7, test_days=2,
            step_days=2, min_train_bars=50, min_test_bars=10,
        )
        self.assertIn('oos_curve', result.fold_results[0])
```

Запуск: `manage.py test apps.strategies.tests_compact_folds apps.strategies.tests`

Коммит: `feat(backtest): компактное хранение фолдов для массовых прогонов`

## Task 2. Модуль сводки (чистая арифметика)

**Файл:** `apps/strategies/walkforward_report.py`

Правила, которые закрепляем:

- профит-фактор по стратегии считается **по сделкам**: сумма выигрышей /
  модуль суммы проигрышей, а не среднее готовых PF по парам;
- если проигрышей нет, PF = 99,0 (как в движке), а в отчёте это
  помечается звёздочкой — иначе цифра выглядит как гарантия;
- медиана считается обычной `statistics.median`, при пустом списке — `None`;
- критерий: `trades >= 100 and pf > 1.2 and dd <= 20.0`;
- связка со статусом `INSUFFICIENT`/`ERROR` в статистику не входит, но
  перечисляется в отдельном разделе.

Публичный интерфейс:

```python
USER_MIN_TRADES = 100
USER_MIN_PROFIT_FACTOR = 1.2
USER_MAX_DRAWDOWN_PCT = 20.0

def pooled_profit_factor(rows: list[dict]) -> float: ...
def median_or_none(values: list[float]) -> float | None: ...
def passes_criterion(row: dict, *,
                     min_trades: int = USER_MIN_TRADES,
                     min_pf: float = USER_MIN_PROFIT_FACTOR,
                     max_dd: float = USER_MAX_DRAWDOWN_PCT) -> bool: ...
def aggregate(rows: list[dict]) -> list[dict]: ...
def render_markdown(rows: list[dict], meta: dict) -> str: ...
```

`aggregate` возвращает по одной строке на пару (стратегия, таймфрейм):

`strategy`, `timeframe`, `connections`, `trades`, `profit_factor`,
`median_oos_net_pct`, `median_dd_pct`, `worst_dd_pct`,
`positive_connections`, `passed_connections`.

`render_markdown` собирает разделы:

1. шапка: дата, git-хеш, окна, число пар и прогонов, источник базы;
2. **вердикт по критерию** — таблица, одна строка на пару
   (стратегия, таймфрейм), с колонками «сделок / PF / медианная
   просадка / прошло ли»;
3. связки, прошедшие критерий (пара + стратегия + ТФ);
4. все связки по стратегиям (сводка выше);
5. убыточные связки со ≥ 100 сделок — чтобы не возвращаться к ним;
6. нехватка данных и ошибки.

**Тесты:** `apps/strategies/tests_walkforward_report.py`

```python
class PooledProfitFactorTests(SimpleTestCase):
    def test_pooled_by_trades_not_average_of_pairs(self):
        rows = [
            {'gross_win_pct': 300.0, 'gross_loss_pct': -100.0},   # PF 3.0
            {'gross_win_pct': 10.0, 'gross_loss_pct': -100.0},    # PF 0.1
        ]
        self.assertAlmostEqual(pooled_profit_factor(rows), 310 / 200)

    def test_no_losses_gives_max(self):
        self.assertEqual(
            pooled_profit_factor([{'gross_win_pct': 5.0, 'gross_loss_pct': 0.0}]),
            99.0,
        )

    def test_no_trades_gives_zero(self):
        self.assertEqual(pooled_profit_factor([]), 0.0)


class CriterionTests(SimpleTestCase):
    def _row(self, trades=100, pf=1.3, dd=10.0):
        return {'trades': trades, 'profit_factor': pf,
                'oos_max_drawdown_pct': dd, 'status': 'PASSED'}

    def test_boundary_values(self):
        self.assertTrue(passes_criterion(self._row()))
        self.assertFalse(passes_criterion(self._row(trades=99)))
        self.assertFalse(passes_criterion(self._row(pf=1.2)))   # строго больше
        self.assertFalse(passes_criterion(self._row(dd=20.1)))

    def test_insufficient_is_not_a_pass(self):
        row = self._row()
        row['status'] = 'INSUFFICIENT'
        self.assertFalse(passes_criterion(row))


class AggregateTests(SimpleTestCase):
    def test_groups_by_strategy_and_timeframe(self):
        rows = [
            {'strategy': 'a', 'timeframe': '1h', 'status': 'PASSED',
             'trades': 60, 'gross_win_pct': 10.0, 'gross_loss_pct': -5.0,
             'profit_factor': 2.0, 'oos_net_return_pct': 5.0,
             'oos_max_drawdown_pct': 10.0},
            {'strategy': 'a', 'timeframe': '1h', 'status': 'FAILED',
             'trades': 40, 'gross_win_pct': 5.0, 'gross_loss_pct': -10.0,
             'profit_factor': 0.5, 'oos_net_return_pct': -3.0,
             'oos_max_drawdown_pct': 30.0},
            {'strategy': 'a', 'timeframe': '4h', 'status': 'PASSED',
             'trades': 10, 'gross_win_pct': 1.0, 'gross_loss_pct': -1.0,
             'profit_factor': 1.0, 'oos_net_return_pct': 0.0,
             'oos_max_drawdown_pct': 5.0},
        ]
        out = {(r['strategy'], r['timeframe']): r for r in aggregate(rows)}
        row = out[('a', '1h')]
        self.assertEqual(row['trades'], 100)
        self.assertAlmostEqual(row['profit_factor'], 15.0 / 15.0)
        self.assertEqual(row['worst_dd_pct'], 30.0)
        self.assertEqual(row['connections'], 2)
        self.assertEqual(out[('a', '4h')]['trades'], 10)

    def test_insufficient_excluded_from_stats(self):
        rows = [{'strategy': 'a', 'timeframe': '1h', 'status': 'INSUFFICIENT',
                 'trades': 0, 'gross_win_pct': 0.0, 'gross_loss_pct': 0.0,
                 'profit_factor': 0.0, 'oos_net_return_pct': 0.0,
                 'oos_max_drawdown_pct': 0.0}]
        self.assertEqual(aggregate(rows), [])
```

Запуск: `manage.py test apps.strategies.tests_walkforward_report`

Коммит: `feat(research): сводка массового walk-forward с профит-фактором по сделкам`

## Task 3. Скрипт прогона

**Файл:** `scripts/run_full_walkforward.py`

```python
"""Массовый walk-forward: все пары с историей x 8 стратегий x 4 таймфрейма."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')

STRATEGIES = [
    'trend_breakout', 'triple_supertrend', 'ema_supertrend', 'moderate_trend',
    'funding_squeeze', 'wave_reversal', 'mean_reversion', 'volatility_squeeze',
]
# Окна как в замере 27.11: иначе цифры не с чем сравнивать.
WINDOWS = {
    '1h': (180, 60, 60),
    '4h': (180, 60, 60),
    '12h': (240, 90, 90),
    '1d': (365, 120, 120),
}
WARMUP_CANDLES = 250
```

Рабочий процесс `_run_task(task)`:

- `task = (pair_id, timeframe, strategies, train_days, test_days, step_days)`;
- `django.setup()`, `close_old_connections()`, взять пару;
- по каждой стратегии: `run_walk_forward(..., store_curves=False)`
  в `try/except`; при исключении строка со `status='ERROR'` и текстом;
- суммы берутся из результата:
  `gross_win = sum(f.get('oos_gross_win_pct') or 0 for f in res.fold_results)`,
  аналогично `gross_loss`;
- вернуть `(symbol, elapsed, rows)`.

`main()`:

1. Разобрать аргументы: `--workers 8`, `--timeframes 1h 4h 12h 1d`,
   `--strategies` (по умолчанию все восемь), `--exchange Research`,
   `--pairs` (фильтр по символам, для дымового прогона), `--resume`,
   `--out` (по умолчанию `reports/walkforward_all_pairs_<дата>`).
2. Отобрать пары: `TradingPair.objects.filter(exchange__name__startswith='Research')`.
3. Для каждой пары и таймфрейма проверить, что свечей хватает:
   `bars_needed = WARMUP_CANDLES + test_days * 1440 // TIMEFRAME_MINUTES[tf]`.
   Если меньше — связка не запускается и попадает в раздел «нехватка данных».
4. Задачи по одной на пару и таймфрейм (25 × 4 = до 100 задач),
   `ProcessPoolExecutor(max_workers=args.workers)`.
5. После каждой готовой задачи — дописать строки в JSON-чекпойнт
   `reports/<name>.checkpoint.json` и напечатать прогресс
   `[07/100] BTC/USDT:USDT 1h (42.1s) | trend_breakout=+24.2% ...`.
6. В конце — `render_markdown`, записать `.md` и `.json`, напечатать путь.

`--resume`: перед запуском дочитать чекпойнт, выбросить уже посчитанные
тройки (символ, стратегия, таймфрейм). Чекпойнт — единственный источник
истины о проделанном: в базе от прошлых замеров лежат 1051 запись, и
отличить «сегодняшние» от «ноябрьских» по дате ненадёжно.

Важно: `run_walk_forward` сам пишет результат в базу — скрипт ничего не
сохраняет вручную, только собирает сводку.

Прогноз времени по замерам: `1h` ≈ 330 с на пару, `4h` ≈ 90 с,
`12h` ≈ 60 с, `1d` ≈ 40 с; итого ≈ 13 000 с на одном ядре, на 8 процессах
**30–45 минут**.

Проверка на малом объёме перед полным прогоном:

```
python scripts/run_full_walkforward.py --pairs BTC/USDT:USDT --timeframes 1d
```

Коммит: `feat(research): скрипт массового walk-forward по всем парам`

## Task 4. Полный прогон и отчёт

1. Убедиться, что воркер и веб работают (они не мешают: прогон читает
   свечи, пишет по одной короткой записи на связку).
2. Запустить в фоне:

```
$env:PYTHONPATH=(Get-Location).Path
$env:DATABASE_PATH="D:/qrconsult_backup/nautilus/db.sqlite3"
python scripts/run_full_walkforward.py --workers 8
```

3. После окончания:
   - сверить число строк: 25 пар × 4 ТФ × 8 стратегий за вычетом
     пропущенных по нехватке свечей;
   - проверить, что размер базы вырос на единицы мегабайт, а не сотни:
     `LENGTH(fold_results)` по новым записям;
   - проверить `database is locked` в логе воркера — должно остаться 0;
   - открыть `/signals/` и страницу лаборатории: новые результаты видны,
    Profit Factor считается.
4. Ключевые цифры отчёта выписать в `docs/BACKTEST_2026-12-01.md`:
   что прошло критерий, что мертво, где не хватило данных.

## Task 5. Документация и итог

`docs/BACKTEST_2026-12-01.md`:

- параметры прогона и git-хеш;
- таблица «стратегия × таймфрейм» с вердиктом по критерию;
- прямые выводы: какие стратегии/таймфреймы стоит гонять на живых данных,
  какие закрыть;
- честная оговорка: `1d` считается по нативным свечам с 2012–2020, а не
  по ресемплингу с 2022, поэтому с отчётом 27.11 сравним только `1h`/`4h`;
- оговорка вторая: walk-forward снижает риск самообмана, но не убирает
  его; критерий 100 сделок — минимум, а не гарантия.

В `docs/superpowers/plans/2026-11-30-archive-truth.md` отметить пункт
«прогнать walk-forward по всем парам» как выполненный со ссылкой на отчёт.

Коммит: `docs: итоги массового walk-forward по всем парам`

## Чего этот план не делает

- Не трогает `studio_rules` и портфельный моментум.
- Не чистит 559 МБ старых `fold_results` — отдельная задача, если
  понадобится бэкап побыстрее.
- Не включает реальные деньги и не меняет гейт LIVE.
- Не обещает прибыли: прогон отвечает только на вопрос «что не проходит
  в принципе».
