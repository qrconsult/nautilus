# Архитектура производительности и процессной изоляции Nautilus (Подход A)

**Дата:** 2026-11-27  
**Статус:** На согласовании (после выбора Подхода A)  
**Затрагиваемые подсистемы:** `apps/core`, `apps/market_data`, `apps/strategies`, `apps/execution`, `scripts/`, `templates/`

---

## 1. Контекст и диагноз

### 1.1. Почему веб-интерфейс и терминал работали медленно
По профилированию и замерам локального сервера (`cProfile` и замеры HTTP-эндпоинтов после первичного внедрения `evaluation_cache()`):
1. **Синхронный пересчёт стратегий на каждом `GET`-запросе:**
   - `signals_desk_view` (`apps/execution/views.py`) и `api_terminal_bootstrap` (`apps/execution/terminal_api.py`) на каждый открытый экран выполняют цикл по всем активным торговым парам (`18` пар), вычисляя мульти-таймфреймную матрицу (`1h`, `4h`, `12h`, `1d`) и стратегии (`AUTO` / `ALL`, до 6 стратегий -> ~108 расчётов индикаторов и сигналов).
   - Даже после внедрения внутризапросного кэша свечей `evaluation_cache()` (`apps/market_data/quality.py`) холодный/повторный рендер остаётся тяжёлым для интерактивного UI: `/signals/` выполняется около `2.85s` (`SIG2`), `/api/terminal/bootstrap/` — около `1.0s` (`BOOT2`).
2. **Конкуренция веб-сервера и планировщика в одном процессе:**
   - HTTP-обработчики `dashboard_view`, `signals_desk_view` и `api_signals_live_view` вызывают `RuntimeServiceManager.ensure_scheduler_running()`, запуская фоновый цикл `run_market_data_scheduler()` как daemon-поток внутри процесса `runserver`.
   - При сетевых запросах CCXT, парсинге и записи в SQLite (WAL) этот поток делит один GIL Python и блокировки записи БД с веб-запросами (вплоть до высокой загрузки CPU веб-процессом и зависаний `/api/terminal/bootstrap/`).
3. **Квадратичные участки `O(N * period)` в `BacktestEngine`:**
   - `_bollinger_stats()` (`apps/strategies/backtest.py:150-159`) на каждом баре создаёт срез окна `closes[i - period + 1 : i + 1]` и дважды проходит по окну (`sum(window)`, `sum((x - m) ** 2)`).
   - `_signal_breakout()` (`apps/strategies/backtest.py:570-571`) на каждом баре заново вычисляет `max(b.high for b in bars[i - lookback : i])` и `min(b.low for b in bars[i - lookback : i])` (особенно заметно при `lookback=55` и переборе сетки `_optimize` / `run_walk_forward`).

### 1.2. Почему не переписываем проект на Rust
- Узкое место системы — **архитектурное** (синхронный пересчёт 108 сценариев в HTTP GET + работа планировщика внутри веб-процесса + два `O(N * period)` цикла), а не скорость интерпретатора Python как таковая.
- На 18–50 парах и 500–2000 барах чистый Python в алгоритме `O(N)` обрабатывает индикатор за доли миллисекунды, а чтение предрасчитанной таблицы из БД сводит время ответа `GET`-эндпоинтов к десяткам миллисекунд без добавления цепочки сборки Cargo/PyO3/maturin на Windows и в Docker.

---

## 2. Цели, не-цели, анти-цели и ограничения

