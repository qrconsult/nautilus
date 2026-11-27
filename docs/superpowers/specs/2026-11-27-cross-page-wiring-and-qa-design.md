# Дизайн-спецификация: Комплексная связность страниц, селекторов и сквозная QA-проверка (Nautilus)

**Дата:** 2026-11-27  
**Статус:** На согласовании (Brainstorming → Spec)  
**Область:** Все 11 пользовательских страниц UI (`/terminal/`, `/overview/`, `/signals/`, `/advisor/`, `/knowledge/`, `/strategies/`, `/carry/`, `/arbitrage/`, `/research/`, `/agents/`, `/profile/settings/`), `/onboarding/`, фронтенд JS/CSS, backend API/views, планировщик `tasks.py`, общий `resolver.py`, `ResearchGate` и набор сквозных тестов.

---

## 1. Цели и границы

### Цели
1. **Единый источник правды для выбора стратегии:** синхронизировать `SystemGlobalSettings.strategy_mode`, конструктор **Strategy Studio** (`/strategies/`), **Терминал** (`/terminal/`), **Пульт Сигналов** (`/signals/`), **ИИ-Советник** (`/advisor/`), **Обзор** (`/overview/`), **Планировщик** (`tasks.py`) и **Research Gate** (`gate.py`) через один общий резолвер (`apps/strategies/resolver.py`).
2. **Единая поддержка таймфрейма `12h`** во всей цепочке (модель профиля, Chart/TradingView embed, паттерны, Советник, синхронизация истории, MCP-инструменты).
3. **Сквозная работа `account_id` и единые настройки счёта:**
   - отображать переключатель счёта на всех страницах через единый компонент в `base_app.html`;
   - динамически обновлять навигационные ссылки при смене счёта/биржи в JS;
   - устранить потерю `account_id` и фильтров при переходах и POST-редиректах;
   - наполнить `/profile/settings/` реальным управлением депозитом, политикой риска, Telegram (для `is_staff`) и API-ключами выбранного счёта синхронно с `/overview/` и `/signals/` (без дублирования бизнес-логики).
4. **Исправление критических сломанных форм, кнопок и UX-ошибок:**
   - рабочий `seed_liquid_pool` в Терминале, сброс `#ticketEntry` при смене монеты, стили `.market-item`, корректная обработка неактивных пар на графике;
   - рабочий `close_position` в `/overview/` и возврат всех POST-форм `/overview/` обратно на `/overview/` вместо выброса на `/`;
   - сохранение/PRG-редирект в `/carry/` и `/research/`;
   - корректная работа JS `#bgServicesBox`, синхронизация `localStorage` vs конфига в `/advisor/`, удаление заметок из первичного SSR-рендера `/knowledge/` и корректная подсветка карточек `PAPER/LIVE` на `/onboarding/`.
5. **Права доступа, изоляция пользователей, валидация входа и единая обработка ошибок:**
   - закрыть несанкционированные глобальные мутации (`signals_desk_view`, `api_studio_strategies`, кнопка `#tgAdvToggleBtn`, `trade_mode` в preferences);
   - устранить межпользовательский доступ в `api_candles_view` и `KnowledgeRAGService.delete_note`;
   - убрать утечку открытого `custom_api_key` в HTML на `/profile/settings/`;
   - перевести падения `500` на нечисловых ID/параметрах в явный `400`/предупреждение, унифицировать `ok`/`error` в JSON и добавить общий JS-хелпер `fetchJson`.
6. **Автоматический сквозной QA-набор** (`apps/execution/tests_cross_page_qa.py`) по всем маршрутам, селекторам, POST-обработчикам и кросс-страничным контрактам.

### Не входит в рамки задачи
- Полный визуальный редизайн `/knowledge/` и `/signals/` (они уже недавно переработаны и сохраняют свой текущий макет).
- Переход на TradingView Lightweight Charts v5 (используется установленная локально v4.2.1 API).
- Изменение логики оффлайн-скриптов бэктеста в `scripts/` вне контрактов `BacktestEngine` / веб-форм.

