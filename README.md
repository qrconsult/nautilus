# Crypto Combine (Nautilus)

Локальный квантовый торговый терминал на Django: сбор Funding Rate / Open Interest,
стратегия «Funding Squeeze», LLM-фильтр, Paper- и Live-исполнение через CCXT,
риск-менеджмент и фоновый автопилот.

## Статус

**0.3 Beta — Paper + Live (Testnet-first).** Реальное исполнение реализовано через
CCXT, но по умолчанию заперто: реальные деньги требуют `LIVE_TRADING_CONFIRM=YES`.
Перед реальным капиталом прочитайте раздел «Ограничения».

## Быстрый старт

```powershell
uv sync
uv run python manage.py migrate
uv run python manage.py createsuperuser   # или используйте admin/admin из dev-базы
uv run python manage.py runserver 127.0.0.1:8000
```

Фоновый автопилот (отдельное окно):

```powershell
uv run python manage.py run_scheduler
```

Realtime-сопровождение PAPER/Testnet (отдельное окно):

```powershell
uv run python manage.py run_stream --account 1 --mode both
```

### Docker: PostgreSQL + TimescaleDB + Redis

```powershell
Copy-Item .env.example .env
# задайте POSTGRES_PASSWORD, FERNET_KEY и SECRET_KEY в .env
docker compose up --build -d
docker compose logs -f web scheduler
```

`web` применяет миграции и отдаёт дашборд, `scheduler` крутит сбор данных и
автопилот, `stream` запускается профилем `realtime`:

```powershell
docker compose --profile realtime up -d stream
```

Compose использует Postgres через `DB_ENGINE=postgres`; локальный запуск без
Docker продолжает использовать SQLite. Redis подключён как общий cache, но
Celery/beat в этот срез не входят.

## Операции

```powershell
uv run python manage.py reconcile --account 1
uv run python manage.py kill_switch --account 1 --confirm
uv run python manage.py performance_report --account 1 --days 30 --mode PAPER
```

`reconcile` сверяет LIVE-позиции с биржей по позициям, открытым стоп-ордерам и
филлам; `kill_switch` нужен, когда веб-интерфейс недоступен;
`performance_report` показывает net PnL, комиссии, funding, win rate и
closed-trade drawdown отдельно по directional/carry, а не только рост баланса.
Runbook: `docs/OPERATIONS_RUNBOOK.md`.

## Обязательные настройки (.env)

| Переменная | Назначение |
|---|---|
| `SECRET_KEY` | Секрет Django. Смена при пустом `FERNET_KEY` ломает расшифровку |
| `FERNET_KEY` | Ключ шифрования API-секретов. Для продакшена обязателен; генерируется `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"` |
| `LIVE_TRADING_CONFIRM=YES` | Осознанное разрешение торговли реальными деньгами (не testnet) |
| `GEMINI_API_KEY` / `OPENAI_API_KEY` / `ANTHROPIC_API_KEY` | LLM-фильтр. **Fail-closed**: без ключа сделки не открываются |

## Что реализовано

- **Paper-экономика:** комиссии входа/выхода, реализованный PnL, обновление баланса аккаунта.
- **Funding-выплаты:** начисляются по фактическому расписанию биржи (`nextFundingTimestamp`), входят в unrealized и realized PnL (LONG платит положительный funding, SHORT получает).
- **Take-Profit / Breakeven / Trailing-Stop**; для LIVE стоп переносится и на бирже.
- **LIVE через CCXT:** market-вход, защитный stop-ордер на бирже, reduceOnly-закрытие,
  аварийное закрытие если стоп не выставился, reconciliation после биржевого стопа.
- **Kill Switch:** закрывает LIVE-позиции на бирже, Paper — локально; отменяет ордера.
- **Risk Guard:** обязательный стоп, риск на сделку в % от баланса, лимит плеча,
  дневная/общая просадка, cooldown после убытка, лимит открытых позиций.
