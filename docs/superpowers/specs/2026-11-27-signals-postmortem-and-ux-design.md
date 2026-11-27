# Самооценка архивных сигналов и компактный UI пульта `/signals/`

**Дата:** 2026-11-27  
**Статус:** Проектный документ (ожидает builder-проверки и утверждения)  
**Затрагиваемые подсистемы:** `apps/execution`, `apps/market_data/tasks.py`, `templates/signals_desk.html`, `static/`

---

## 1. Контекст и постановка задачи

По итогам эксплуатации пульта `/signals/?account_id=1`:
1. **Отсутствует доказанная обратная связь по ушедшим в архив сигналам:** в таблице ротации видны только статус (`В архиве`, `Пропущен`, `Взят в работу`) и причина выбытия (`истёк срок`, `прошёл 75%+ пути к цели`), но нет ответа на главный вопрос — **принёс бы сигнал прибыль, сколько в `$` и `R`, и каков фактический винрейт стратегии**.
2. **Страница `/signals/` перегружена по вертикали:** каждая активная заявка разворачивается целиком (метрики, пошаговая инструкция биржи, обоснование, лесенка стопов, форма ввода), из-за чего страница сильно вытягивается, а быстро отобрать сигналы по тикеру, уровню риска, потенциальной прибыли или размеру позиции невозможно.
3. **Неочевидность авто-расчёта размера позиции:** пользователь видит готовую сумму (`$1,235.96`, `25% от депозита`), но без прямой расшифровки формулы (`допустимый убыток ÷ дистанция до Stop-Loss`) непонятно, почему сумма именно такая.

---

## 2. Цели, не-цели и ограничения

### Цели
1. **Честная пост-мортем самооценка архивных сигналов (`SignalOutcomeEvaluator`):**
   - Для взятых в работу (`CONFIRMED`) — подтягивать реальный/текущий `PnL ($)` и `R-multiple` связанной ручной позиции (`Position`).
   - Для ушедших в архив без входа (`EXPIRED`, `REJECTED`) — моделировать вероятный исход по реальным закрытым свечам БД после `created_at` по строгим консервативным правилам (учёт комиссий/проскальзывания, запрет lookahead, при одновременном касании SL и TP внутри одной свечи засчитывается `SL`).
   - Хранить результаты в БД (`TradeProposal`), чтобы страница `GET /signals/` читала их за `O(1)` без пересчёта свечей на каждом HTTP-запросе.
   - Показать агрегированную статистику эффективности по архиву: `Win Rate %`, средний `R`, суммарный итог `$`, `Profit Factor` и сводку по стратегиям.
2. **Компактный аккордеон активных сигналов с клиентскими фильтрами и скроллом:**
   - Все активные карточки по умолчанию **свёрнуты в 1 компактную строку** и помещены в скроллируемый контейнер (`max-height: 580px`).
   - Панель мгновенных фильтров (без перезагрузки): тикер, рискованность (`APPROVE` / `REDUCE_50` / макс. `SL %`), минимальная цель прибыли `$`, максимальный размер позиции `$` и сортировка.
   - Состояние открытых аккордеонов и фильтров сохраняется при 60-секундном авто-обновлении `/api/signals/live/`.
3. **Прозрачность расчёта размера позиции:**
   - Сохранить `Risk-Based Sizing` (`ExecutionEngine.calculate_position_size`), но явно показывать в раскрытой карточке формулу с конкретными числами данного сигнала (`допустимый риск −$X ÷ стоп Y% = размер $Z`) и дать фильтр потолка размера `$`.

### Не-цели и анти-цели
- **Не-цель:** изменение алгоритма `ExecutionEngine.calculate_position_size` или генерации торговых сигналов стратегий.
- **Анти-цель:** нельзя делать виртуальную самооценку «задним числом в свою пользу» — симуляция обязана проверять факт достижения цены входа до `expires_at`, вычитать комиссию/проскальзывание и ставить `SL` раньше `TP` внутри бара.
- **Анти-цель:** нельзя перегружать `GET /signals/` тяжёлым прогоном свечей по 50 архивным записям (целевое время тёплого `GET` должно оставаться `<= 250 ms`).