---

## 2. Архитектура исправлений

### 2.1 Единая система выбора стратегии (`strategy_mode` + `STUDIO_ACTIVE`)

```
  [/strategies/ Studio] ── activate preset ──▶ maps builtin preset → SystemGlobalSettings.strategy_mode
        │                                     OR custom rule      → strategy_mode = 'STUDIO_ACTIVE'
        ▼
  [SystemGlobalSettings.strategy_mode] ◀── [/terminal/ & /signals/ selectors (is_staff)]
        │
        ▼
  [apps/strategies/resolver.py]  (Single Resolution Entrypoint)
     ├── Terminal: api_terminal_bootstrap, api_terminal_chart, _scan_pairs
     ├── Signals Desk: radar evaluation & scan_now
     ├── Advisor: single-pair context & ALL-pairs scan (with explicit tf)
     ├── Overview: dashboard card / recommendation
     └── Scheduler: apps/market_data/tasks.py
```

1. **Режим `STUDIO_ACTIVE`:**
   - В `SystemGlobalSettings.STRATEGY_MODE_CHOICES` (`apps/accounts/models.py`) добавляется вариант `('STUDIO_ACTIVE', 'Активная стратегия из Strategy Studio')` с Django-миграцией (`0016`).
   - Вводится однозначное соответствие встроенных пресетов Studio ↔ глобальных режимов (`preset_triple_st` ↔ `TRIPLE_SUPERTREND`, `preset_trend_breakout` ↔ `TREND_BREAKOUT`, `preset_volatility_squeeze` ↔ `VOLATILITY_SQUEEZE`, `preset_mean_reversion` ↔ `MEAN_REVERSION`).
2. **Двусторонняя синхронизация (только `is_staff`):**
   - Активация встроенного пресета в `api_studio_strategies` (`action='activate'`) обновляет `active` в `studio.json` и переключает `SystemGlobalSettings.strategy_mode` на соответствующий режим.
   - Активация пользовательского правила (`builtin=False`) в `api_studio_strategies` ставит `active=True` в `studio.json` и переключает `SystemGlobalSettings.strategy_mode = 'STUDIO_ACTIVE'`.
   - Выбор конкретного режима в `/terminal/` или `/signals/` (`set_strategy_mode`) сохраняет `global_settings.strategy_mode` и синхронизирует активный встроенный пресет в `studio.json` (если выбран один из 4 пресетов). Для `'STUDIO_ACTIVE'` проверяется наличие активной пользовательской стратегии (иначе ошибка `400`/warning).
3. **Единый `resolver.py` вместо разрозненных веток:**
   - `evaluate_active_strategy(pair, account, global_settings=..., timeframe=..., strategy_mode=...)` и вспомогательная `resolve_execution_strategies(...)`:
     - если `effective_mode == 'STUDIO_ACTIVE'`, всегда используется активная custom-стратегия из `StrategyStudioService` (а при preview встроенного пресета — без тихого игнорирования);
     - для остальных режимов используется единый маппинг (`AUTO`, `ALL`, `TREND_BREAKOUT`, `VOLATILITY_SQUEEZE`, `MEAN_REVERSION`, `TRIPLE_SUPERTREND`, `MODERATE_TREND`, `FUNDING_SQUEEZE`, `CARRY_ONLY`).
   - **Потребители переводятся на общий резолвер:**
     - `terminal_api.py` (`_scan_pairs`): больше не обходит `resolver.py` через старый `_strategy_for_mode`; если в режиме `execution_mode != 'SIGNALS'` пользователь вручную нажал «Сканировать», возвращается понятное уведомление, почему автокарточки `MANUAL` не созданы (либо учитывается `CarryPosition` при дедупликации);
     - `signals_desk_view` (`radar` и `scan_now`): по умолчанию использует `global_settings.strategy_mode` (включая `STUDIO_ACTIVE`), корректно маркирует `1h`-якорные стратегии (`ModerateTrend`, `FundingOI`) реальным таймфреймом `'1h'`, и учитывает `enable_signals_mode` без перезаписи `MODERATE_TREND`/`CARRY_ONLY` (при этом сохраняя `TRIPLE_SUPERTREND` лишь если `strategy_mode` пустой/невалидный — обновить устаревший тест `tests_signals.py:239` с явной проверкой обоих случаев);
     - `advisor.py`: в одиночном и в `ALL`-режиме читает `SystemGlobalSettings` и вызывает `resolver` с передачей выбранного `tf`;
     - `tasks.py`: использует общий резолвер вместо ручного `if/elif`, добирая свечи для фактического таймфрейма выбранной стратегии (`15m`/`1h`/`4h`/`12h`/`1d`);
     - `dashboard_view` (`/overview/`): вместо зашитого `FundingOISqueezeStrategy` использует общий резолвер.