- **Изоляция пользователей:** биржевые аккаунты привязаны к владельцу; чужие `account_id` недоступны.
- **Шифрование секретов** (Fernet): API-ключи бирж, Telegram-токен, личные LLM-ключи.
- **Optuna:** бэктест по funding-снимкам + свечам, результат сохраняется в `StrategyParams`
  и применяется стратегией.
- **YOLO / Hybrid / Expert:** оркестратор распределяет капитал только между путями
  с готовым executor, умеет уходить в 100% cash и пишет audit-решение.
- **Carry (PAPER):** paired-leg spot + USDT-perp executor, проверка basis/funding/свежести
  котировок, funding accrual, закрытие обеих ног, лимит 2x и буфер маржи.
- **Realtime:** CCXT Pro public price stream для быстрого PAPER-сопровождения и private
  user stream для фиксации биржевых stop/TP филлов; биржевой reduce-only стоп остаётся
  источником истины для LIVE.
- **LLM fail-closed**, дедупликация сигналов (1 позиция на пару), SQLite WAL,
  фильтрация по бирже.

## Ограничения (честно)

- REST-сбор данных остаётся синхронным; WebSocket-потоки не заменяют периодический
  reconciliation. Для LIVE биржевой reduce-only стоп защищает позицию, даже если
  локальная БД отстаёт.
- PAPER применяет консервативные 5 bp проскальзывания на вход и выход и
  комиссию taker, но это не полная модель live-parity: нет очереди ордера,
  latency, частичных филлов и проскальзывания на гэпе сверх цены триггера.
  PAPER-PnL не является доказательством будущей доходности; фактическая
  комиссия входа LIVE берётся из ответа биржи.
- LIVE reconciliation теперь требует независимого подтверждения закрытия
  (филл или исполненный стоп). Пустой ответ `fetch_positions` сам по себе не
  закрывает локальную позицию; появляется `RECONCILIATION_UNVERIFIED`.
- Carry LIVE не реализован: есть только PAPER paired-leg executor. Нет live
  spot+perp исполнения, margin mode, ADL и двухногого reconciliation.
- Market-making не реализован: нет L2 order book, inventory engine и cancel/replace.
- SQLite + APScheduler остаются стеком по умолчанию. Для multi-process окружения
  добавлены Docker Compose, PostgreSQL/TimescaleDB и Redis; Celery пока не добавлен,
  фоновые процессы запускаются отдельными контейнерами (`web`, `scheduler`, `stream`).
- `StrategyParams`/Optuna зависят от накопленной истории; на пустой БД оптимизация откажет.
- Funding начисляется по расписанию биржи; проверены Bybit, Binance, OKX, Bitget, KuCoin.
  Если биржа не отдаёт расписание (например, `fetch_funding_rate` у Gate), выплаты не учитываются.
- Open Interest собирается, но в правиле входа пока не участвует.
- Telegram-алерты — общий чат без кнопок подтверждения; ключи LLM per-user поддерживаются.
- График дашборда — внешний виджет TradingView; локальный `/api/candles/` — заготовка.
- `admin/admin` из dev-БД — смените пароль.

## Тесты и проверки

```powershell
uv run python manage.py check
uv run python manage.py makemigrations --check
uv run python manage.py test
```

В репозитории более 140 автотестов: шифрование секретов, SQLite PRAGMA, Risk Guard
(все лимиты, просадки, cooldown, carry PnL), Paper-экономика и комиссии,
funding-начисления и парсинг расписания бирж, TP/SL/трейлинг, Kill Switch,
независимый reconciliation (позиции + стопы + филлы), предохранители LIVE,
изоляция пользователей и API, применение Optuna-параметров, оркестратор,
carry PAPER executor, realtime-потоки и scheduler-интеграция.
CI: `.github/workflows/ci.yml` (check + миграции + тесты).

Не покрыто интеграционными тестами: реальные ответы биржи и сетевые ошибки CCXT (нужны моки
`create_order`/`fetch_positions`); LIVE-слой проверялся на Testnet вручную.
