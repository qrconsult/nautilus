# План реализации: Комплексная связность страниц, селекторов, обогащение Радара `/signals/` и сквозная QA-проверка

> **Для агента:** использовать `superpowers:executing-plans` (или поэтапное выполнение с верификацией после каждого шага). Все изменения опираются на дизайн-спецификацию [2026-11-27-cross-page-wiring-and-qa-design.md](file:///D:/qrconsult_backup/nautilus/docs/superpowers/specs/2026-11-27-cross-page-wiring-and-qa-design.md).

**Цель:** устранить рассинхрон стратегий, `account_id`, таймфрейма `12h`, сломанных форм/кнопок, прав доступа `is_staff` и ошибок `fetch()` по всем 11 страницам Nautilus, обогатить таблицу «Статус радара» на `/signals/` (мульти-ТФ `1h..24h`, дата/время сигнала, прозрачная связь с заявками) и закрыть всё сквозным набором тестов.

---

### Задача 1. Единая синхронизация стратегий (`STUDIO_ACTIVE`, `resolver.py`, `studio.py`, `gate.py`, `backtest.py`, `tasks.py`, `advisor.py`)

**Файлы:**
- Modify: `apps/accounts/models.py`
- Create: `apps/accounts/migrations/0016_alter_systemglobalsettings_strategy_mode.py`
- Modify: `apps/strategies/studio.py`
- Modify: `apps/strategies/resolver.py`
- Modify: `apps/strategies/gate.py`
- Modify: `apps/strategies/backtest.py`
- Modify: `apps/market_data/tasks.py`
- Modify: `apps/decision/advisor.py`
- Modify: `apps/execution/tests_signals.py` (уточнить тест `enable_signals_mode` по `MODERATE_TREND`)

**Шаги:**
1. В `apps/accounts/models.py` добавить `('STUDIO_ACTIVE', 'Активная стратегия из Strategy Studio')` в `SystemGlobalSettings.STRATEGY_MODE_CHOICES`, создать миграцию `python manage.py makemigrations accounts`.
2. В `apps/strategies/studio.py` добавить маппинг встроенных пресетов (`BUILTIN_TO_STRATEGY_MODE`: `preset_triple_st -> TRIPLE_SUPERTREND`, `preset_trend_breakout -> TREND_BREAKOUT`, `preset_volatility_squeeze -> VOLATILITY_SQUEEZE`, `preset_mean_reversion -> MEAN_REVERSION`), метод `activate_and_sync(strategy_id, global_settings)` и `sync_from_global_mode(strategy_mode)` чтобы `studio.json` и `SystemGlobalSettings.strategy_mode` всегда оставались согласованы.
3. В `apps/strategies/resolver.py`:
   - Добавить безопасную обработку `strategy_mode == 'STUDIO_ACTIVE'` (через `StrategyStudioService.evaluate_live` по выбранному `timeframe` без тихого отката на сторонний пресет, возвращая явную ошибку/причину HOLD если custom-стратегия отсутствует).
   - Обогатить каждую оценку полем `signal_at` (timestamp последней закрытой свечи `Candle` для данного `timeframe` и `closed_candle_cutoff(tf)`), `stop_pct`, `take_profit_pct`, `rr_ratio`, а `evaluate_active_strategy_multitf` — упорядоченным списком `tf_matrix` по `('1h', '4h', '12h', '1d')` (не теряя оценки по другим ТФ).
   - Добавить `resolve_strategies_for_execution(pair, account, global_settings, ...)` как единую точку для сканера/планировщика.
4. Перевести `apps/market_data/tasks.py` (строки 195–207, с подгрузкой свечей нужного ТФ для активного режима и пропуском `CARRY_ONLY`), `apps/decision/advisor.py` (`_build_market_context`: и одиночная пара, и `explicit_all` используют `global_settings.strategy_mode` + `resolver` с явным `timeframe=tf`), а также `apps/execution/views.py` (`dashboard_view` вместо зашитого `FundingOISqueezeStrategy`).
5. В `apps/strategies/backtest.py` (`simulate` и `_default_grid`) добавить явную проверку допустимых имён стратегий (`ValueError` на неизвестную строку). В `apps/strategies/gate.py` добавить явную обработку `'STUDIO_ACTIVE'` (`ResearchGate.evaluate` / `STRATEGY_BY_MODE`).
6. **Верификация:** `.\.venv\Scripts\python.exe manage.py test apps.strategies.tests_resolver apps.strategies.tests_studio apps.market_data.tests_scheduler apps.decision.tests_advisor`

---

### Задача 2. Сквозная поддержка таймфрейма `12h`

**Файлы:**
- Modify: `apps/accounts/models.py` (`ALLOWED_TERMINAL_TIMEFRAMES = ('15m', '1h', '4h', '12h', '1d')`)
- Modify: `static/js/terminal/chart.js` (`TF_TV`: добавить `'12h': '720'`)
- Modify: `apps/market_data/patterns.py` (`TF_SECONDS`: добавить `'12h': 43200`)
- Modify: `apps/decision/advisor.py` (разрешить `'12h'`) & `templates/advisor.html` (опция `12h` в `#advTf`)
- Modify: `apps/core/runtime_manager.py` (разрешить `'12h'` в `start_history_sync`)
- Modify: `scripts/nautilus_mcp.py` (добавить `'12h'` в enum инструментов MCP)

**Шаги:**
1. Обновить константы и шаблоны во всех 7 местах, чтобы `'12h'` сохранялся в предпочтениях, отображался в TradingView embed, считался в паттернах, советнике, загрузчике истории и MCP.
2. **Верификация:** `.\.venv\Scripts\python.exe manage.py test apps.execution.tests_terminal apps.decision.tests_advisor`

---

### Задача 3. Безопасность, права `is_staff`, изоляция пользователей, валидация ID и стандарт ошибок API

**Файлы:**
- Create: `apps/accounts/services.py` (общий небольшой сервис обновления депозита/риска/API-ключей/Telegram без дублирования между `views.py`, `user_settings_view` и `terminal_api.py`)
- Modify: `apps/execution/terminal_api.py`
- Modify: `apps/execution/views.py`
- Modify: `apps/execution/mvp_views.py`
- Modify: `apps/market_data/views.py` (`api_candles_view`)
- Modify: `apps/core/views.py` (`api_system_logs_view`)
- Modify: `apps/decision/rag.py` (`delete_note` с проверкой `user`)

**Шаги:**
1. В `apps/execution/terminal_api.py`:
   - `api_terminal_watchlist`: обработать `action == 'seed_liquid_pool'` **до** проверки `if not symbol:`, обернуть `limit` в безопасный `int` (`400` при ошибке).
   - `api_terminal_preferences`: проверять `can_switch_trading_mode(request.user)` до изменения `updated['trade_mode']`.
   - `api_terminal_chart`: при поиске пары для открытой позиции/заявки учитывать все пары аккаунта (включая `is_active=False`), возвращая флаг `is_active`.
   - `_scan_pairs`: использовать единый резолвер + синхронизацию `CarryPosition` при дедупликации; при `execution_mode != 'SIGNALS'` явно сообщать причину, а в `scan_pair`/`_test_telegram` возвращать стандартный `'ok'` и `'error'`.
2. Закрыть права `is_staff`:
   - `signals_desk_view` (`enable_signals_mode`, `set_strategy_mode`, `save_telegram`, `test_telegram`) — при `not request.user.is_staff` сообщение об ошибке и отказ.
   - `api_studio_strategies` (`POST`) — при `not request.user.is_staff` возвращать JSON `403`.
3. Закрыть межпользовательскую изоляцию:
   - `api_candles_view`: при пустом `account_id` фильтровать `pair_qs.filter(exchange__user=request.user)` и возвращать `{'ok': False, 'error': ...}` при 404.
   - `KnowledgeRAGService.delete_note(..., user=None)` и `api_knowledge_note`: при `rag_per_user=True` запрещать удаление чужих заметок (`user_id` другого пользователя), если пользователь не `is_staff`; в `knowledge_view` передавать `user=request.user` в `KnowledgeRAGService.search`.
4. Безопасный разбор числовых ID и параметров (`proposal_id`, `position_id`, `account_id`, `train_days`, `test_days`, `cs_lookback`, `cs_top_k`, `days`, `exchanges`/`symbols`, `strategy` dict) в `views.py`, `terminal_api.py`, `mvp_views.py` — `400` или `messages.error` вместо `500`. Унифицировать `'ok'`/`'error'` в `api_markets_view`, `api_candles_view`, `api_system_logs_view` (`{'ok': True, 'status': 'ok', 'logs': ...}`).
5. В `enable_signals_mode` (`apps/execution/views.py`) сохранить допустимые режимы включая `'MODERATE_TREND'`, `'CARRY_ONLY'`, `'STUDIO_ACTIVE'` (ставить `'TRIPLE_SUPERTREND'` только если `strategy_mode` пуст или некорректен), и скорректировать `tests_signals.py` для проверки обоих кейсов.
6. **Верификация:** `.\.venv\Scripts\python.exe manage.py test apps.execution.tests_mvp apps.execution.tests_terminal apps.execution.tests_signals apps.accounts.tests`

---

### Задача 4. Исправление `/overview/`, `/carry/`, `/research/`, `/profile/settings/` и `/onboarding/`

**Файлы:**
- Modify: `apps/execution/views.py` (`dashboard_view`, `carry_radar_view`, `research_view`)
- Modify: `templates/dashboard.html`
- Modify: `templates/carry_radar.html`
- Modify: `templates/research.html`
- Modify: `apps/accounts/views.py` (`login_view`, `onboarding_view`, `user_settings_view`)
- Modify: `templates/user_settings.html`
- Modify: `templates/onboarding.html`

**Шаги:**
1. **`dashboard_view` + `templates/dashboard.html`:**
   - Добавить `action == "close_position"` (безопасное закрытие через `ExecutionEngine.close_position` с блокировкой и проверкой `account__user=request.user`).
   - Читать `account_id` из `request.POST` или `request.GET`; добавить `<input type="hidden" name="account_id" value="{{ account.id }}">` во все POST-формы `dashboard.html`; все редиректы в `dashboard_view` направить на `/overview/?account_id={account.id}...` (кроме удаления аккаунта -> первый оставшийся `/overview/?account_id=...`).
   - Починить JS `#bgServicesBox` (не затирать статус внешнего планировщика при `managed_externally`, сохранять текст кнопок, использовать `NautilusHTTP.fetchJson`).
2. **`carry_radar_view` + `templates/carry_radar.html`:**
   - Передавать и читать `account_id` в POST; заменить прямой `render` после `refresh_carry` на PRG `redirect(f"/carry/?account_id={account.id}")`, убрав дублирующий скан на POST.
3. **`research_view` + `templates/research.html`:**
   - Передавать `account_id`, `cs_lookback`, `cs_top_k` в форме `run_backtest`; сохранять `symbol`, `cs_lookback`, `cs_top_k` в переключателе счетов и POST-редиректах.
4. **`user_settings_view` + `templates/user_settings.html`:**
   - Передавать `accounts` и `account` через `_resolve_user_account`, `risk_policy`, `can_switch_mode`.
   - Используя общие сервисные функции из `apps/accounts/services.py`, добавить формы:
     - депозит счёта (`balance_usdt`) и политика риска (`is_staff` для глобального `RiskSettings`),
     - API-ключи выбранного счёта (`api_key`, `api_secret`, `api_password`, `is_testnet`, без вывода ключей в `value`),
     - Telegram-алерты (`is_staff`: token, chat_id, enabled + кнопка теста).
   - Убрать `value="{{ profile.custom_api_key }}"` из HTML (не затирать сохранённый ключ при пустом поле, добавить чекбокс «Очистить ключ»).
   - Редиректы `login_view`, `onboarding_view`, `switch_trading_mode` -> `'home'` (`/terminal/`) с сохранением `account_id`.
5. **`templates/onboarding.html`:** исправить `.form-check-input:checked + .mode-option`, убрать inline-стили карточки PAPER, скрывать/блокировать LIVE при `not can_switch_mode`.
6. **Верификация:** `.\.venv\Scripts\python.exe manage.py test apps.accounts.tests apps.execution.tests_mvp`

---

### Задача 5. `/signals/`: мульти-ТФ матрица (`1h..24h`), дата/время сигнала и синхронизация Радар ↔ Заявки

**Файлы:**
- Modify: `apps/execution/views.py` (`signals_desk_view`)
- Modify: `templates/signals_desk.html`

**Шаги:**
1. В `signals_desk_view`:
   - Добавить в `valid_radar_strategies` значение `'STUDIO_ACTIVE'`, и в `<select name="scan_strategy">` добавить опцию `STUDIO_ACTIVE` (если есть активная или любые стратегии Studio).
   - Добавить POST-действия `materialize_radar_signal` (по `symbol`/`tf`/`strategy_mode`) и `materialize_all_radar_signals` (для текущих входов радара без открытых позиций/активных PENDING-заявок), вызывающие `_create_manual_signal_proposal` с учётом `SignalArbiter`, `side_filter` и `account_id`.
   - Сохранять `side_filter`, `radar_tf` и `radar_strategy` across POST-редиректов и вкладок счетов (`signals_desk.html`).
   - Вычислять для каждой строки `live_scans` полную привязку к БД: активная PENDING-заявка (`proposal_id`, `proposal_created_at`) и/или открытая позиция (`open_position_id`), чтобы UI показывал точную разбивку: `Входов в радаре: N · В заявках: M · Не оформлено: K · Открыты позиции: P`.
   - Обогатить каждую строку `tf_matrix` (`1h`, `4h`, `12h`, `1d`) и форматированным временем сигнала (`signal_at`).
2. В `templates/signals_desk.html`:
   - Добавить пояснение различия между «Оформленные заявки на вход (M)» и «Статус радара (входы в моменте)», кнопки **«В заявку»** / **«Оформить в заявки»**.
   - Сделать layout нижней секции удобным для чтения (`col-lg-7` под Радар / `col-lg-5` под Контекст либо адаптивная широкая таблица) и в каждой строке Радара выводить: цену + FR, статус заявки, **дату и время сигнала**, стоп/тейк/% + R:R, компактную полосу оценок **`1h` · `4h` · `12h` · `24h`** и раскрываемые `<details>` по каждому ТФ.
   - Для не-`is_staff` визуально блокировать/помечать глобальные кнопки (`enable_signals_mode`, `set_strategy_mode`, Telegram-форму).
3. **Верификация:** `.\.venv\Scripts\python.exe manage.py test apps.execution.tests_signals`

---

### Задача 6. Глобальный переключатель счёта, `NautilusHTTP.fetchJson` и синхронизация JS на всех страницах

**Файлы:**
- Create: `static/js/nautilus-fetch.js`
- Modify: `templates/base_app.html`
- Modify: `static/css/terminal.css`
- Modify: `static/js/terminal/app.js`
- Modify: `templates/terminal.html`
- Modify: `templates/advisor.html`
- Modify: `templates/knowledge.html`
- Modify: `templates/strategies_studio.html`
- Modify: `templates/arbitrage.html`
- Modify: `templates/agents.html`

**Шаги:**
1. Создать `static/js/nautilus-fetch.js` (`window.NautilusHTTP.fetchJson` + `window.NautilusNav.syncAccountLinks(accountId)`) и подключить в `templates/base_app.html`.
2. В `templates/base_app.html` добавить единый глобальный переключатель счёта (для страниц с `accounts` без дублирования на `/terminal/` / `/overview/` / `/signals/` / `/research/`, либо единый аккуратный селектор счёта в шапке сайдбара/панели для всех страниц включая `/advisor/`, `/strategies/`, `/knowledge/`, `/arbitrage/`, `/agents/`, `/profile/settings/`), добавить `data-account-link` на все ссылки и `?account_id={{ account.id }}` на ссылки Настроек (desktop & mobile).
3. В Терминале (`app.js`, `terminal.html`, `terminal.css`):
   - `focusSymbol()` очищает `#ticketEntry.value = ''` перед `fillTicketFromMark()`.
   - Добавить CSS для `.market-item`, `.sym`, `.add`.
   - Удалить дублирующий `<meta name="csrf-token">` из `terminal.html`, обновить текст `#chartNotice`, добавить `?account_id=` ко всем ссылкам/drawer, обновлять ссылки при смене аккаунта/биржи, использовать `NautilusHTTP.fetchJson`.
4. В `templates/advisor.html`: обернуть `#tgAdvToggleBtn` в `{% if request.user.is_staff %}`, синхронизировать `#cfgSaveBtn` ↔ `localStorage` ↔ тулбар, передавать параметры теста на `#cfgTestBtn`, добавить `?account_id={{ account.id }}` на ссылки, перевести `fetch` на `NautilusHTTP.fetchJson`.
5. В `templates/knowledge.html`: выводить кнопку `Удалить` (`data-del-note`) в первичном SSR-рендере для своих заметок (`is_staff` — для всех), обновлять фильтры `#geoRegionFilter`/`#geoTopicFilter` после `syncFundBtn`, перевести все `fetch` на `NautilusHTTP.fetchJson`.
6. В `templates/strategies_studio.html`, `arbitrage.html`, `agents.html`: перевести все `fetch` на `NautilusHTTP.fetchJson`; в Studio показывать подсказку при попытке активации несохранённой стратегии и блокировать мутации при `not request.user.is_staff`; в `agents.html` подставлять актуальный `account_id` в пресеты.

---

### Задача 7. Автоматический сквозной QA-набор (`tests_cross_page_qa.py`) и финальная регрессионная проверка

**Файлы:**
- Create: `apps/execution/tests_cross_page_qa.py`

**Шаги:**
1. Написать сквозной тестовый набор покрывающий:
   - GET 200 по всем 12+ маршрутам (для `staff` и `non_staff`), наличие переключателя счёта, отсутствие утечки `custom_api_key` в HTML.
   - Контракты селекторов (все `<option>` / ТФ / стратегии из шаблонов принимаются сервером; `12h` работает в preferences, advisor, patterns, runtime_manager).
   - Кросс-страничная синхронизация: Strategy Studio (builtin & custom `STUDIO_ACTIVE`) ↔ Терминал ↔ Пульт Сигналов (`radar`, `scan_now`, `materialize_all_radar_signals`) ↔ Советник (`single` & `ALL` с `tf`) ↔ `tasks.py` ↔ `ResearchGate`.
   - Работа ранее сломанных сценариев: `seed_liquid_pool`, `close_position` и редирект на `/overview/`, PRG в `/carry/`, `account_id` и `cs_*` в `/research/`, сохранение депозита/риска/API/Telegram в `/profile/settings/`.
   - Безопасность и негативные кейсы: `403`/отказ не-админа на глобальных изменениях (`/signals/`, `/api/studio/strategies/`, `/api/system/services/`), изоляция `api_candles_view` и `delete_note`, нечисловые ID и битые JSON дают `400`/корректный редирект без `500`.
2. Выполнить полную проверку:
   - `.\.venv\Scripts\python.exe manage.py makemigrations --check --dry-run`
   - `.\.venv\Scripts\python.exe manage.py check`
   - `.\.venv\Scripts\python.exe manage.py test`
   - `graphify update .`