4. **`ResearchGate` и `BacktestEngine`:**
   - `BacktestEngine.simulate` и `_default_grid` проверяют `strategy` по явному реестру поддерживаемых стратегий и выбрасывают `ValueError` при неизвестном значении вместо молчаливого прогона `funding_squeeze`.
   - `ResearchGate.evaluate` для `'STUDIO_ACTIVE'` явно проверяет, привязан ли бэктест/правила к поддерживаемому движку `wf-v1`, и возвращает однозначную причину при отсутствии walk-forward допуска (вместо подмены на `moderate_trend`).

---

### 2.2 Сквозной таймфрейм `12h`

Единый список `('15m', '1h', '4h', '12h', '1d')` подключается во всех точках:
- `apps/accounts/models.py`: `UserTradingProfile.ALLOWED_TERMINAL_TIMEFRAMES`
- `static/js/terminal/chart.js`: `TF_TV` (`'12h': '720'`)
- `apps/market_data/patterns.py`: `TF_SECONDS` (`'12h': 43200`)
- `apps/decision/advisor.py` & `templates/advisor.html`: `#advTf` и валидация `tf`
- `apps/core/runtime_manager.py`: `start_history_sync`
- `scripts/nautilus_mcp.py`: схема параметров инструментов

---

### 2.3 Глобальный `account_id`, навигация и единая страница настроек `/profile/settings/`

1. **Единый переключатель счёта (`templates/base_app.html` + views):**
   - Каждое пользовательское view гарантирует передачу `accounts` и `account` в контекст шаблона (через существующий `_resolve_user_account`, включая `user_settings_view`).
   - В `base_app.html` (верхняя планка сайдбара / контекстная шапка, если страница передаёт `accounts` и не дублирует собственный селектор, или общий `<select id="globalAccountSwitcher">`) пользователь может переключить активный счёт с любой из 11 страниц с сохранением текущего пути и релевантных query-параметров.
   - На все навигационные ссылки сайдбара и drawer (`terminal.html`, `advisor.html`, `signals_desk.html`, `user_settings.html`) ставится атрибут `data-account-link`: функция `syncAccountLinks(accountId)` в JS централизованно обновляет `?account_id=...` при клиентском переключении аккаунта/биржи в `/terminal/`.
   - В `/profile/settings/` и мобильной панели `base_app.html` добавляется `?account_id={{ account.id }}`.