---

## 3. Архитектура: Самооценка сигналов (`SignalOutcomeEvaluator`)

### 3.1. Расширение модели `TradeProposal` (`apps/execution/models.py` + миграция `0008`)

Добавить в `TradeProposal` поля результата:
- `position`: `ForeignKey(Position, on_delete=models.SET_NULL, null=True, blank=True, related_name='source_proposals')` — связывается при подтверждении заявки во всех точках входа (`signals_desk_view`, `dashboard_view`, `terminal_api._take_signal`).
- `outcome_status`: `CharField(max_length=24, blank=True, default='', db_index=True)` — значения:
  - `''` (не оценивался / ошибка `FAILED`),
  - `'TRACKING'` (в процессе наблюдения, горизонт ещё не закрыт),
  - `'TP_HIT'` (достигнут Take-Profit),
  - `'SL_HIT'` (сработал начальный Stop-Loss),
  - `'TRAILING_PROFIT'` (выход по ступени лесенки стопа с прибылью),
  - `'BREAKEVEN'` (выход по сдвинутому в безубыток стопу),
  - `'TIME_EXIT_WIN'` / `'TIME_EXIT_LOSS'` (закрытие по истечении горизонта наблюдения),
  - `'NOT_FILLED'` (цена за окно жизни `created_at..expires_at` не дошла до входа или уже пробила SL / ушла к TP),
  - `'NO_DATA'` (история закрытых свечей в БД не покрывает окно `created_at..expires_at` — старая заявка до загрузки истории или пропуск в свечах; исключается из метрик эффективности),
  - `'LIVE_POSITION'` (для `CONFIRMED` — данные берутся из реальной `Position`).
- `outcome_mode`: `CharField(max_length=16, blank=True, default='')` (`'ACTUAL'` | `'SIMULATED'`).
- `outcome_is_final`: `BooleanField(default=False, db_index=True)` — после фиксации итогового выхода запись никогда не пересчитывается.
- `outcome_pnl_usd`: `DecimalField(max_digits=18, decimal_places=4, null=True, blank=True)`
- `outcome_pnl_pct`: `FloatField(null=True, blank=True)` (в % от `size_usd`)
- `outcome_r`: `FloatField(null=True, blank=True)` (`outcome_pnl_usd / initial_risk_usd`)
- `outcome_exit_price`: `DecimalField(max_digits=18, decimal_places=8, null=True, blank=True)`
- `outcome_mfe_r`: `FloatField(null=True, blank=True)` (максимальный ход в плюс в `R`)
- `outcome_mae_r`: `FloatField(null=True, blank=True)` (максимальная просадка в `R`)
- `outcome_bars_checked`: `PositiveIntegerField(default=0)`
- `outcome_evaluated_at`: `DateTimeField(null=True, blank=True)`

### 3.2. Правила расчёта `SignalOutcomeEvaluator` (`apps/execution/outcome_evaluator.py`)

Константы:
- `TAKER_FEE = 0.0005`, `SLIPPAGE = 0.0005` (идентично `ExecutionEngine`).
- Горизонт наблюдения по таймфрейму сигнала (`HORIZON_HOURS`):
  `{'15m': 24, '1h': 48, '4h': 96, '12h': 144, '1d': 240}` (по умолчанию `72` ч).

