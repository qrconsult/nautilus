# Nautilus Pro Trading Desk (UX & Redesign) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use `superpowers:subagent-driven-development` (recommended) or `superpowers:executing-plans` to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Реализовать полноценный Pro Trading Desk (Hyperliquid / TradingView Pro / Bybit) поверх 16-монетной базы данных: живая 24h-телеметрия, единый резолвер стратегий, Карточка торгового решения с 1-клик тикетом, контекстные уровни RAG, полезный `quant_local` Советник и визуальный редизайн Терминала, Сводки и Советника.

**Architecture:** Два чистых доменных сервиса (`apps/market_data/bootstrap_pool.py` и `apps/decision/trade_card.py`) + единый резолвер стратегий (`apps/strategies/resolver.py`) + контекстные уровни в `apps/decision/influencer_context.py`, поверх которых выполняется Pro Trading Desk редизайн в `nautilus-ds.css`, `terminal.css`, `terminal.html`, `app.js`, `dashboard.html`, `advisor.html` и `base_app.html`.

**Tech Stack:** Python 3.13 (`uv`), Django 5.1, SQLite WAL, CCXT, Vanilla JS, Lightweight Charts v4.2.1 + TradingView Embed iframe.

**Spec:** [`docs/superpowers/specs/2026-11-27-nautilus-pro-desk-ux-design.md`](../specs/2026-11-27-nautilus-pro-desk-ux-design.md)

## Global Constraints

- Keyless-first: все функции работают без API-ключей биржи (`MANUAL` / `SIGNALS` / `PAPER`).
- Не менять схему моделей `Candle`, `FundingHistory`, `DerivativesMetric`, `TradingPair` (совместимость с загрузкой 16 монет агента `b9e7ce7a-9b6a-43cd-b94e-a3bb8097943a`).
- Все `<input type="number">` используют `|unlocalize`; все числовые колонки/KPI используют `tabular-nums`.
- После правок кода обязательно `uv run python manage.py check`, релевантные `manage.py test`, живая проверка в Orca и `uv run graphify update .`.

## Review Focus

1. **Пустые свечи / метрики:** `get_pair_market_snapshot` и `build_trade_decision_card` не падают при `None` или делении на ноль, отдавая безопасный `WAIT`.
2. **Не воскрешать очищенный watchlist:** `activate_liquid_pool` вызывается только по явному действию пользователя (`action='seed_liquid_pool'`), не нарушая тест на удаление тикеров.
3. **Fallback резолвера стратегий:** при удалении активной пользовательской стратегии в Studio `evaluate_active_strategy` безопасно откатывается на `global_settings.strategy_mode`.
4. **Защита от ложных уровней RAG:** `extract_contextual_levels` игнорирует годы `2020..2035` и числа вне разумного диапазона актива, всегда прикрепляя `source` и `quote`.
5. **Вместимость UI на `1136×853`:** 0 горизонтального overflow, 0 обрезанных кнопок в топбаре Терминала и шапке Советника, 100% читаемый контраст текста.

---

### Task 1: Живая 24h-телеметрия и пул ликвидных пар (`bootstrap_pool`)

**Files:**
- Create: `apps/market_data/bootstrap_pool.py`
- Modify: `apps/execution/terminal_api.py` (`api_terminal_bootstrap`, `api_terminal_watchlist`)
- Test: `apps/market_data/tests_bootstrap_pool.py`

**Interfaces:**
- Consumes: `TradingPair`, `Candle`, `DerivativesMetric`.
- Produces: `get_pair_market_snapshot(pair) -> dict`, `activate_liquid_pool(account, limit=8) -> list[TradingPair]`, поля `change_24h_pct`, `volume_24h_usd`, `open_interest_usd` в `watchlist`, `action='seed_liquid_pool'` в `/api/terminal/watchlist/`.