2. **Унификация POST/GET-редиректов (PRG) и фильтров:**
   - `dashboard_view` (`/overview/`): читает `account_id` из `POST`/`GET`, все формы в `dashboard.html` содержат `<input type="hidden" name="account_id" value="{{ account.id }}">`, все редиректы ведут на `/overview/?account_id={account.id}...`. Реализуется обработчик `action == "close_position"` (безопасное закрытие через `ExecutionEngine.close_position`).
   - `carry_radar_view` (`/carry/`): читает `account_id` из `POST`/`GET`, `refresh_carry` переходит на PRG `redirect(f"/carry/?account_id={account.id}")` без повторного двойного скана.
   - `research_view` (`/research/`): читает `account_id` из `POST`/`GET`, форма `run_backtest` передаёт `account_id` + `cs_lookback` + `cs_top_k`, переключатель счетов и редирект сохраняют `symbol`, `cs_lookback`, `cs_top_k`.
   - `signals_desk_view` (`/signals/`): переключатель счетов сохраняет `radar_tf` и `radar_strategy`; `scan_now` и `set_strategy_mode` сохраняют выбранный `side_filter`; остальные POST-формы возвращают `radar_tf` и `radar_strategy`.
   - `accounts/views.py`: `login_view`, `onboarding_view` и `switch_trading_mode` ведут в `'home'` (`/` — Терминал, в соответствии с текстом) с сохранением `account_id` там, где он передан.
3. **Полноценные настройки счёта в `/profile/settings/`:**
   - Выносится небольшой общий сервисный хелпер обновления депозита/риска/API-ключей/Telegram (переиспользуемый в `user_settings_view`, `dashboard_view`, `signals_desk_view`, `terminal_api.py` без дублирования).
   - На `/profile/settings/` для выбранного `account` добавляются карточки:
     - **Депозит (PAPER) и политика риска** (`balance_usdt`, `max_risk_per_trade_pct`, `max_position_pct`, `max_leverage`, `max_open_positions` — изменение риск-политики и Telegram защищено `is_staff`);
     - **API-ключи биржи** (`api_key`, `api_secret`, `api_password`, `is_testnet` для выбранного `account` — без вывода существующих ключей в HTML `value=""`, с индикатором «сохранено» и опцией очистки);
     - **Telegram-уведомления** (для `is_staff`: `telegram_alerts_enabled`, `telegram_bot_token`, `telegram_chat_id` + кнопка теста).
   - Устраняется утечка `profile.custom_api_key` в `templates/user_settings.html`: поле рендерится пустым, а при пустом POST существующий ключ сохраняется (добавляется чекбокс «Очистить ключ»).
   - Исправляется `templates/onboarding.html`: CSS `.form-check-input:checked + .mode-option`, убирается захардкоженный `#16202e`, а опция `LIVE` скрывается/блокируется для пользователей без `can_switch_mode`.

---

### 2.4 Исправление фронтенд-JS, безопасности, изоляции и стандарта ошибок

1. **Терминал (`terminal_api.py`, `app.js`, `terminal.html`, `terminal.css`):**
   - `api_terminal_watchlist`: ветка `action == 'seed_liquid_pool'` переносится **до** проверки `if not symbol:`. Нечисловой `limit` безопасно обрабатывается (`400`).
   - `app.js`: `focusSymbol()` сбрасывает `#ticketEntry.value = ''` при смене символа до вызова `fillTicketFromMark()`. Обновляется подсказка `#chartNotice`. Удаляется дубль `<meta name="csrf-token">` из `terminal.html`.
   - `terminal.css`: добавляются стили `.market-item`, `.market-item .sym`, `.market-item .add`.
   - `api_terminal_chart`: разрешается открытие графика по паре из открытой позиции/заявки пользователя даже при `is_active=False`, с передачей флага `is_active` в ответе.
   - `api_terminal_preferences`: проверка `can_switch_trading_mode(request.user)` выполняется **до** записи `updated['trade_mode']`.
