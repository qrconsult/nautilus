# Модуль 5: MCP-сервер, REST API и Безопасность

**Основные файлы:**
- `scripts/nautilus_mcp.py` — локальный stdio MCP-сервер (JSON-RPC 2.0, без внешних зависимостей)
- `templates/agents.html` — страница настройки и тестирования MCP (`/agents/`)
- `config/urls.py`, `apps/execution/terminal_api.py`, `apps/execution/mvp_views.py`

---

## 1. MCP-сервер для `opencode` и `hermes` (`/agents/`)
Запускается как локальный stdio-процесс:

```json
{
  "mcpServers": {
    "nautilus": {
      "command": "uv",
      "args": ["run", "python", "scripts/nautilus_mcp.py", "--user", "admin"]
    }
  }
}
```

### Доступные MCP-инструменты (7 шт.)
1. `nautilus_get_watchlist` — список счетов и активных пар пользователя.
2. `nautilus_get_chart_indicators` — закрытые свечи OHLCV и серверные индикаторы.
3. `nautilus_get_positions_signals` — открытые позиции (с `+R` и лесенкой) и ожидающие сигналы.
4. `nautilus_search_knowledge` — поиск по RAG (YouTube, RSS, файлы, заметки).
5. `nautilus_ask_advisor` — сводный разбор тикера через ИИ-Советника.
6. `nautilus_scan_arbitrage` — публичный скан ценовых и фандинг-спредов между биржами.
7. `nautilus_open_trade` — открытие `MANUAL` или `PAPER` сделки строго через `RiskManager`. `LIVE` дополнительно гейтится `ResearchGate`, `allow_live_trading` и `LIVE_TRADING_CONFIRM=YES`. В `inputSchema` перечислены только `MANUAL`/`PAPER`, но обработчик принимает любое значение: не передавайте `LIVE`, пока схема и обработчик не согласованы.

На странице **`/agents/`** доступен интерактивный тестер read-only MCP-инструментов прямо в браузере (`nautilus_open_trade` в нём заблокирован).

**Модель безопасности MCP:** аутентификации нет. Параметр `--user` — только подсказка имени: если пользователь не найден, сервер берёт **первого** пользователя БД (`scripts/nautilus_mcp.py`, `_resolve_user`). Любой локальный процесс, который может запустить сервер, действует от имени этого пользователя и способен вызвать торговый инструмент. Запускайте MCP-сервер только в доверенном окружении и не расшаривайте его сокет.

---

## 2. Справочник JSON REST API

Все рабочие эндпоинты, кроме `/health/`, `/health` и `/admin/`, требуют аутентификации (`@login_required`) и защищены CSRF (`<meta name="csrf-token">` в `base_app.html`). Торговые данные изолированы по `account__user=request.user`; глобальные подсистемы (RAG, источники, Strategy Studio, конфиг Советника, `SystemGlobalSettings`) общие для всех пользователей. Мутирующие запросы к глобальным настройкам требуют `is_staff` (HTTP 403).

### Терминал
- `GET /api/terminal/bootstrap/` — состояние аккаунта, watchlist, предпочтения, позиции, сигналы, контекст.
- `GET /api/terminal/chart/` — свечи, индикаторы, `price_lines`, `markers`, снимок стратегии, вердикт ИИ-Арбитра.
- `POST /api/terminal/preferences/` — сохранение таймфрейма, индикаторов, движка графика и `trade_mode`.
- `POST /api/terminal/watchlist/` — добавление (`add` через `CryptoCollector.ensure_pair`) и скрытие (`remove`) тикеров.
- `POST /api/terminal/action/` — `scan_pair`, `scan_all`, `take_signal`, `skip_signal`, `open_trade`, `close_position`, `update_settings`, `test_telegram`.
- `GET /api/terminal/exchanges/` и `POST /api/terminal/exchange-switch/` — каталог и мгновенное переключение любой биржи CCXT без ключей.

### Стратегии, Арбитраж, RAG, Советник и Службы
- `GET/POST /api/studio/strategies/` — список, сохранение, удаление и активация стратегий Strategy Studio.
- `POST /api/studio/run/` — живой сигнал + мгновенный бэктест конфигурации стратегии.
- `POST /api/arbitrage/scan/` — параллельный скан ценовых и фандинг-спредов.
- `GET /api/knowledge/search/` — поиск по RAG с фильтрами `source` и `category`.
- `POST /api/knowledge/note/` — добавление/удаление макро-заметок.
- `GET/POST /api/knowledge/sources/` — управление источниками YouTube/RSS (`add`, `remove`, `sync_one`, `sync_rss`, `sync_youtube`).
- `POST /api/knowledge/upload/` — загрузка `.txt` / `.md` / `.vtt` файлов (до 2 МБ).
- `POST /api/advisor/ask/` и `GET/POST /api/advisor/config/` — диалог и настройка провайдеров ИИ-Советника.
- `GET/POST /api/system/services/` — чтение статуса (все авторизованные) и управление фоновыми службами (`scheduler`, `arbitrage_rss`, `sync_history`, `telegram_advisor`, только staff).

### Дополнительные маршруты
- `GET /health/` (и `/health`) — проверка доступности, без аутентификации; используется мониторингом и Runbook.
- `GET /api/candles/` — получить свечи по тикеру и таймфрейму (`@login_required`).
- `GET /api/logs/` — системный лог (`@login_required`).
- `GET /api/markets/` — поиск реально торгуемых символов биржи для автодополнения.
- `POST /api/agents/mcp-test/` — браузерный тестер MCP; открытие сделки заблокировано.
- `GET /login/`, `GET /logout/` — вход и выход; регистрации в приложении нет, пользователя создаёт `createsuperuser`.

---

## 3. Защита и ограничения
- **Никакой утечки секретов:** `api_key`, `api_secret`, `api_password`, `telegram_bot_token` и ключи LLM никогда не отдаются обратно в JSON-ответах (конфиг Советника отдаётся с замаскированным ключом).
- **SSRF-защита RSS:** `KnowledgeSourcesService` разрешает только публичные `http://` / `https://` адреса и блокирует `localhost` и приватные IP-диапазоны. Это best-effort: редиректы не перепроверяются, повторного DNS-резолва перед запросом нет.
- **Staff-изоляция:** изменение `execution_mode`, `strategy_mode`, параметров Telegram-бота, глобальных источников знаний (`POST /api/knowledge/sources/`), конфигурации Советника (`POST /api/advisor/config/`) и управление службами (`POST /api/system/services/`) возвращают `HTTP 403` для пользователей без `is_staff`. Чтение статуса и конфигурации разрешено всем авторизованным.
- **Хранение секретов:** ключи бирж, Telegram и персональные LLM-ключи шифруются Fernet в БД. Глобальный LLM-ключ в `memory/knowledge/advisor_config.json` лежит в открытом виде; `memory/` исключён из git.
- **MCP:** аутентификация отсутствует, `--user` не является проверкой прав (см. §1).
- **Локальность:** графики и индикаторы считаются локально, но Bootstrap и иконки загружаются с `cdn.jsdelivr.net`.
