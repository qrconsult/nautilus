# Nautilus (Crypto Combine)

Самодостаточный локальный торговый терминал и исследовательская платформа на Python/Django: сканер деривативов и свечей по 100+ биржам (CCXT), мульти-таймфреймные сигналы без API-ключей (`MANUAL`), симуляция (`PAPER`), автоматическое исполнение (`LIVE`), межбиржевой и spot-perp carry-арбитраж, макро-геополитический фильтр, гибридная база знаний (RAG) и MCP-сервер для внешних ИИ-агентов.

> **Статус:** Рабочий комплекс (`MANUAL` + `PAPER` + `ResearchGate` + `LIVE Testnet-first`). Реальное исполнение (`LIVE`) по умолчанию заблокировано предохранителями и требует явного подтверждения (`allow_live_trading=True`, пройденный `ResearchGate`, `LIVE_TRADING_CONFIRM=YES`).

---

## 1. Архитектура и основные разделы UI

Веб-интерфейс работает без сборки фронтенда (Django templates + Bootstrap 5.3 + локальный TradingView Lightweight Charts v4.2.1 и TradingView Embed):

| Маршрут | Раздел | Назначение |
| --- | --- | --- |
| `/` и `/terminal/` | **Терминал** | Watchlist с 4h-статусами из `RadarSnapshot`, график со свечами и 9 серверными индикаторами, тикет `MANUAL / PAPER / LIVE`, стакан/позиции и макро-карточка сделки |
| `/signals/` | **Сигналы** | Пульт ручных входов (API-ключи биржи не нужны): расчёт объёма от депозита и риска, лесенка стопов/тейков, живая ротация заявок, матрица `1h / 4h / 12h / 24h` и Telegram-алерты |
| `/overview/` | **Сводка** | KPI портфеля, управление биржевыми аккаунтами и ключами, статусы фоновых процессов (`SystemHeartbeat`), Kill Switch |
| `/strategies/` | **Стратегии** | Strategy Studio: конструктор собственных правил и ансамблей (`N из M`) + мгновенный бэктест |
| `/research/` | **Research Gate** | Walk-Forward Out-of-Sample оптимизация (`BacktestEngine`) и допуск стратегий к реальному капиталу |
| `/carry/` | **Carry Radar** | Сканер spot long + perp short возможностей по фандингу и базису с учётом комиссий |
| `/arbitrage/` | **Арбитраж** | Межбиржевой сканер ценовых спредов (`Bid/Ask`) и ставок финансирования |
| `/advisor/` | **ИИ-Советник** | Диалоговый аналитик с памятью и поддержкой OpenAI / Anthropic / Gemini / Ollama / CLI-агентов |
| `/knowledge/` | **База знаний** | Гибридный поиск (RAG) по YouTube-транскриптам, RSS-СМИ, заметкам и локальным файлам |
| `/agents/` | **MCP Агенты** | Конфигурация stdio MCP-сервера (`scripts/nautilus_mcp.py`) и проверка инструментов |
| `/profile/settings/` | **Настройки** | Торговые режимы (`EXPERT / HYBRID / YOLO / SIGNALS`), глобальные параметры риска и LLM-ключи |

**Производительность и процессная модель:**
- **Предрасчитанные снимки `RadarSnapshot`:** фоновый воркер раскладывает расчёты стратегий по парам и таймфреймам в БД (`RadarSnapshot`), благодаря чему `GET /signals/` и `GET /api/terminal/bootstrap/` читают готовое состояние за `O(1)` (~60–140 ms локально на SQLite WAL).
- **Изоляция процессов (`Web != Scheduler`):** веб-сервер (`runserver` / `gunicorn`) не запускает фоновые потоки сам — сбор рынка, обновление `RadarSnapshot`, ротацию заявок и трейлинг ведёт отдельный процесс `manage.py run_scheduler`.

---

## 2. Где сами данные (почему в Git только код)

В GitHub хранятся **только исходный код, миграции, скрипты и документация**. Рабочие данные намеренно исключены в `.gitignore`:
- `db.sqlite3` (~700 МБ — превышает лимит GitHub в 100 МБ на файл и содержит таблицы пользователей, сессии и зашифрованные настройки);
- `memory/` и `data/subtitles/` (~25 МБ локальных транскриптов, кэшей новостей и пользовательской конфигурации Strategy Studio);
- `.env` и `logs/`.

После клонирования репозитория на новый компьютер или сервер база данных **полностью воспроизводится из публичных источников** командами из раздела 3 (без API-ключей бирж). Для переноса уже накопленной истории между своими машинами используйте резервную копию базы (`sqlite3 db.sqlite3 ".backup backup.sqlite3"` или `pg_dump`) и перенос каталога `memory/`.

---

## 3. Источники данных и команды наполнения

Систему можно полностью наполнить историческими и оперативными данными из открытых источников:

