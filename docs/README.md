# Nautilus — Документация системы

**Nautilus (Crypto Combine)** — локальное SaaS-приложение для анализа криптовалютных рынков, торговли по сигналам без API-ключей (`MANUAL`), симуляции (`PAPER`), автоматического исполнения (`LIVE`), межбиржевого арбитража, поиска по базе знаний (RAG) и работы с внешними ИИ-агентами через MCP.

---

## 1. Технологический стек

- **Backend:** Python 3.13 (`uv`), Django 6.1.2 (в `pyproject.toml` указано `>=5.1`, фактическая версия зафиксирована в `uv.lock`), SQLite (WAL) или PostgreSQL/TimescaleDB, CCXT (100+ криптобирж).
- **Frontend:** Единый тёмный SaaS App Shell (`templates/base_app.html`, `static/css/nautilus-ds.css`), TradingView Lightweight Charts v4.2.1 (`static/js/lightweight-charts.js`, локальный файл), TradingView Embed (`static/js/tv.js`), Bootstrap 5.3.3. Сборка фронтенда (Node/Vite) не требуется. Bootstrap и иконки подключаются с `cdn.jsdelivr.net`: без интернета деградирует оформление, но графики остаются локальными.
- **Фоновая автоматизация и производительность:** тяжёлый расчёт мульти-ТФ стратегий вынесен в предрасчитанные БД-снимки `RadarSnapshot` (`apps/strategies/snapshots.py`), поэтому `/signals/` и `/api/terminal/bootstrap/` читают данные за `O(1)`. Для локальной разработки на Windows рекомендуется двухпроцессный скрипт [`scripts/start_dev.ps1`](../scripts/start_dev.ps1) (`runserver` + отдельный процесс `manage.py run_scheduler` с heartbeat `source='worker'`); в production — отдельные контейнеры `docker-compose.yml` (`web` + `scheduler`). Кнопки в браузере на `/overview/` (`apps/core/runtime_manager.py`) сохраняются как ручной fallback только при отсутствии внешнего воркера.
- **Интеграции ИИ и агентов:** встроенный stdio MCP-сервер (`scripts/nautilus_mcp.py`), локальные CLI-агенты (`Hermes Agent`, `OpenCode`), OpenAI-совместимые API (`Ollama`, `OpenRouter`, `DeepSeek`, `OpenAI`), `Google Gemini`, `Anthropic Claude`, Telegram Bot API.

---

## 2. Карта модулей документации

| Файл | Описание модуля |
|---|---|
| [`01-terminal-and-charts.md`](modules/01-terminal-and-charts.md) | Единый Терминал (`/`), выбор любых бирж CCXT, графики Lightweight Charts + TradingView, 9 серверных индикаторов, тикет `MANUAL / PAPER / LIVE` |
| [`02-strategies-and-backtest.md`](modules/02-strategies-and-backtest.md) | Strategy Studio (`/strategies/`), Пульт Сигналов (`/signals/`), Research Gate (`/research/`), Carry Radar (`/carry/`), ступенчатый трейлинг |
| [`03-arbitrage-and-automation.md`](modules/03-arbitrage-and-automation.md) | Межбиржевой арбитраж (`/arbitrage/`), Сводка портфеля (`/overview/`), фоновые службы: in-process в dev, отдельные процессы в production |
| [`04-knowledge-rag-and-advisor.md`](modules/04-knowledge-rag-and-advisor.md) | Мульти-источниковый RAG (`/knowledge/`), ИИ-Арбитр (`SignalArbiter`), ИИ-Советник (`/advisor/`) и двусторонний Telegram-чат |
| [`05-mcp-and-api.md`](modules/05-mcp-and-api.md) | MCP-сервер (`scripts/nautilus_mcp.py`), страница `/agents/`, справочник REST API и модель безопасности |
| [`OPERATIONS_RUNBOOK.md`](OPERATIONS_RUNBOOK.md) | Ежедневные проверки PAPER/Testnet, Kill Switch, reconciliation drill, требования к LIVE |
| [`YOLO_ORCHESTRATOR.md`](YOLO_ORCHESTRATOR.md) | Режимы EXPERT / HYBRID / YOLO, PAPER carry executor, ограничения оркестратора |
| [`FUNCTIONAL_AUDIT.md`](FUNCTIONAL_AUDIT.md) | Что реально проверено в работе: 65 сценариев, найденный дефект Советника и причины «пустых» экранов |
| [`BACKTEST_BENCHMARK_2022_2026.md`](BACKTEST_BENCHMARK_2022_2026.md) | Справочник стратегий и замеры Walk-Forward за 2022–2026 (24 монеты × 5 стратегий × `1h/4h/12h/1d`, рейтинг и выводы по `ResearchGate`) |