### Цели
1. **Мгновенная загрузка `/signals/` и `/api/terminal/bootstrap/`:** перевод чтения радара на предрасчитанные снимки в БД (`RadarSnapshot`) с целевым временем ответа `<= 250 ms` на тёплом кэше для 18 пар на SQLite WAL (0 расчётов индикаторов при наличии актуальных снимков).
2. **Строгая изоляция процессов (Web != Scheduler Worker):** прекращение автозапуска планировщика из HTTP view; запуск локального стека одной командой (`scripts/start_dev.ps1`) как двух независимых ОС-процессов (`runserver` + `manage.py run_scheduler`), аналогично `docker-compose.yml` (`web` + `scheduler`).
3. **Прозрачная наблюдаемость свежести:** распознавание локального `manage.py run_scheduler` как авторизованного внешнего воркера и отображение возраста снимков радара и heartbeat планировщика в UI и API.
4. **Алгоритмическое ускорение `BacktestEngine` до `O(N)` на чистом Python:** устранение квадратичных циклов в `_bollinger_stats` и `_signal_breakout` с побитово/численно эквивалентным результатом и полным сохранением правила отсутствия lookahead.

### Не-цели
- Переписывание логики стратегий, порогов входа/выхода, риск-политик или UI-компоновки терминала.
- Внедрение Rust/Cython-расширений или обязательного внешнего Redis в локальной разработке (система должна оставаться работоспособной с одной БД SQLite без ключей биржи и без внешних сервисов).
- Перенос веб-запросов на WebSocket/ASGI (достаточно текущих JSON/HTML-эндпоинтов с быстрыми чтениями из БД).

### Анти-цели
- **Нельзя молча показывать устаревшие данные без индикации:** при просрочке снимка > 15 минут или отсутствии воркера пользователь должен видеть явный статус свежести и иметь рабочий путь ручного обновления (`scan_now` / кнопка запуска).
- **Нельзя оставлять осиротевшие процессы `python.exe`:** скрипт запуска `scripts/start_dev.ps1` обязан корректно завершать процесс планировщика при остановке веб-сервера (`Ctrl+C`).
- **Нельзя допустить расхождение live/backtest и lookahead:** оптимизированный `BacktestEngine` должен давать идентичные сигналы и сделки с эталонной реализацией на реальных и синтетических ценах (включая ценовые уровни порядка `$100,000`).

### Технические ограничения
- ОС разработки: Windows, Python `>=3.13` (`.venv\Scripts\python.exe`), БД по умолчанию `db.sqlite3` в режиме WAL (`apps/core/apps.py`).
- Продакшен-профиль: `docker-compose.yml` (`postgres`/`timescaledb`, `redis`, `web` под `gunicorn`, `scheduler` под `manage.py run_scheduler` с `NAUTILUS_SCHEDULER_SOURCE=docker`).
- Без внешнего `REDIS_URL` Django использует `LocMemCache`, который **не разделяется** между отдельными ОС-процессами — поэтому общим хранилищем снимков между `run_scheduler` и веб-процессом должна быть БД (модель Django).
- Сохранение совместимости с существующими тестами в `apps/core/tests_heartbeat.py` (`source='docker'` -> external True, `source='in_app'` -> external False).

---

## 3. Рассмотренные альтернативы

| Критерий | Подход A (выбран): DB-снимки `RadarSnapshot` + 2 ОС-процесса + `O(N)` Python | Подход B: Обязательный Redis + Celery/RQ + раздельный стек | Подход C: Вычислительное ядро на Rust (`PyO3`/`maturin`) |
| --- | --- | --- | --- |
| Операционная надёжность (Windows + Docker) | Высокая: одна БД (SQLite WAL / PostgreSQL), ноль новых демонов | Средняя на Windows (нужен Redis-сервер и отдельные очереди) | Средняя (нужен Cargo/MSVC/wheels для Windows и Linux CI) |
| Скорость `/signals/` и `/api/terminal/bootstrap/` | `O(1)` чтение из БД (~50–200 ms) | Быстро (~50 ms), но теряется при рестарте без AOF/RDB | Не решает главную проблему синхронного пересчёта 108 веток на GET |
| Скорость бэктестов | `O(N)` на чистом Python (рост в разы на длинных окнах и grid search) | Без изменений | Максимальная на >100k баров |
| Сложность сопровождения | Минимальная (100% Python/Django) | Повышенная | Высокая (два языка, FFI-граница) |