Алгоритм для одной записи `proposal`:
1. **`status == 'FAILED'`**: `outcome_status=''`, `outcome_mode=''`, `outcome_is_final=True`.
2. **`status == 'CONFIRMED'` (`mode = 'ACTUAL'`):**
   - Берём `proposal.position` (если `None` для старых записей — ищем ближайшую `MANUAL`-позицию той же `account` + `pair` в окне `decided_at ± 2 мин`).
   - Если `Position` найдена:
     - начальный риск `risk_usd = notional * abs(entry - init_stop) / entry`;
     - если `pos.status == 'CLOSED'`: `outcome_pnl_usd = pos.realized_pnl`, `outcome_exit_price = pos.exit_price`, `outcome_status = 'TP_HIT'` / `'SL_HIT'` / `'TRAILING_PROFIT'` / `'BREAKEVEN'` / `'TIME_EXIT_WIN'` / `'TIME_EXIT_LOSS'` по фактическим ценам/PnL, `outcome_is_final = True`;
     - если `pos.status == 'OPEN'`: `outcome_status = 'LIVE_POSITION'`, `outcome_pnl_usd = pos.unrealized_pnl`, `outcome_is_final = False`.
   - Если связанная `Position` не найдена (удалена/нет данных) — fallback на сценарную симуляцию `SIMULATED`.
3. **`status in ('EXPIRED', 'REJECTED')` (`mode = 'SIMULATED'`):**
   - Базовые проверки: если `entry <= 0`, `stop <= 0` или `size_usd <= 0` -> `NOT_FILLED`, `outcome_is_final=True`.
   - Если `proposal.execution_error` указывает на пробой до входа (`'Цена ушла ниже Stop-Loss'`, `'Цена ушла выше Stop-Loss'`, `'Цель Take-Profit уже достигнута без входа'`, `'Цена уже прошла 75%+ пути к цели'`, `'По монете уже открыта позиция'`):
     - Причины `'Стоп пробит'` / `'Цель уже достигнута'` / `'75%+'` считаются пропущенным/несостоявшимся входом (`NOT_FILLED`, `outcome_is_final=True`, `pnl_usd=0`), т.к. сигнал не допускал вход на этих ценах.
     - Исключение? Нет — в ротации эти причины фиксируются только пока заявка не была принята, поэтому честно помечать их как `NOT_FILLED`, а реальный расчёт вести для сигналов со статусами `REJECTED` (пропущен пользователем), `EXPIRED` по тайм-ауту (`Истёк срок актуальности сигнала`) или `Заменён более свежим сигналом`.
   - Загрузка закрытых свечей для `proposal.pair`:
     - используем `fetch_closed_candles_tuples(...)` внутри `evaluation_cache()` (`cutoff = закрытые свечи <= now`);
     - выбираем `'15m'`, только если в БД есть закрытые `15m`-свечи, покрывающие окно `[created_at .. min(expires_at, horizon_end)]`, иначе используем `'1h'`.
   - Покрытие истории (защита от ложных `NOT_FILLED` на старых заявках):
     - Если в окне `[created_at .. expires_at]` нет ни одной закрытой свечи:
       - если заявка свежая (`now - created_at <= timedelta(hours=6)` или ещё нет ни одной свечи позже `expires_at`) -> `outcome_status='TRACKING'`, `outcome_is_final=False` (планировщик скоро докачает свечи);
       - если `now - created_at > timedelta(hours=6)` и свечей в этом диапазоне нет (история в БД начинается позже или содержит пропуск) -> `outcome_status='NO_DATA'`, `outcome_is_final=True` (`pnl_usd=None`, не портит `NOT_FILLED` и статистику).
   - **Определение входа на свечах `[created_at .. expires_at]`:**
     - Находим свечи в окне входа (`bar_close_ts > created_at` и `bar_open_ts <= expires_at`).
     - На первом баре окна: если до открытия бара цена пробила `SL` (`LONG: bar.open <= stop`, `SHORT: bar.open >= stop`) или уже достигла `TP` (`tp and (LONG: bar.open >= tp | SHORT: bar.open <= tp)`) -> `NOT_FILLED`, `outcome_is_final=True`.
     - Вход считается состоявшимся на первом баре окна входа, где `bar.low <= entry <= bar.high` (касание лимитного уровня входа) ИЛИ на самом первом баре окна, если `abs(bar.open - entry) / entry <= 0.005` (рыночный вход сразу после появления сигнала в пределах `0.5%`, цена входа `worst(entry, bar.open)`).
     - Если свечи окна входа есть в БД, условие входа ни на одной из них не выполнилось и `now > expires_at` -> `NOT_FILLED`, `outcome_is_final=True`.
   - **Симуляция сопровождения после входа до `horizon_end = created_at + timedelta(hours=HORIZON_HOURS[tf])`:**
     - Идём по закрытым свечам строго **после** свечи входа (и в оставшейся части бара входа — conservative SL-check).
     - На каждой свече:
       1. Обновляем `MFE_R` и `MAE_R` по `high`/`low` свечи.
       2. **Worst-case порядок выхода внутри свечи:**
          - Сначала проверяем текущий `active_stop` (`LONG: low <= active_stop`, `SHORT: high >= active_stop`). Если задет — выход по `worse(open, active_stop)` с проскальзыванием `SLIPPAGE` и комиссией `TAKER_FEE` на вход и выход. Классификация: `SL_HIT` (если стоп на начальном уровне), `BREAKEVEN` (если стоп сдвинут в БУ / около входа и `abs(outcome_r) < 0.25`), `TRAILING_PROFIT` (если `active_stop` в прибыльной зоне и `pnl_usd > 0`). Финал (`outcome_is_final=True`).
          - Иначе проверяем `take_profit_price` (`tp > 0`). Если достигнут — выход по `tp` с проскальзыванием и комиссиями, `TP_HIT`, финал (`outcome_is_final=True`).
       3. После проверки выхода на закрытии свечи обновляем `active_stop` динамически по правилу `ExecutionEngine.update_positions_trailing` (если стратегия != `'mean_reversion'`): берём `step_r = float(sig.get('step_r') or 1.0)` (без искусственного потолка в 4 шага: при достижении `k = int(r_high // step_r) >= 1` новый стоп сдвигается в `entry` при `k == 1` и на `entry +/- (k - 1) * step_r * risk_price` при `k >= 2`, строго монотонно только в сторону прибыли).
     - Если дошли до конца доступных свечей:
       - При `now >= horizon_end` — виртуальное закрытие по `close` последней свечи в горизонте (с комиссиями и проскальзыванием): `TIME_EXIT_WIN` (если `pnl_usd > 0`) или `TIME_EXIT_LOSS`, `outcome_is_final=True`.
       - При `now < horizon_end` — промежуточный mark-to-market по последнему `close`, `outcome_status='TRACKING'`, `outcome_is_final=False`.