---

## 3. Карта экранов SaaS

| Маршрут | Раздел в сайдбаре | Назначение |
|---|---|---|
| `/` и `/terminal/` | **Терминал** | Основное рабочее пространство: watchlist, график с индикаторами/уровнями, тикет сделок, контекст и док позиций |
| `/overview/` | **Сводка** | KPI счёта, открытые позиции, ожидающие сигналы, управление фоновыми службами (только staff), подключение бирж/ключей, Kill Switch |
| `/signals/` | **Сигналы** | Пульт ручных сигналов без API-ключей, расчёт лота от депозита, лесенка стопов, мульти-источниковый контекст |
| `/strategies/` | **Стратегии** | Strategy Studio: визуальный конструктор правил и ансамблей (`N из M`) + мгновенный бэктест |
| `/carry/` | **Carry Radar** | Сканер funding/basis возможностей (spot long + perp short) с учётом комиссий |
| `/arbitrage/` | **Арбитраж** | Межбиржевой сканер ценовых спредов (`Ask/Bid`) и арбитража ставок фандинга |
| `/research/` | **Research Gate** | Walk-Forward Out-of-Sample бэктест и допуск стратегий к реальному капиталу (`LIVE`) |
| `/advisor/` | **ИИ-Советник** | Диалоговый чат с памятью, переключением провайдеров (Hermes / OpenCode / Ollama / API) и Telegram-ботом |
| `/knowledge/` | **База знаний** | Поиск по YouTube-субтитрам, RSS-СМИ, загруженным файлам (`.txt/.md/.vtt`) и заметкам; консенсус по всем источникам |
| `/agents/` | **MCP Агенты** | Конфигурация подключения `opencode` / `hermes` и интерактивный тестер MCP-инструментов |
| `/profile/settings/` | **Настройки** | Режим торговли, глобальные режимы исполнения (staff), персональные настройки LLM |

---

## 4. Быстрый старт (без API-ключей бирж)

```powershell
uv sync
uv run python manage.py migrate
uv run python manage.py createsuperuser
uv run python manage.py runserver
```

Регистрации в приложении нет: `/` и все рабочие страницы защищены `@login_required`, поэтому без `createsuperuser` войти некуда.

После запуска откройте **`http://127.0.0.1:8000/`**:
1. В шапке Терминала выберите любую биржу через **`+ Биржа`** (Bybit, Binance, OKX, Bitget, Gate, MEXC и др.).
2. Добавьте нужные тикеры (Спот или Фьючерс) через поиск в левой панели.
3. Перейдите в **Сводку (`/overview/`)** и в блоке **«Фоновые службы (без терминала)»** включите планировщик, авто-арбитраж/RSS и загрузку 365-дневной истории свечей. Это применимо только к локальному однопроцессному запуску — см. §6.

---

## 5. Ключевые принципы безопасности