**Выбор:** **Подход A** закрывает 100% пользовательской проблемы скорости отклика и зависаний с минимальной операционной сложностью. При необходимости в будущем возможна точечная замена вычислительного ядра без изменения контракта `RadarSnapshot`.

---

## 4. Архитектура и интерфейсы

### 4.1. Модель `RadarSnapshot` и сервис предрасчёта

#### Размещение модели (без циклических импортов)
Модель `RadarSnapshot` размещается в `apps/strategies/models.py` (рядом со `StrategyParams`, `BacktestResult` и `CarryPosition`), поскольку `apps/strategies` уже зависит от `exchanges.ExchangeAccount` и `market_data.TradingPair`, тогда как `apps/market_data/models.py` не импортирует `exchanges` или `strategies`.

#### Схема `RadarSnapshot`
- `account`: `ForeignKey(ExchangeAccount, on_delete=models.CASCADE, related_name='radar_snapshots')`
- `pair`: `ForeignKey(TradingPair, on_delete=models.CASCADE, related_name='radar_snapshots')`
- `strategy_mode`: `CharField(max_length=32, db_index=True)` (`AUTO`, `ALL`, `TRIPLE_SUPERTREND`, `TREND_BREAKOUT`, `VOLATILITY_SQUEEZE`, `MEAN_REVERSION`, `MODERATE_TREND`, `FUNDING_SQUEEZE`, `STUDIO_ACTIVE`)
- `action`: `CharField(max_length=8, default='HOLD', db_index=True)` (`LONG` / `SHORT` / `HOLD` — итог `evaluate_active_strategy_multitf`)
- `timeframe`: `CharField(max_length=8, default='4h')` (выбранный лучший ТФ для `ALL`/`AUTO` или целевой ТФ)
- `signal_at`: `DateTimeField(null=True, blank=True)`
- `last_closed_bar_ts`: `DateTimeField(null=True, blank=True)`
- `mark_price`: `DecimalField(max_digits=20, decimal_places=8, null=True, blank=True)`
- `funding_rate`: `FloatField(null=True, blank=True)`
- `change_24h_pct`: `FloatField(null=True, blank=True)` (из свечей `1h`/`4h`, предрасчитано при построении снимка)
- `volume_24h_usd`: `FloatField(null=True, blank=True)`
- `open_interest_usd`: `FloatField(null=True, blank=True)`
- `has_candles`: `BooleanField(default=False)`
- `scan_payload`: `JSONField(default=dict)` — сериализованный словарь результата `evaluate_active_strategy_multitf(...)`:
  - верхнеуровневые поля (`action`, `strategy`, `reason`, `entry`, `stop_loss`, `take_profit`, `confidence`, `timeframe`, `signal_at`, `source_timeframe`, `strategy_mode`, `price_change_pct`, `funding_rate`);
  - `tf_matrix`: компактная матрица `1h`, `4h`, `12h`, `24h` (`tf`, `label`, `action`, `strategy`, `signal_at`, `entry`, `stop_loss`, `take_profit`, `reason`);
  - `evals_by_tf`: словарь `{'1h': ..., '4h': ..., '12h': ..., '1d': ...}` с сохранением компактных скалярных `metrics` (включая `bull_supertrends` и `bear_supertrends`), без сырых массивов баров.
- `computed_at`: `DateTimeField(auto_now=True, db_index=True)`
- `Meta`:
  - `unique_together = ('account', 'pair', 'strategy_mode')`
  - индекс `(account, strategy_mode, action)`