### 3.1. Крипторынок: свечи OHLCV, Funding Rate и Open Interest
1. **Архивы Binance Vision (`https://data.binance.vision/data/futures/um`, без ключа):** глубокая история с 2022 года по настоящее время:
   ```powershell
   # Загрузить свечи 1h, funding и OI по полному набору монет (с fallback на Bybit через CCXT)
   .\.venv\Scripts\python.exe manage.py import_history --preset all_core --timeframe 1h --start 2022-01 --ccxt-fallback bybit
   # Догрузить старшие таймфреймы
   .\.venv\Scripts\python.exe manage.py import_history --preset all_core --timeframe 4h --start 2022-01 --skip-funding --skip-oi
   ```
   Доступные пресеты (`COIN_PRESETS`): `user_core`, `iso20022`, `liquid_squeeze`, `all_core` (25 монет), либо произвольные тикеры через `--symbol BTC --symbol SOL` или локальные `.csv/.zip/.parquet` (`--source csv|parquet --file ...`).
2. **Публичный API 100+ бирж через CCXT (`sync_history`, без ключа):**
   ```powershell
   .\.venv\Scripts\python.exe manage.py sync_history --exchange bybit --timeframe 4h --days 365 --symbol BTC/USDT:USDT --symbol ETH/USDT:USDT
   ```
3. **Непрерывное обновление (`manage.py run_scheduler`):** каждые 5 минут обновляет свечи (`1h/4h/12h/1d`), текущие деривативы (`mark_price`, `funding_rate`, `open_interest`), пересчитывает `RadarSnapshot`, сопровождает открытые позиции и выполняет ротацию просроченных/пробитых заявок; раз в 60 минут докачивает историю funding, раз в 15 минут — RSS.

### 3.2. Макроэкономика и геополитика (`sync_fundamentals`)
Единая команда загрузки:
```powershell
.\.venv\Scripts\python.exe manage.py sync_fundamentals --backfill-days 1825 --reindex-rag
```
Поддерживаемые коннекторы (`--only fred,gpr,defillama,fng,gdelt,acled,rss`):
- **FRED (`fred`):** макро-ряды `DCOILWTICO` (WTI), `DCOILBRENTEU` (Brent), `DTWEXBGS` (DXY), `DGS10` (US 10Y Yield), `FEDFUNDS` (ставка ФРС), `VIXCLS` (VIX), `CPIAUCSL` (CPI). Работает **без ключа** через публичный CSV endpoint `fred.stlouisfed.org` (при наличии `FRED_API_KEY` использует JSON API).
- **Caldara–Iacoviello GPR (`gpr`):** дневной индекс геополитического риска (`matteoiacoviello.com`, без ключа).
- **DeFiLlama Stablecoins (`defillama`):** совокупная капитализация стейблкоинов как прокси крипто-ликвидности (`stablecoins.llama.fi`, без ключа).
- **Alternative.me Fear & Greed (`fng`):** индекс настроений крипторынка (`api.alternative.me`, без ключа).
- **GDELT Project v2 (`gdelt`):** мониторинг мировых новостей по шокам нефти/энергетики, военным конфликтам и санкциям (`api.gdeltproject.org`, без ключа).
- **ACLED (`acled`, опционально):** детальная база конфликтных событий; требует `ACLED_API_KEY` и `ACLED_EMAIL` (без них автоматически пропускается).

### 3.3. Новости (RSS), YouTube-каналы и база знаний (RAG)
- **Встроенные RSS-СМИ (`rss`):** CoinDesk, Cointelegraph, ForkLog (RU), Bits.media (RU), Incrypted (RU), EIA Today in Energy, OilPrice.com, Federal Reserve Monetary Policy + любые кастомные ленты через `/knowledge/`.
- **YouTube-аналитика:** встроенные каналы `@crypto_frontman` и `@Pifagortrade` + загрузка субтитров/транскриптов через интерфейс `/knowledge/` или скрипты `scripts/fetch_youtube_subs.py` / `scripts/fetch_transcripts_api.py`.
- Встроенный 120s live-кэш `FundamentalRegimeService.get_snapshot(as_of=None)` автоматически сбрасывается при добавлении новых точек `MacroSeriesPoint` / `GeopoliticalEvent`.

---

## 4. Инструкция по развертыванию

### Вариант A: Локальный запуск на Windows (рекомендуется для разработки)

Требования: Python `3.13+`, Git, `uv` (или стандартный `venv` + `pip`).