### 3.3. Где и когда запускается самооценка + расчёт статистики архива

1. **Автоматически в планировщике (`run_market_data_scheduler()`):** в конце цикла по активному счёту (после `rotate_stale_proposals`) вызывается `SignalOutcomeEvaluator.evaluate_account(acc)` внутри `evaluation_cache()` (оценивает только записи с `outcome_is_final=False`, максимум 50 за цикл, без сетевых запросов CCXT).
2. **Вручную из UI (`POST /signals/` `action='recompute_archive_outcomes'`):** кнопка в шапке архива для принудительного пересчёта на месте (пересчитывает незавершённые записи с `outcome_is_final=False` и записи со статусом `NO_DATA` на случай докачки истории).
3. **На `GET /signals/`:** строго **0 свечных вычислений и 0 записей в БД**. Используются сохранённые в БД поля `TradeProposal`, а для `TRACKING` / `LIVE_POSITION` для отображения текущего состояния может браться уже загруженный `latest_metrics_by_pair`.
4. **Сводка `archive_stats` (`SignalOutcomeEvaluator.summarize(archived_list)`):**
   - `total_archived`: всего в выборке (берём последние `50` архивных записей на счёте);
   - **Завершённые результативные сделки (`FINAL_OUTCOME_STATUSES`):** `('TP_HIT', 'SL_HIT', 'TRAILING_PROFIT', 'BREAKEVEN', 'TIME_EXIT_WIN', 'TIME_EXIT_LOSS')` с `outcome_is_final=True` и ненулевым `outcome_pnl_usd`.
   - `evaluated_count`: число завершённых результативных сделок в `FINAL_OUTCOME_STATUSES` (не включает `TRACKING`, `LIVE_POSITION`, `NOT_FILLED`, `NO_DATA`, `FAILED`).
   - `tracking_count` (`TRACKING` + `LIVE_POSITION`), `not_filled_count` (`NOT_FILLED`), `no_data_count` (`NO_DATA`).
   - **Единое правило классификации среди `evaluated_count` (`outcome_is_final=True`):**
     - `breakeven_count`: записи со статусом `'BREAKEVEN'` (или `abs(outcome_r) < 0.25` при срабатывании перенесённого в БУ стопа) — **исключаются** из `losses_count` и знаменателя `win_rate_pct`, чтобы микрокомиссия на БУ не искажала винрейт;
     - `wins_count`: среди оставшихся завершённых те, у кого `outcome_pnl_usd > 0`;
     - `losses_count`: среди оставшихся завершённых те, у кого `outcome_pnl_usd <= 0`;
     - `win_rate_pct`: `round(wins_count / (wins_count + losses_count) * 100, 1)` (если `wins_count + losses_count > 0`, иначе `None`);
     - `avg_r`, `total_pnl_usd`, `profit_factor`: агрегируются строго по завершённым `evaluated_count` (`outcome_is_final=True`, включая фактический Net PnL по `BREAKEVEN`, без примеси нереализованного `TRACKING`/`LIVE_POSITION`);
     - `by_strategy`: разбивка по стратегиям на том же наборе завершённых `evaluated_count`.