#### Сервис `RadarSnapshotService` (`apps/strategies/snapshots.py`)
1. `STALE_AFTER_MINUTES = 15` (единообразно с `external_scheduler_active()`).
2. `effective_strategy_mode(global_settings) -> str`: использует правило разрешения из `apps/strategies/resolver.py` — если в `StrategyStudioService` активен кастомный rule/ensemble override (не встроенная стратегия), возвращает `'STUDIO_ACTIVE'`, иначе `global_settings.strategy_mode`.
3. `build_scan_payload(multi_scan: dict) -> dict`: нормализует все `datetime`/`Decimal` в JSON-совместимый формат (`isoformat()` / `float`), сохраняя `tf_matrix`, `evals_by_tf` и компактные `metrics` (в т.ч. `bull_supertrends`/`bear_supertrends`), отбрасывая крупные/сырые массивы свечей.
4. `refresh_for_account(account, *, pairs=None, strategy_modes=None, global_settings=None, metric_by_pair=None) -> list[RadarSnapshot]`:
   - Оборачивает цикл в один `with evaluation_cache():` на аккаунт, чтобы свечи и 24h-статистика (`get_pair_market_snapshot`) читались из БД однократно.
   - В планировщике пересчитывает набор `{effective_strategy_mode(global_settings), global_settings.strategy_mode, 'AUTO', 'ALL'}`.
   - Выполняет короткую пакетную запись в БД внутри `transaction.atomic()` (`bulk_update` существующих + `bulk_create` новых), минимизируя время удержания write-lock в SQLite.
5. `get_or_compute_for_account(account, pairs, *, strategy_mode, global_settings=None, metric_by_pair=None) -> tuple[dict[int, RadarSnapshot], dict]`:
   - Одним запросом загружает `RadarSnapshot` для `(account, pair__in=pairs, strategy_mode=strategy_mode)`.
   - **Write-through только при отсутствии строки:** если снимок для конкретной пары ещё не существует в БД (новая монета или первый выбор редкого `radar_strategy`), пересчитываются и сохраняются **только отсутствующие пары** внутри `evaluation_cache()`.
   - **Поведение при `is_stale == True` (`computed_at` старше 15 минут):** существующие снимки возвращаются **как есть за `O(1)` без синхронного пересчёта на `GET`**, а метаданные возвращают `is_stale=True` и `age_minutes` для предупреждения в UI.
6. `invalidate(*, account=None, pair=None, strategy_mode=None)`: удаляет неактуальные снимки при изменении конфигурации стратегии или правил Studio.

#### Точки интеграции, свежесть данных и чтение на `GET`
- **Чтение `/signals/` (`signals_desk_view`):**
  - Загружает снимки через `RadarSnapshotService.get_or_compute_for_account(..., strategy_mode=radar_strategy)`.
  - Актуальная `mark_price` и `funding_rate` подмешиваются одним batch-запросом по последним `DerivativesMetric` (вместо N per-pair запросов).
  - `rotate_stale_proposals(account)` вызывается на `GET` **только при наличии просроченных или пробитых заявок** (`exists()`-предпроверка без записи в БД на чистом пути), либо в `POST` / `/api/signals/live/` / планировщике.
- **Чтение `/api/terminal/bootstrap/` (`api_terminal_bootstrap`):**
  - Читает снимки по ключу `RadarSnapshotService.effective_strategy_mode(global_settings)` и использует `evals_by_tf.get('4h')` (fallback на верхний уровень `scan_payload`) — это полностью сохраняет прежний 4h-контракт watchlist (согласованный с `api_terminal_chart`) и поля `bull_supertrends` / `bear_supertrends`.
  - Для `change_24h_pct`, `volume_24h_usd`, `open_interest_usd`, `has_candles` читает предрасчитанные поля `RadarSnapshot` + один batch-запрос `DerivativesMetric` для свежей `mark_price` и `funding_pct` (убирая 36 per-pair SQL-запросов `get_pair_market_snapshot(p)` в горячем цикле).
  - Убирает синхронный вызов `rotate_stale_proposals(account)` из `GET /api/terminal/bootstrap/` (фильтр `expires_at__gt=now` уже скрывает истёкшие заявки на чтении, а перевод статусов выполняет планировщик и `/api/signals/live/`).