2. **Обзор, Советник, База Знаний, Арбитраж, Агенты:**
   - `templates/dashboard.html` (`#bgServicesBox`): JS проверяет `managed_externally` (scheduler heartbeat) и не затирает сообщение статуса строкой `'Остановлен'`, сохраняет текст кнопок.
   - `templates/advisor.html`: `#tgAdvToggleBtn` оборачивается в `{% if request.user.is_staff %}`; `#cfgSaveBtn` синхронизирует `localStorage` (`nautilus_adv_effort`, `nautilus_adv_show_reasoning`) и тулбар; `#cfgTestBtn` отправляет текущие значения полей конфигурации (с безопасной проверкой `is_staff` на сервере без сохранения несохранённых секретов); исправляются ссылки `/` и `/knowledge/` (добавляется `account_id`).
   - `templates/knowledge.html` и `mvp_views.py`: в `knowledge_view` передаётся `user=request.user` в `KnowledgeRAGService.search`; в первичном SSR-шаблоне добавляется кнопка `Удалить` (где заметка принадлежит пользователю или пользователь `is_staff`); `KnowledgeRAGService.delete_note(..., user=request.user)` проверяет владельца заметки при `rag_per_user=True`; после `syncFundBtn` обновляются опции `#geoRegionFilter` / `#geoTopicFilter`.
   - `templates/strategies_studio.html`: при несохранённой новой стратегии (`!current.id`) кнопка `#studioActivateBtn` либо блокируется с подсказкой, либо выводит понятное сообщение в `#studioMsg` вместо тихого `return`. Для не-`is_staff` пользователей кнопки изменения Studio скрываются/отключаются.
3. **Права доступа и изоляция (`is_staff` / `user`):**
   - `signals_desk_view`: `enable_signals_mode`, `set_strategy_mode`, `save_telegram`, `test_telegram` требуют `request.user.is_staff` (и UI-контролы глобального режима/Telegram показываются с пометкой только для администратора).
   - `api_studio_strategies` (`POST`: `save`, `delete`, `activate`): требует `request.user.is_staff` (возвращает `HTTP 403` JSON).
   - `api_candles_view` (`apps/market_data/views.py`): без `account_id` фильтрует `pair_qs.filter(exchange__user=request.user)` (для анонимных пользователей неактуально из-за `@login_required`).
4. **Унификация обработки ошибок и валидации входа:**
   - На бэкенде все `int(...)` / `.filter(id=...)` и JSON-поля (`proposal_id`, `position_id`, `account_id`, `train_days`, `test_days`, `cs_lookback`, `cs_top_k`, `limit`, `days`, списки в `arbitrage`, объект стратегии в `studio`) оборачиваются в типовую валидацию с возвратом `400` / понятного сообщения (ни одного `500` на некорректном вводе).
   - JSON-эндпоинты унифицируются на наличие `'ok': True/False` и `'error'` при ошибке (`_test_telegram`, `_scan_pairs`, `api_markets_view`, `api_candles_view`, `api_system_logs_view` с сохранением совместимых ключей вроде `status: 'ok'`).
   - Вводится компактный общий клиентский хелпер `static/js/nautilus-fetch.js` (`window.NautilusHTTP.fetchJson`), подключаемый в `base_app.html`: автоматически подставляет `X-CSRFToken`, проверяет `response.ok`, распознаёт HTML-редирект на `/login/`, парсит JSON и пробрасывает человекочитаемый `Error` во все страницы (`app.js`, `dashboard.html`, `knowledge.html`, `advisor.html`, `strategies_studio.html`, `arbitrage.html`, `agents.html`).

### 2.5 Обогащение Радара и прозрачность заявок на `/signals/`