---

## 4. Архитектура: Компактный аккордеон, фильтры и скролл на `/signals/`

### 4.1. Аннотация карточек в `_annotate_proposal` (`apps/execution/views.py`)

Для клиентской фильтрации, сортировки и пояснения формулы добавить в возвращаемый словарь:
- Числовые атрибуты: `size_usd_val` (`float`), `risk_usd_val` (`float`), `reward_usd_val` (`float`), `rr_ratio_val` (`float`), `stop_pct_val` (`float`), `created_ts` (`int` epoch ms).
- `sizing_formula_hint`: человекочитаемая строка, например:  
  `"Расчёт лота: допустимый убыток $24.99 ÷ стоп 2.02% = $1,235.96"` (с пометкой `" · фильтр ×0.5"` если `arbiter_verdict == 'REDUCE_50'`).
- Самооценка для архива (`outcome_*`): `outcome_badge_cls`, `outcome_label` (например, `+TP`, `Stop-Loss`, `Трейлинг +`, `Безубыток`, `По сроку +`, `Не дошла`, `Нет свечей`, `В игре`), `outcome_pnl_fmt` (`+$37.49` / `−$24.99`), `outcome_r_fmt` (`+1.50R`), `outcome_mfe_mae_hint` (`Макс. ход +1.8R / просадка −0.3R`), `outcome_mode_label` (`Факт` vs `Тест по свечам`), `outcome_pnl_num`.

### 4.2. UI и клиентское поведение (`templates/signals_desk.html`)

1. **Активные сигналы (скролл + аккордеон + фильтры):**
   - В заголовке блока добавляется панель фильтров `#activeSignalsToolbar`:
     - Поиск по тикеру (`input[type="search"]`, placeholder `Тикер: BTC, KAS...`);
     - Рискованность (`select`: `Все уровни`, `Низкий риск (APPROVE, SL ≤ 3%)`, `Повышенный (фильтр ×0.5)`, `Стоп ≤ 3%`, `Стоп ≤ 5%`);
     - Мин. цель прибыли `$` (`input/select`: `Любая`, `От $15`, `От $30`, `От $50`, `От $100`);
     - Макс. размер `$` (`input/select`: `Любой`, `До $250`, `До $500`, `До $1,000`, `До $2,000`);
     - Сортировка (`Новые`, `Прибыль $ ↓`, `R:R ↓`, `Риск $ ↑`, `Размер $ ↑`);
     - Счётчик `Показано N из M` и кнопка сброса.
   - Список `.sig-acc-list` с `max-height: 580px; overflow-y: auto; padding-right: 4px;`.
   - Каждая карточка `.sig-acc-item` содержит `data-symbol`, `data-verdict`, `data-stop-pct`, `data-risk-usd`, `data-reward-usd`, `data-size-usd`, `data-rr`, `data-created-ts`, `data-prop-id`.
   - **По умолчанию все карточки свёрнуты**:
     - `.sig-acc-summary` (`type="button"`, `aria-expanded="false"`): в одну компактную полосу выводит направление (`LONG/SHORT`), тикер, стратегию+ТФ, `Вход → Сейчас` (с живыми `data-live-price` / `data-live-diff`), `Риск −$ / SL%`, `Цель +$ / R:R`, `Размер $ (%)`, значок фильтра, `data-live-ttl` и шеврон раскрытия.
     - `.sig-acc-body.d-none`: содержит 4 детальных плашки (включая расшифровку формулы `sizing_formula_hint`), 3-шаговую инструкцию для биржи, объяснимость, лесенку стопов и форму `Я вошёл / Пропустить`.
   - Живой поллер (`/api/signals/live/`) обновляет цены, разницу к входу и TTL прямо внутри свёрнутых заголовков и сохраняет `Set` раскрытых `proposal_id` + выбранные фильтры в `sessionStorage`.