- **Обновление и сбор свечей:**
  - `run_market_data_scheduler()` (`apps/market_data/tasks.py`): сохраняет проверку закрытых баров по `('1h', '4h', '12h', '1d')` (запрос к бирже выполняется только при появлении нового закрытого бара и нехватке свечей в БД, что для `12h`/`1d` происходит 1–2 раза в сутки и почти не добавляет трафика в 5-минутном цикле) и в конце цикла по каждому активному счёту вызывает `RadarSnapshotService.refresh_for_account(...)`.
  - `signals_desk_view` -> `action == 'scan_now'`: загружает с биржи запрошенные `scan_tfs` (плюс `'1h'` при необходимости), затем обновляет `RadarSnapshot` для `scan_strategy` из локальных свечей БД (`refresh_for_account(..., strategy_modes={scan_strategy})`).
  - `_scan_pairs` (ручное обновление в Терминале): после загрузки свечей/деривативов обновляет `RadarSnapshot` для `{effective_strategy_mode(global_settings), 'AUTO'}`.
  - `set_strategy_mode` и сохранение/активация правила в `StrategyStudioService`: вызывают `RadarSnapshotService.invalidate(...)` (для `STUDIO_ACTIVE` / сменённого режима).

---

### 4.2. Изоляция процессов (`Web != Scheduler`) и единый запуск на Windows

#### Изменения в веб-слое и планировщике
1. **Удаление автозапуска из HTTP views:**
   - Убрать вызовы `RuntimeServiceManager.ensure_scheduler_running()` из `dashboard_view` (`apps/execution/views.py:72`), `signals_desk_view` (`views.py:1152`) и `api_signals_live_view` (`views.py:1895`).
   - Веб-процесс никогда не запускает фоновые циклы сбора рынка сам по себе при обработке страниц.
   - Ручное включение через `POST /api/system/services/` (`service='scheduler', action='start'` для staff) сохраняется как аварийный fallback для режима запуска без воркера (и по-прежнему возвращает `409 Conflict`, если активен внешний планировщик).
2. **Маркер внешнего локального воркера (`worker`):**
   - В `apps/market_data/management/commands/run_scheduler.py` в начале `Command.handle()` устанавливается:
     ```python
     os.environ.setdefault('NAUTILUS_SCHEDULER_SOURCE', 'worker')
     ```
     В Docker `docker-compose.yml` уже задаёт `NAUTILUS_SCHEDULER_SOURCE: docker`, поэтому в контейнере сохраняется значение `'docker'`, а при локальном запуске `manage.py run_scheduler` записывается `'worker'`.
   - В `apps/market_data/tasks.py` в `SystemHeartbeat.details` дополнительно сохраняются `'pid': os.getpid()` и `'interval_min': 5`.
   - В `RuntimeServiceManager.external_scheduler_active()` (`apps/core/runtime_manager.py:145-155`) условие расширяется до:
     ```python
     (hb.details or {}).get('source') in ('docker', 'worker') and age_minutes <= 15
     ```
     Тесты `apps/core/tests_heartbeat.py` (`'docker'` -> `True`, `'in_app'` -> `False`) остаются полностью зелёными.
3. **Скрипт единого запуска на Windows (`scripts/start_dev.ps1`):**
   - Проверяет наличие `D:\qrconsult_backup\nautilus\.venv\Scripts\python.exe`.
   - Проверяет состояние схемы БД (`python manage.py migrate --check` -> при необходимости применяет миграции либо явно уведомляет).
   - Проверяет доступность порта `8000` (предупреждение, если порт уже занят старым процессом).
   - Запускает процесс 1: `.venv\Scripts\python.exe manage.py run_scheduler` (фоновый дочерний процесс с перенаправлением вывода/логов в `logs\scheduler_dev.log` или отдельный поток).
   - Запускает процесс 2: `.venv\Scripts\python.exe manage.py runserver 127.0.0.1:8000` на переднем плане внутри `try { ... } finally { ... }`.
   - В блоке `finally` гарантированно останавливает дочерний процесс `run_scheduler` по PID (`Stop-Process -Id $schedProc.Id -Force`), исключая утечку процессов.