1. **Мульти-ТФ матрица (`1h` · `4h` · `12h` · `1d (24h)`) и дата/время сигнала в «Статус радара»:**
   - В [`apps/strategies/resolver.py`](file:///D:/qrconsult_backup/nautilus/apps/strategies/resolver.py) `evaluate_active_strategy` и `evaluate_active_strategy_multitf` обогащаются полями:
     - `signal_at`: timestamp последней закрытой свечи активного таймфрейма (`closed_candle_cutoff(tf)`), для каждой оценки и выбранного итога (плюс при наличии открытой заявки `TradeProposal` отображается и `proposal.created_at`);
     - `tf_matrix`: упорядоченный список оценок по всем 4 таймфреймам `('1h', '4h', '12h', '1d')` (для `1d` отображается `1d / 24h`) с полями `timeframe`, `action`, `strategy_label`, `reason`, `stop_pct`, `take_profit_pct`, `signal_at`, `metrics` (`adx`, `rsi`, `ema_bias` при наличии).
   - В [`templates/signals_desk.html`](file:///D:/qrconsult_backup/nautilus/templates/signals_desk.html) каждая строка таблицы «Статус радара» показывает:
     - монету, марк-цену, funding rate (`FR`) и статус заявки (`Заявка #id (PENDING)`, `Позиция открыта`, либо `Только радар`);
     - направление/стратегию, **дату и время формирования сигнала** (`ДД.ММ.ГГГГ ЧЧ:ММ`), стоп/тейк/% и R:R;
     - компактную **полосу оценок по всем ТФ (`1h`, `4h`, `12h`, `24h`)** с цветовой индикацией (`LONG` / `SHORT` / `HOLD`) и раскрываемую панель (`<details>`) с подробной причиной и метриками по каждому ТФ.
2. **Объяснение и синхронизация расхождения «Радар (`Входы N`) ↔ Активные сигналы для ручного входа (`M`)»:**
   - В заголовке/описании блока «Активные сигналы для ручного входа (M)» и «Статус радара» явно поясняется разница: радар считает **живые условия по текущим свечам** всех пар счёта в моменте, а «Активные сигналы» — это **оформленные карточки `TradeProposal (PENDING)`** с расчётом объёма и риск-фильтром (исключая просроченные заявки и пары с уже открытой позицией).
   - В блоке «Статус радара» показывается бейдж расхождения (например, `В заявках: M · Не оформлено: K · Открыты позиции: P`), а также быстрая кнопка **«Оформить в заявки»** (поштучно или пакетно для активных входов радара), вызывающая штатный `_create_manual_signal_proposal` с учётом `SignalArbiter`, дедупликации и `account_id`.

---

## 3. План верификации

1. **Автоматический сквозной тестовый модуль (`apps/execution/tests_cross_page_qa.py`):**
   - **Матрица GET-маршрутов** (staff и non-staff): все 12 GET-страниц (`/`, `/terminal/`, `/overview/`, `/signals/`, `/advisor/`, `/knowledge/`, `/strategies/`, `/carry/`, `/arbitrage/`, `/research/`, `/agents/`, `/profile/settings/`, `/onboarding/`) отвечают `200`, содержат переключатель счёта и не содержат утечек секретов (`custom_api_key`).
   - **Контракты селекторов и таймфрейма `12h`:** `12h` сохраняется в `api_terminal_preferences`, отдаётся в `advisor`, `runtime_manager`, `patterns.TF_SECONDS`; все `<select>` опции в шаблонах валидны на сервере.
   - **Кросс-страничная синхронизация стратегий:** переключение встроенных/кастомных стратегий в `/strategies/` ↔ `/terminal/` ↔ `/signals/` (`set_strategy_mode` / radar / `scan_now`) ↔ `/advisor/` ↔ `tasks.py` ↔ `ResearchGate` ↔ `/overview/`.
   - **Исправленные POST/API сценарии:** `seed_liquid_pool` в `/terminal/`, `close_position` и редирект на `/overview/`, PRG + `account_id` в `/carry/` и `/research/`, обновление депозита/риска/API-ключей на `/profile/settings/` с отражением на `/overview/` и `/signals/`.
   - **Безопасность и негативные тесты:** не-staff получает `403`/отказ на глобальных мутациях (`/signals/`, `/api/studio/strategies/`, `/api/system/services/`); межпользовательская изоляция в `api_candles_view` и `delete_note`; нечисловые ID и битые JSON дают `400`/корректный редирект без `500`.
2. **Полный регрессионный прогон:**
   - `manage.py makemigrations --check --dry-run` (проверка чистоты миграций)
   - `manage.py check`
   - `manage.py test` (все существующие 337+ тестов + новый `tests_cross_page_qa`)
   - Обновление графа кода: `graphify update .`.