- **Работа без ключей:** Терминал, графики, индикаторы, арбитраж, RAG, Strategy Studio, ИИ-Советник и режим `MANUAL` не требуют API-ключей бирж.
- **Защита реального капитала (`LIVE`):** любая реальная сделка проходит `RiskManager`, глобальный флаг `allow_live_trading`, проверку `ResearchGate` (положительный Walk-Forward OOS) и переменную `LIVE_TRADING_CONFIRM=YES` для non-testnet счетов. Флаг `allow_live_trading` **по умолчанию выключен** (миграция `accounts/0012`): она также принудительно выключает флаг в существующей БД, поэтому после обновления реальную торговлю нужно включать заново осознанно.
- **Разделение прав (staff):** изменение `execution_mode`, `strategy_mode`, параметров Telegram-бота, глобальных источников знаний, конфигурации Советника (`POST /api/advisor/config/`) и управление фоновыми службами (`POST /api/system/services/`) возвращают `HTTP 403` пользователям без `is_staff`. Чтение статуса/конфигурации доступно любому авторизованному пользователю.
- **Изоляция данных:** торговые сущности (счета, пары, позиции, сигналы) фильтруются по `account__user=request.user`. Корпус RAG, источники, Strategy Studio, конфигурация Советника и `SystemGlobalSettings` были общими; с флагом `SystemGlobalSettings.rag_per_user` **новые** заметки получают `user_id`, а старые остаются общими (ретроактивной изоляции нет).
- **Секреты:** ключи бирж, Telegram, персональные и глобальный LLM-ключ шифруются Fernet в БД (`AdvisorCredential`). Переменная `NAUTILUS_ADVISOR_API_KEY` имеет приоритет над БД. Файл `memory/knowledge/advisor_config.json` миграция оставляет без ключа; каталог `memory/` исключён из git вместе с `reports/` и `graphify-out/`.
- **Предохранители:** `LLMSanityChecker` блокирует LIVE при недоступном LLM-провайдере (fail-closed); data-quality gate (`ERROR`) переводит сигнал в `HOLD`; действуют лимиты просадки и корреляции, а события `RECONCILIATION_UNVERIFIED` не приводят к выдуманному закрытию позиции. Подробности — в `OPERATIONS_RUNBOOK.md`.

---

## 6. Где запускать фоновые процессы

| Режим | Что запускать | Ограничение |
|---|---|---|
| Локальная разработка (Windows, рекомендуется) | `powershell -ExecutionPolicy Bypass -File .\scripts\start_dev.ps1` | Запускает `manage.py run_scheduler` (`source='worker'`) и `runserver` как два независимых процесса |
| Локальная разработка (ручной single-process) | Кнопки на `/overview/`: `scheduler`, `arbitrage_rss`, `sync_history`, `telegram_advisor` | Автозапуск из GET отключён; при наличии внешнего воркера старт заблокирован (`409`) |
| Docker Compose | Контейнеры `web` (3 воркера), `scheduler`, `stream` | Кнопки UI использовать нельзя: их потоки живут только в одном воркере |
| Production без Docker | Отдельные `manage.py run_scheduler` и `manage.py run_stream` | Один планировщик на аккаунт; `run_scheduler` обновляет данные, `RadarSnapshot`, funding (раз в 60 мин) и RSS (раз в 15 мин) |

Если включить `scheduler` кнопкой и одновременно запустить контейнер/команду `run_scheduler`, планировщик задублируется. Подробнее — в модуле 3 и Runbook.

---

## 7. Проверка после изменений

```powershell
uv sync --group test
pytest -q
python manage.py check --deploy
python manage.py makemigrations --check
```

`pytest -q` исключает тесты с маркером `network`; их можно запустить отдельно через `pytest -m network`. Пошаговый запуск проекта описан в корневом файле [`ЗАПУСК.md`](../ЗАПУСК.md). Последний контрольный прогон: 1084 passed, 1 skipped, 14 deselected, 68 subtests; `makemigrations --check` — без изменений. `check --deploy` при локальном `DEBUG=True` сообщает предупреждения production-настроек.

После цикла улучшений также справедливо:

- при добавлении тикера history funding подгружается сразу на 30 дней, а `run_scheduler` обновляет funding и RSS в каждом цикле;
- `/overview/` показывает возраст `SystemHeartbeat` и блокирует кнопку in-app планировщика, если цикл уже ведёт внешний процесс;
- статус планировщика в `GET /api/system/services/` содержит `scheduler_heartbeat`;
- смена режима торговли требует `is_staff`, кроме `NAUTILUS_SINGLE_ADMIN=YES` для первого пользователя;
- проверка провайдера Советника (`action='test'`) не делает платных запросов;
- поиск RAG возвращает `citations`, `freshness_weight` и `deduped`;
- MCP `nautilus_open_trade` доступен только для MANUAL/PAPER; LIVE исполняется через терминал;
- Docker Compose использует PostgreSQL/TimescaleDB для web, scheduler и stream.