4. **Троттлинг тяжёлых вторичных задач в `run_scheduler.py`:**
   - В `run_full_cycle()` сначала всегда выполняется `run_market_data_scheduler()` (чтобы `worker` heartbeat и `RadarSnapshot` появлялись через несколько секунд после старта).
   - `backfill_funding()` (30-дневная история funding по CCXT) выполняется с интервалом не чаще 1 раза в 60 минут, а `sync_rss()` — не чаще 1 раза в 15 минут (таймстемпы последнего запуска хранятся в процессе/heartbeat), чтобы не перегружать 5-минутные циклы в локальной разработке.
5. **Индикация в UI (`dashboard.html`, `signals_desk.html`, `/api/system/services/`, `/api/signals/live/`):**
   - `/api/system/services/` принимает опциональный `?account_id=<id>` (по умолчанию берёт `RadarSnapshot` первого активного счёта пользователя или возвращает `snapshots_age_minutes=None, snapshots_stale=False`, если счетов/снимков у пользователя нет — совместимо с `tests_heartbeat.py`).
   - В ответах `/api/system/services/` и `/api/signals/live/` передаются `source` (`docker` / `worker` / `in_app` / `none`), `age_minutes`, `authoritative`, `snapshots_age_minutes` и `snapshots_stale`.
   - Если внешний воркер не активен (`authoritative == False` и in-app не запущен), в интерфейсе выводится чёткая подсказка: планировщик остановлен, для локальной работы запустите `scripts\start_dev.ps1` (или `python manage.py run_scheduler`).

---

### 4.3. Чисто-Python `O(N)` оптимизация `BacktestEngine`

Все оптимизации выполняются в `apps/strategies/backtest.py` без изменения математических определений и без lookahead.

#### 1. Скользящий `_bollinger_stats(closes, period=20, std_mult=2.0)` за `O(N)`
Проблема наивной формулы `E[X^2] - E[X]^2` при ценах порядка `100,000` (`BTC/USDT`) — катастрофическая потеря точности во float64 (`(10^5)^2 = 10^{10}` при дисперсии порядка `10^4`).

Решение — **сдвинутое скользящее окно с периодическим переякорением** (`anchor = closes[anchor_idx]`):
- Отслеживаем приращения `d = x - anchor`, накапливая `sum_d` и `sum_d2` за `O(1)` на шаг (`i >= period`).
- Раз в `REANCHOR_STEP = max(period, 256)` баров полностью пересчитываем `anchor`, `sum_d`, `sum_d2` по текущему окну `[i - period + 1 .. i]`.
- Амортизированная сложность остаётся строгой `O(N)` (~1/256 прохода на бар), а отклонение от эталонного двухпроходного расчёта `sum((x - m)**2)` не превышает `1e-9` даже на высоких ценовых уровнях.
- Ограничения `period <= 1`, `n < period`, `sd <= 1e-12 -> zscore = 0.0` и индексация строго по `[i - period + 1 .. i]` сохраняются полностью.

#### 2. Монотонный `deque` для Donchian-канала (`_donchian`) в `_signal_breakout`
- Добавить helper `_donchian(bars: list[Bar], lookback: int) -> tuple[list[float | None], list[float | None]]` в `apps/strategies/backtest.py` на базе двух монотонных `collections.deque`:
  - На шаге `i >= lookback` массивы `dc_upper[i]` и `dc_lower[i]` содержат максимум `high` и минимум `low` строго по окну `[i - lookback .. i - 1]` (текущий бар `i` добавляется в деки **после** записи `dc_upper[i]` / `dc_lower[i]`, сохраняя анти-lookahead инвариант строки 568).