- [ ] **Step 1:** Написать падающие тесты в `apps/market_data/tests_bootstrap_pool.py` (пустые данные, расчёт `change_24h_pct` и `open_interest_usd`, `activate_liquid_pool`).
- [ ] **Step 2:** Запустить `uv run python manage.py test apps.market_data.tests_bootstrap_pool -v 2` (ожидаемо FAIL).
- [ ] **Step 3:** Реализовать `apps/market_data/bootstrap_pool.py` и подключить в `apps/execution/terminal_api.py`.
- [ ] **Step 4:** Прогнать `uv run python manage.py test apps.market_data.tests_bootstrap_pool apps.execution.tests_terminal -v 1` (ожидаемо PASS).
- [ ] **Step 5:** `git commit -m "feat: add liquid bootstrap pool and 24h market snapshot in terminal"`.

---

### Task 2: Единый резолвер стратегий и дедупликация настроек

**Files:**
- Modify: `apps/strategies/studio.py` (`get_active_strategy`)
- Create: `apps/strategies/resolver.py` (`evaluate_active_strategy`)
- Modify: `apps/execution/terminal_api.py`, `apps/execution/views.py`, `templates/signals_desk.html`
- Test: `apps/strategies/tests_resolver.py`

**Interfaces:**
- Consumes: `StrategyStudioService`, `TripleSuperTrendStrategy`, `ModerateTrendStrategy`, `FundingOISqueezeStrategy`.
- Produces: `evaluate_active_strategy(pair, account, global_settings) -> dict` (`action`, `strategy`, `strategy_label`, `source`, `entry_price`, `stop_loss`, `take_profit`, `reason`, `metrics`, `rule_votes`).

- [ ] **Step 1:** Написать падающие тесты в `apps/strategies/tests_resolver.py` (приоритет активной стратегии Studio, fallback на встроенную).
- [ ] **Step 2:** Запустить `uv run python manage.py test apps.strategies.tests_resolver -v 2` (ожидаемо FAIL).
- [ ] **Step 3:** Реализовать `get_active_strategy` и `apps/strategies/resolver.py`, подключить в `terminal_api.py` и `views.py`, заменить дубли форм в `templates/signals_desk.html` на компактную статус-полосу + ссылку в `/profile/settings/`.
- [ ] **Step 4:** Прогнать `uv run python manage.py test apps.strategies.tests_resolver apps.execution.tests_mvp apps.execution.tests_terminal -v 1` (ожидаемо PASS).
- [ ] **Step 5:** `git commit -m "feat: unify active strategy resolver and deduplicate signals settings"`.

---

### Task 3: Карточка торгового решения (`trade_card`)

**Files:**
- Create: `apps/decision/trade_card.py`
- Modify: `apps/execution/terminal_api.py` (добавить `trade_card` в `api_terminal_chart`)
- Test: `apps/decision/tests_trade_card.py`

**Interfaces:**
- Consumes: `evaluate_active_strategy` (Task 2), `get_pair_market_snapshot` (Task 1), `SignalArbiter`, `RiskPolicy`.
- Produces: `build_trade_decision_card(...) -> dict` (`verdict`, `verdict_label`, `summary`, `strategy_label`, `plan`, `checks`, `market_snapshot`).

- [ ] **Step 1:** Написать падающие тесты в `apps/decision/tests_trade_card.py` (полный расчёт LONG-плана и размера позиции, блокировка по VETO, уменьшение на 50% по REDUCE_50, безопасный `WAIT` на пустом снапшоте).
- [ ] **Step 2:** Запустить `uv run python manage.py test apps.decision.tests_trade_card -v 2` (ожидаемо FAIL).
- [ ] **Step 3:** Реализовать `apps/decision/trade_card.py` и подключить в `api_terminal_chart`.
- [ ] **Step 4:** Прогнать `uv run python manage.py test apps.decision.tests_trade_card apps.execution.tests_terminal -v 1` (ожидаемо PASS).
- [ ] **Step 5:** `git commit -m "feat: add Trade Decision Card domain service and terminal API payload"`.