1. **Клонирование и установка зависимостей:**
   ```powershell
   git clone https://github.com/qrconsult/nautilus.git
   cd nautilus
   uv sync
   Copy-Item .env.example .env
   ```
   При отсутствии `uv`:
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\python.exe -m pip install -e .
   ```

2. **Настройка `.env`:** заполните `SECRET_KEY` (и `FERNET_KEY` для хранения секретов). Для keyless-работы в режиме сигналов/симуляции остальные поля можно оставить пустыми.

3. **Инициализация БД и создание администратора:**
   ```powershell
   .\.venv\Scripts\python.exe manage.py migrate
   .\.venv\Scripts\python.exe manage.py createsuperuser
   ```
   *(Регистрации через веб-форму нет — все разделы защищены `@login_required`.)*

4. **Первичное наполнение данными (по желанию, для наполнения графиков и сигналов):**
   ```powershell
   .\.venv\Scripts\python.exe manage.py import_history --preset all_core --timeframe 1h --start 2024-01 --ccxt-fallback bybit
   .\.venv\Scripts\python.exe manage.py import_history --preset all_core --timeframe 4h --start 2024-01 --skip-funding --skip-oi
   .\.venv\Scripts\python.exe manage.py sync_fundamentals --backfill-days 1825 --reindex-rag
   .\.venv\Scripts\python.exe manage.py run_scheduler --once
   ```

5. **Запуск одной командой (веб-сервер + изолированный планировщик):**
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\scripts\start_dev.ps1
   ```
   Скрипт проверит миграции, порт `8000`, запустит в фоне `manage.py run_scheduler` (логи пишутся в `logs\scheduler_dev.*.log`) и поднимет `manage.py runserver 127.0.0.1:8000`. По `Ctrl+C` дочерний процесс воркера корректно завершается.  
   Интерфейс откроется на **`http://127.0.0.1:8000/`**.

### Вариант B: Локальный запуск на Linux / macOS

Запустите в двух отдельных терминалах после `uv sync`, `migrate` и `createsuperuser`:
```bash
# Терминал 1: фоновый сбор рынка и пересчёт RadarSnapshot
.venv/bin/python manage.py run_scheduler

# Терминал 2: веб-сервер
.venv/bin/python manage.py runserver 127.0.0.1:8000
```

### Вариант C: Production в Docker (PostgreSQL + TimescaleDB + Redis)

```bash
cp .env.example .env
# Задайте надёжные SECRET_KEY, FERNET_KEY, POSTGRES_PASSWORD и ALLOWED_HOSTS
docker compose --profile production up --build -d
# Для запуска без TimescaleDB (только на встроенном SQLite/Postgres из compose):
# docker compose up --build -d
docker compose logs -f web scheduler
```
Сервисы в `docker-compose.yml`:
- `web`: `gunicorn` (3 воркера, автоматический `manage.py migrate` при старте);
- `scheduler`: отдельный контейнер `manage.py run_scheduler` (`NAUTILUS_SCHEDULER_SOURCE=docker`);
- `redis`: общий кэш;
- `stream` (профиль `realtime`): `docker compose --profile realtime up -d stream` для потокового WebSocket-сопровождения `PAPER/LIVE`.

---

## 5. Ключевые переменные окружения (`.env`)

| Переменная | Обязательна | Назначение |
| --- | --- | --- |
| `SECRET_KEY` | Да | Секретный ключ Django |
| `DEBUG` | Нет | `True` для dev, `False` для production |
| `ALLOWED_HOSTS` | Да (prod) | Список разрешённых хостов/доменов |
| `DB_ENGINE` | Нет | `sqlite` (по умолчанию) или `postgres` |
| `DATABASE_PATH` | Для SQLite | Путь к файлу SQLite (по умолчанию `db.sqlite3`) |
| `POSTGRES_*` | Для Postgres | `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_HOST`, `POSTGRES_PORT` |
| `REDIS_URL` | Нет | Опциональный общий Redis-кэш |
| `FERNET_KEY` | Для prod | Ключ шифрования API-ключей в БД (`cryptography.fernet.Fernet.generate_key()`) |
| `LIVE_TRADING_CONFIRM` | Для LIVE | Должно быть `YES` для разрешения реальных ордеров на non-testnet биржах |
| `FRED_API_KEY`, `ACLED_API_KEY`, `ACLED_EMAIL` | Нет | Расширенные макро/гео-коннекторы (без них FRED работает через CSV fallback) |
| `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY` | Нет | Ключи провайдеров ИИ-Советника и `LLMSanityChecker` |

---

## 6. Проверка и тесты

```powershell
.\.venv\Scripts\python.exe manage.py check
.\.venv\Scripts\python.exe manage.py makemigrations --check --dry-run
.\.venv\Scripts\python.exe manage.py test apps.core apps.market_data apps.strategies apps.execution apps.decision
```

**Быстрый локальный цикл (рекомендуется):** тесты с реальными HTTP/CLI-вызовами помечены
`@tag('network')` и исключаются — прогон занимает 2–4 минуты вместо ~16:

```powershell
.\scripts\run_tests_fast.ps1
```

Полный прогон со всеми сетевыми тестами остаётся прежним:

```powershell
.\.venv\Scripts\python.exe manage.py test
```

Дополнительная документация по модулям и операциям — в [`docs/README.md`](docs/README.md) и [`docs/OPERATIONS_RUNBOOK.md`](docs/OPERATIONS_RUNBOOK.md).