- Подключить `dc_upper` и `dc_lower` в `BacktestEngine._build_indicators(bars, 'trend_breakout', params)`.
- **Критично для кэша сетки:** в `BacktestEngine._indicator_cache_key(strategy, params)` (`apps/strategies/backtest.py:1196-1203`) для `'trend_breakout'` обязательно включить `int(params.get('lookback', 20))` в кортеж ключа (ранее `'trend_breakout'` кэшировался только по `(ema_fast, ema_slow, ema_trend)`), чтобы варианты сетки `lookback=20` и `lookback=55` не перезаписывали каналы друг друга!
- В `_signal_breakout` читать `indicators['dc_upper'][i]` и `indicators['dc_lower'][i]` за `O(1)`, сохраняя fallback на прежний расчёт только если передан внешний словарь `precomputed_indicators` без этих ключей.

---

## 5. План верификации

1. **Юнит- и интеграционные тесты `RadarSnapshot` и процессной изоляции:**
   - Проверка корректного создания/обновления `RadarSnapshot` через `RadarSnapshotService.refresh_for_account` и отсутствия дублей по `(account, pair, strategy_mode)`.
   - Тест `assertNumQueries` / mock-подсчёт вызовов `evaluate_active_strategy_multitf` и `get_pair_market_snapshot` на тёплых `GET /signals/` и `GET /api/terminal/bootstrap/`: счётчик вызовов оценки стратегий == `0`, нет N+1 запросов к `Candle` / `DerivativesMetric`, сохранена `4h`-совместимость watchlist в Терминале (`bull_supertrends`, `bear_supertrends`) и `STUDIO_ACTIVE` override.
   - Тест просроченного снимка (`computed_at > 15 мин`): `GET` возвращает `is_stale=True` и не запускает синхронный пересчёт (`0` вызовов оценки и `0` записей в БД при отсутствии новых/просроченных заявок).
   - Тест write-through на промахе: переключение на новый `radar_strategy` или добавление новой пары достраивает только недостающие снимки; повторный `GET` делает 0 вызовов оценки.
   - Тест инвалидации при `scan_now`, `_scan_pairs`, `set_strategy_mode` и изменении правил `StrategyStudioService`.
   - Тесты `RuntimeServiceManager` и `run_scheduler`:
     - `GET /`, `GET /signals/`, `GET /api/signals/live/` **не** вызывают `ensure_scheduler_running`.
     - Heartbeat с `details={'source': 'worker'}` распознаётся `external_scheduler_active() == True` и блокирует дублирующий in-app старт (`409`), при сохранении прохождения всех тестов `apps/core/tests_heartbeat.py` (`'docker'` -> `True`, `'in_app'` -> `False`).
     - В `run_scheduler.run_full_cycle()` `run_market_data_scheduler()` выполняется в каждом цикле, а `backfill_funding()` и `sync_rss()` троттлятся (`60 мин` и `15 мин` соответственно).
2. **Тесты эквивалентности и скорости `BacktestEngine`:**
   - Сравнение оптимизированного `_bollinger_stats` с эталонным расчётом на высокоамплитудных данных (`close ~ 95_000`) и случайных/реальных сериях: максимальное расхождение `< 1e-9`.
   - Сравнение `_donchian` + `_signal_breakout` с эталонным `max/min` по `[i - lookback : i]`: 100% совпадение значений и границ; проверка раздельного кэширования `lookback=20` и `lookback=55` в `_optimize`.
   - Регрессия `BacktestEngine.simulate` для `mean_reversion`, `volatility_squeeze`, `trend_breakout`: побайтовое/точное совпадение списка `trades`, `curve` и `metrics`.
   - Отдельный тест на отсутствие lookahead (модификация будущего бара `i+1..n` не меняет индикаторы/сигналы на баре `i`).
3. **Замер производительности (после реализации на реальной БД `db.sqlite3` через Django test client / скрипт):**
   - `GET /signals/?account_id=1`: целевое время `<= 250 ms` (снижение с `~2.85 s`).
   - `GET /api/terminal/bootstrap/?account_id=1`: целевое время `<= 250 ms` (снижение с `~1.0 s`).
   - Запуск `scripts/start_dev.ps1`: проверка старта обоих процессов, появления heartbeat `source='worker'` и корректного завершения процесса планировщика при остановке скрипта.