---

### Task 4: Контекстные уровни RAG и структурированный `quant_local` Советник

**Files:**
- Modify: `apps/decision/influencer_context.py` (`extract_contextual_levels`)
- Modify: `apps/decision/advisor.py` (апгрейд `_build_quant_local_answer` через `build_trade_decision_card` + `contextual_levels`)
- Test: `apps/decision/tests_rag_levels.py`

**Interfaces:**
- Consumes: `build_trade_decision_card` (Task 3), `KnowledgeRAGService`.
- Produces: `contextual_levels` в `get_multi_source_context`, структурированный 4-блочный разбор в `NautilusAdvisorService`.

- [ ] **Step 1:** Написать падающие тесты в `apps/decision/tests_rag_levels.py` (извлечение цены с ролью/источником/цитатой, фильтрация годов `2020..2035`).
- [ ] **Step 2:** Запустить `uv run python manage.py test apps.decision.tests_rag_levels -v 2` (ожидаемо FAIL).
- [ ] **Step 3:** Реализовать `extract_contextual_levels` и обновить `_build_quant_local_answer`.
- [ ] **Step 4:** Прогнать `uv run python manage.py test apps.decision.tests_rag_levels apps.decision.tests_advisor apps.decision.tests_rag -v 1` (ожидаемо PASS).
- [ ] **Step 5:** `git commit -m "feat: add contextual RAG levels and structured quant_local advisor"`.

---

### Task 5: Навигация (Торговля + Лаборатория) и Pro Trading Desk Redesign (Терминал, Сводка, Советник)

**Files:**
- Modify: `static/css/nautilus-ds.css` (палитра `#0a0d12 / #11151e / #181e2a`, hairline-бордеры, `#0ecb81 / #f6465d / #f0b90b`, `tabular-nums`, компактные KPI/таблицы)
- Modify: `templates/base_app.html` (перегруппировка сайдбара на `Торговля` [5] + `Лаборатория` [5], bump `?v=`)
- Modify: `static/css/terminal.css`, `templates/terminal.html`, `static/js/terminal/app.js` (44px топбар с `24h %` и `OI`, фильтры watchlist `Все / Сигналы / Позиции`, кнопка «Загрузить топ-пары», рендер Карточки решения + 1-клик «Подставить в тикет», контекстные уровни RAG с цитатой, плотный док)
- Modify: `templates/dashboard.html` (компактная биржевая KPI-лента, таблицы позиций/сигналов на первом экране, плотный правый блок контура и служб)
- Modify: `templates/advisor.html` (структурированные карточки вердикта и чипы-цитаты RAG в ответах)
- Modify: `docs/README.md`

**Interfaces:**
- Consumes: все поля из Tasks 1–4.
- Produces: целостный Pro Trading Desk UI на `/`, `/overview/`, `/advisor/` без обрезки элементов и горизонтального скролла на `1136×853` и `1440×900`.

- [ ] **Step 1:** Обновить дизайн-токены в `static/css/nautilus-ds.css` и структуру сайдбара в `templates/base_app.html`.
- [ ] **Step 2:** Выполнить редизайн Терминала (`terminal.css`, `terminal.html`, `app.js`), подключив Карточку решения, 1-клик тикет, 24h%/OI, фильтры watchlist и контекстные уровни RAG.
- [ ] **Step 3:** Выполнить редизайн Сводки (`templates/dashboard.html`) и Советника (`templates/advisor.html`).
- [ ] **Step 4:** Запустить `uv run python manage.py check`, полный набор затронутых тестов, `uv run graphify update .` и живую браузерную приёмку в Orca со скриншотами (`/`, `/overview/`, `/advisor/`, `/signals/`, `/knowledge/`).
- [ ] **Step 5:** `git commit -m "feat(ui): Pro Trading Desk redesign for Terminal, Overview, and Advisor"`.