2. **Архив и самооценка (сводка + фильтры + скролл):**
   - Увеличить выборку архива в `signals_desk_view` до `50` последних записей (`[:50]`).
   - Вверху блока — компактная полоса KPI (`archive_stats`): `Оценено`, `Win Rate %`, `Средний R`, `Итого $`, `Profit Factor`, бейджи по стратегиям и кнопка `Пересчитать архив` (`action="recompute_archive_outcomes"`).
   - Быстрые клиентские вкладки-фильтры по архиву (`Все`, `Прибыльные`, `Убыточные`, `Взятые`, `Не вошёл / отмена`) и скроллируемая таблица (`max-height: 440px; overflow-y: auto`) с новой колонкой **«Самооценка (итог $ / R)»**.

---

## 5. План верификации

1. **Юнит- и интеграционные тесты `SignalOutcomeEvaluator` (`apps/execution/tests_signals.py`):**
   - `LONG` / `SHORT` симуляция: точный выход по `TP_HIT`, `SL_HIT`, worst-case приоритет `SL` при задевании и SL и TP на одной свече.
   - Трейлинг-выход (`TRAILING_PROFIT` / `BREAKEVEN`) без lookahead, динамическое движение свыше `+4R` по `step_r`, и исключение `BREAKEVEN` из знаменателя `win_rate_pct` (`losses_count` не включает БУ).
   - Учёт комиссий (`0.05% × 2`) и slippage (`0.05% × 2`): реальный `pnl_usd < gross`.
   - `NOT_FILLED` (цена не дошла до входа или пробила SL до входа при наличии свечей) vs `NO_DATA` (старая заявка без покрытия исторических свечей в БД) + исключение `TRACKING` / `LIVE_POSITION` / `NOT_FILLED` / `NO_DATA` из финальных KPI `archive_stats`.
   - `CONFIRMED` + связанная `Position` (`OPEN` -> `LIVE_POSITION`, `CLOSED` -> фактический `realized_pnl`, `outcome_is_final=True`), в т.ч. при создании позиции через `/signals/`, `/overview/` и `/terminal/`.
   - Повторный вызов `evaluate_account` не пересчитывает строки с `outcome_is_final=True`.
2. **Тесты `/signals/` UI, `archive_stats` и производительности (`apps/execution/tests_signals.py`):**
   - `GET /signals/` не вызывает свечной пересчёт (`evaluate_proposal_outcome` = 0 вызовов на `GET`), рендерит `sizing_formula_hint`, компактный аккордеон (свёрнут по умолчанию: `aria-expanded="false"`), панель фильтров (`data-sig-filter`) и сводку `archive_stats`.
   - `POST action=recompute_archive_outcomes` пересчитывает нефинализированные архивные заявки и сохраняет итоги в БД.
   - Регрессия `apps.execution`, `apps.market_data` (включая `run_market_data_scheduler`) и `makemigrations --check --dry-run`.
