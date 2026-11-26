# Nautilus Pro Trading Desk — UX & Redesign Spec

**Дата:** 2026-11-27  
**Статус:** Ready for multi-agent review  
**Стыковка с параллельным потоком:**
- **Данные (агент `b9e7ce7a-9b6a-43cd-b94e-a3bb8097943a`):** 16 ликвидных монет (`BTC, ETH, SOL, XRP, BNB, LINK, DOGE, AVAX, SUI, TON, AAVE, BCH, DOT` и др.) с 4+ годами свечей и 365 днями OI/фандинга. Схемы `Candle`, `FundingHistory`, `DerivativesMetric`, `TradingPair` **не меняются**.

---

## 1. Цель

Превратить Nautilus в полноценный **Pro Trading Desk** в духе **Hyperliquid / TradingView Pro / Bybit** — матовый тёмный интерфейс с высокой полезной плотностью данных, где трейдер за 5 секунд после входа видит полную рыночную картину, готовый план сделки и может войти/сопроводить позицию без хождения по 11 разрозненным страницам.

---

## 2. Продуктовые и визуальные решения

### 2.1. Визуальный язык Pro Trading Desk (`nautilus-ds.css`, `terminal.css`)
- **Палитра:** матовый графит (`#0a0d12` canvas, `#11151e` surface, `#181e2a` elevated), тонкие разделители `1px solid rgba(255, 255, 255, 0.07)` вместо вложенных Bootstrap-карточек.
- **Типографика чисел:** строгий `font-variant-numeric: tabular-nums` + моноширинные акценты на всех ценах, `%`, `PnL`, `R`, `Funding`, `OI`.
- **Семантические акценты без неона:** `#0ecb81` (LONG/прибыль), `#f6465d` (SHORT/убыток), `#f0b90b` (предупреждение/ожидание), `#3b82f6` (активный фокус).
- **Эргономика:** тёмные тонкие скроллбары везде, `|unlocalize` на всех `<input type="number">`, полная вместимость на `1136×853` и `1440×900` без горизонтального скролла и обрезки кнопок.

### 2.2. Живая 24h-телеметрия и прогретый watchlist (`apps/market_data/bootstrap_pool.py`)
- `get_pair_market_snapshot(pair)` возвращает `{mark_price, change_24h_pct, volume_24h_usd, open_interest_usd, funding_pct, has_candles}`.
- `activate_liquid_pool(account, limit=8)` активирует до 8 ликвидных пар из загруженного пула по 1-клик кнопке «Загрузить топ-пары» (не воскрешая молча удалённые пользователем пары).
- В Терминале:
  - Компактный 44px топбар с тикер-лентой `Цена · 24h % · Funding · OI`.
  - В watchlist: точка сигнала (`LONG`/`SHORT`/`WAIT`), цветной `24h %`, быстрые фильтры `Все / Сигналы / Позиции`.

### 2.3. Единый источник правды для стратегий и настроек (`apps/strategies/resolver.py`)
- `evaluate_active_strategy(pair, account, global_settings)` объединяет `StrategyStudioService` и встроенные стратегии (`TRIPLE_SUPERTREND`, `MODERATE_TREND`, `FUNDING_SQUEEZE`): активная стратегия из Studio реально работает в Терминале, Сигналах и Советнике.
- В `signals_desk.html` убираются дублирующие формы редактирования депозита/риска/Telegram (остаётся компактная строка состояния + ссылка в `/profile/settings/`).

### 2.4. Карточка торгового решения в Терминале (`apps/decision/trade_card.py`)
- `build_trade_decision_card(pair, account, policy, strategy_result, arbiter, snapshot) -> dict`:
  - `verdict`: `'LONG' | 'SHORT' | 'WAIT'`, `verdict_label`, `summary` на русском без техно-жаргона.
  - `plan`: `{entry, stop_loss, stop_pct, tp1, tp2, tp3, rr_tp2, size_usd, qty, risk_usd, preview}`.
  - `checks`: 3 понятных чека (`Тренд и правила`, `Готовность данных`, `ИИ-Арбитр (RAG)`) со статусами `ok | warn | block`.
- В правой панели Терминала (вкладка «Сделка»): карточка решения с цветовой полосой вердикта, 2-колоночной сеткой уровней/лота и кнопкой **«Подставить в тикет»** (1 клик заполняет Вход, Стоп, Размер и направление).

### 2.5. Контекстный RAG и полезный `quant_local` Советник
- В `apps/decision/influencer_context.py`: `extract_contextual_levels(...)` возвращает `{price, role, source, date, quote}` (отфильтровывая годы `2020..2035` и мусор). В Терминале уровни показываются как `$55,000 · Поддержка · @crypto_frontman` + 1-строчная цитата.
- В `apps/decision/advisor.py`: `quant_local` собирает 4-блочный торговый план на основе `build_trade_decision_card` + `contextual_levels` (структура рынка, вердикт стратегии, уровни RAG с контекстом, план сделки и отмена).

### 2.6. Редизайн ключевых экранов и иерархия навигации
- **Сайдбар (`base_app.html`):** 2 группы — **Торговля** (`Терминал`, `Сводка`, `Сигналы`, `ИИ-Советник`, `База знаний`) и **Лаборатория** (`Стратегии`, `Carry Radar`, `Арбитраж`, `Research Gate`, `MCP Агенты`).
- **Терминал (`/`):** 44px топбар, фильтры watchlist, Карточка решения, плотный док позиций/сигналов/журнала.
- **Сводка (`/overview/`):** компактная биржевая KPI-лента портфеля, таблицы позиций и сигналов на первом экране без скролла, плотный правый блок контура и 24/7 служб.
- **ИИ-Советник (`/advisor/`):** 2-колоночная консоль `100dvh` со структурированными карточками вердикта и чипами-цитатами RAG внутри ответов, однострочная шапка без обрезки кнопок.

---

## 3. Global Constraints

- Keyless-first (`MANUAL` / `SIGNALS` / `PAPER` работают без API-ключей биржи).
- Нулевые изменения в моделях `Candle`, `FundingHistory`, `DerivativesMetric`, `TradingPair`.
- 100% обратная совместимость всех 14 URL-маршрутов и всех существующих Django-тестов.
- Проверка в живом браузере Orca на `1136×853` и `1440×900` + `uv run graphify update .`.
