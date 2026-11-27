# Лабораторные страницы: выравнивание с ядром Nautilus (шаг A → шаг B)

**Дата:** 2026-11-28
**Статус:** черновик на утверждение заказчиком
**Источник решения:** пользователь выбрал подход B («интеграция в единый контур») с первым шагом A («быстрый косметический слой») в диалоге 2026-11-28
**Категория:** проект (несколько приложений, миграция БД, изменение ядра)

---

## 1. Зачем это нужно

Четыре «лабораторные» страницы — `/strategies/`, `/carry/`, `/arbitrage/`, `/research/` — работают, но живут параллельно с ядром системы. Они используют собственные хранилища, собственные расчёты и синхронную модель там, где ядро уже перешло на БД-задачи, общие метрики и event-aware арбитраж. Из-за этого пользователь видит на страницах статусы и цифры, которые расходятся с реальными решениями `orchestrator` / `ResearchGate` / execution.

### Фактические основания (собрано 2026-11-28)

| Факт | Где проверено |
|---|---|
| Шаблоны четырёх страниц последний раз менялись 27.11 (`chore: snapshot uncommitted baseline`), ядро — 28.11 (event intelligence, As-Of API, postmortem, full timeline) | `git log -1` по файлам |
| `/strategies/`: вживую HOLD, LONG 1 / SHORT 1 при пороге 2; Net Return −2.32%, Winrate 25%, 12 сделок, Max DD 5.11%, PF 0.74 | Orca-браузер, клик «Проверить» |
| `/carry/`: GET пересчитывает и записывает `CarrySnapshot` по всем активным парам (`CarryAnalyzer.scan(..., save=True)`) | `apps/execution/views.py:653` |
| `/carry/`: страница показывает `ACTIONABLE` по `CarryAnalyzer`, а исполнение использует `CarryEngine.analyze_pair` с проверками basis и свежести цены | `views.py:653` vs `orchestrator.py:241` |
| `/arbitrage/`: кэш — статический атрибут класса (`_cached_scan`), TTL 300 с, не живёт между воркерами; комиссия 0.10% и 8-часовой funding захардкожены | `arbitrage.py:97-106, 24, 175` |
| `/arbitrage/`: лучший живой спред дал net ≈ 0.0395% ≈ $0.39 на $1000 при статусе «СПРЕД > 0» | Orca-браузер |
| `/research/`: walk-forward выполняется внутри HTTP-запроса (JS предупреждает «может занять несколько минут»), потом полный редирект | `views.py:705-736`, `research.html` |
| `/research/`: в истории есть `PASSED` с DSR 0.01–0.10 от 26.11, но колонок `engine_version` / возраста данных нет, хотя гейт их проверяет | Orca-браузер, `gate.py:80, 110` |
| `/research/`: кросс-секционный рейтинг помечен «на 26.11.2026» при текущей дате 28.11 | Orca-браузер |
| Studio вызывает `SignalArbiter.evaluate` с пустым `metrics` и без `account` / `strategy`, поэтому слои credibility / divergence / strategy-fit V2 не получают данных; при HOLD сразу «Ожидание сигнала» | `studio.py:523-525`, `arbiter.py:120, 167-214` |
| Арбитр применяется дважды: `resolver._evaluate_studio_strategy` → `evaluate_live` → arbiter, затем `terminal_api.py:727` → arbiter уже с полным контекстом | `resolver.py`, `terminal_api.py` |
| `ResearchGate` жёстко блокирует `studio_active`, пути в LIVE нет | `gate.py:55-59` |
| `BacktestEngine` поддерживает только 8 именованных стратегий; кастомных правил Studio там нет | `backtest.py:946-950`, `_default_grid`, `simulate` |
| `resolver.py` уже является единым входом «Studio + встроенные стратегии» и используется терминалом/сигналами/адvisor/планировщиком — дублировать его нельзя | `apps/strategies/resolver.py` |

---

## 2. Намерение, цели, границы

### Намерение
Сделать лабораторные страницы честным «передним краем» уже существующего ядра: та же логика, те же пороги, та же модель фоновых задач и тот же путь Research Gate → LIVE. Не создавать пятую систему.

### Цели
1. Устранить противоречия между подписями на страницах и реальными решениями (`ACTIONABLE`, `PASSED`, `ИИ-Арбитр`).
2. Перевести тяжёлые операции с синхронного запроса на фоновые задачи с опросом статуса, по образцу `KnowledgeJobManager`.
3. Дать кастомной стратегии Studio полноценный walk-forward допуск `wf-v1` и снять искусственный hard-block в `ResearchGate`.
4. Сохранить все четыре URL, навигацию и привычные сценарии пользователя.

### Не-цели
- Не переписывать терминал, signals, knowledge, advisor, decision pipeline.
- Не объединять четыре страницы в один workspace (это отдельный подход C, не выбран).
- Не менять математику `BacktestEngine` для существующих 8 стратегий и не пересчитывать их исторические `BacktestResult`.
- Не делать новые кнопки «торговать» на страницах арбитража и carry.

### Анти-цели (что считается провалом даже при работающем коде)
- Показать зелёный `ACTIONABLE`, который execution всё равно не исполнит.
- Показать `PASSED` без указания движка и давности данных.
- Назвать кнопку «ИИ-арбитр», если в неё не передаётся контекст.
- Сделать «прогон Studio через Research Gate» через прокси-стратегию (например, подменить кастомные правила на `triple_supertrend`): это создаст красивый, но ложный допуск.

---

## 3. Ограничения

1. В рабочем дереве уже есть незакоммиченные правки пользователя в `apps/core/runtime_manager.py`, `apps/decision/fundamentals.py`, `apps/decision/pipeline.py`, `apps/decision/sources.py`, `apps/market_data/fundamentals_ingestion.py`, `apps/market_data/management/commands/sync_fundamentals.py`, `scripts/fetch_youtube_subs.py`. Не перезаписывать, не ревертить, не включать в текущие коммиты.
2. Единый вход стратегии — `apps/strategies/resolver.py`; всеGetter'ы терминала/сигналов/адvisor/планировщика должны продолжить работать через него.
3. `KnowledgeJobManager` (`apps/decision/pipeline.py:106-325`) — эталон фоновых задач: single-flight, успешное=False при застрявших >30 мин, `threading.Thread` + `close_old_connections()`, поля `status/stage/progress_pct/processed_items/total_items/summary_json/error_text/started_at/updated_at/finished_at`.
4. Изменения глобальных стратегий в Studio доступны только `is_staff` (`mvp_views.py:901-905`). Сохранить это правило.
5. Все аккаунты выбираются из пользователя (`_resolve_user_account`, `ExchangeAccount.objects.filter(user=request.user)`); фоновые задачи обязаны проверять владельца аккаунта и не принимать чужой `account_id`.
6. Без новых внешних зависимостей. Django/Python как в репозитории. Дизайн-система `base_app.html` + `nautilus-ds.css`, `window.NautilusHTTP.fetchJson` — обязательны.
7. `studio.json` (`memory/strategies/studio.json`) остаётся рабочим хранилищем на время миграции; прямой слом существующих сохранённых стратегий недопустим.
8. Новые поля/модели требуют миграции; миграция должна быть обратимой и не терять данные `studio.json`.

---

## 4. Подходы и выбор

| Подход | Суть | Плюс | Минус |
|---|---|---|---|
| A. Косметический | Подписи давности, статусы загрузки, ясные названия, вынос порогов в настройки | 1–2 дня, почти без риска | Противоречия в логике остаются |
| **B. Интеграция (выбран)** | Один источник правды: carry → `CarryEngine`, Studio → арбитр V2 + wf-v1 гейт, Research → фоновые задачи, Arbitrage → персистентный кэш и реалистичная экономика | Убирает главный вред — рассинхрон с реальной торговлей | Больше объём, задевает ядро, нужны тесты и миграция |
| C. Единый workspace | Объединить четыре раздела в общий Research & Signals | Максимальный UX | Самый большой скоуп, ломает привычные закладки |

**Решение пользователя:** B, первым шагом A. Порядок реализации: A → B, проверяемыми срезами, каждый срез зелёными тестами.

---

## 5. Что уже решено (не требует вопросов пользователя)

Ниже — мои решения как проектировщика; они фиксируются здесь, чтобы builder не гадал.

1. **Арбитр в Studio.** `StrategyStudioService.evaluate_live()` делается «чистым»: убираем вызов `SignalArbiter.evaluate` оттуда, поле `arbiter` в ответе оставляем (`null`) для совместимости. Причины: (а) `resolver.py` и так вызывает живой контур, а `terminal_api.py:727` применяет арбитр второй раз с полным контекстом — 현재 двойной арбитраж с обеднённым первым проходом; (б) превью Studio должно получать арбитр один раз, но уже с данными.
2. **Превью Studio.** Новый публичный метод `StrategyStudioService.evaluate_with_arbiter(raw_cfg, pair, account, settings=None)`, который зовёт `evaluate_live`, затем `SignalArbiter.evaluate(signal, account=account, strategy=cfg['id'], fundamental_snapshot=<из FundamentalRegimeService>, influencer_ctx=<из InfluencerContextService>)`. Его использует только `api_studio_run` (`mvp_views.py:960`). В `evaluate_live` арбитр не зовётся никогда.
3. **Walk-forward для Studio.** Добавляется **новый движковый идентификатор `studio_rules`**, а не прокси-стратегия. `BacktestEngine` должен уметь гнать конфиг Studio через те же самые `_precompute_series` / `_score_bar`, что и превью, внутри существующего walk-forward-каркаса (folds, OOS, DSR, `data_fingerprint`, запись `BacktestResult`). `studio_rules` регистрируется везде, где перечислены стратегии: список в `run_walk_forward`/`simulate`, `_default_grid`, `_indicator_cache_key`, warmup/EMA200-логика, `ResearchGate.STRATEGY_BY_MODE['STUDIO_ACTIVE'] → 'studio_rules'`. `params` в `BacktestResult` содержит полный sanitized-конфиг Studio и его `config_hash`. Hard-block `studio_active` в `gate.py:55-59` удаляется; допуск определяется результатом `wf-v1` **и совпадением хэша конфигурации** (см. §9.1).
4. **Хранилище Studio.** Вводится модель `StudioStrategy` в `apps/strategies/models.py` (поле `user` nullable **только для совместимости и миграции, хранилище остаётся глобальным**, `config` JSON, `config_hash`, `is_active`, `builtin`, `version`, `created_at`, `updated_at`). `studio.json` читается как fallback/источник миграции; при первом сохранении выполняется одноразовый импорт в БД. `StrategyStudioService` получает режим «БД + fallback», `resolver.py` продолжает звать тот же сервис — изменения в resolver не требуются, кроме снятия Promise про `builtin` при желании (не делаем).
5. **Фоновые задачи.** Вводится `LabJob` + `LabJobManager` в `apps/strategies/` по образцу `KnowledgeJobManager`, с `kind ∈ {research_wf, carry_scan, arb_scan}`, single-flight по `(kind, account_id, pair_id/params_hash)`, stale-timeout 30 мин, `close_old_connections()`,фоновый thread, JSON-результат и ошибки. Новый API `/api/lab/jobs/` (POST enqueue / GET status). Пользовательские POST `/research/`, `/carry/` и JS арбитража переключаются на него; старые synchronous ветки удаляются, а не оставляются вторым путём.
6. **Carry.** Страница считает через общий сервис `CarryRadarService.rows(account, settings)` → `CarryEngine.analyze_pair(account, pair, capital_pct=<доля из PathConfig>)`, показывает `basis`, `price_age_minutes`, причины отказа и числовой сплит. `save=True` на GET убирается; снимки пишутся только фоновой задачей `carry_scan`. Заголовок `ACTIONABLE` заменяется на «кандидат (проверка execution)» до тех пор, пока движок не подтвердит.
7. **Arbitrage.** Персистентная история сканов в БД (`ArbScan` с `payload` JSON, `created_at`, `quotes_count`), кэш с TTL в БД вместо class attribute. Экономика: комиссия и минимальный порог прибыли в `%` и в `$` — из `SystemGlobalSettings`, явный учёт проскальзывания; Funding APR считается по фактическому `interval_hours` тикера (источник и fallback — см. §9.8), а не хардкодом `×3×365`. Ошибки бирж показываются развёрнуто. Ссылка «Открыть в терминале» ведёт на `/terminal/?account_id=…&symbol=…`.
8. **Research.** История получает колонки `engine_version`, `data_end`, «возраст», `approved_for_live`, а также колонку «реальный исход» из `SignalOutcomeEvaluator` там, где `TradeProposal` связан с парой/стратегией (если данных нет — прочерк, не выдумка). Рейтинг монет показывает дату и предупреждение при возрасте >1 суток. Кнопка запуска становится асинхронной без `confirm()`, с прогресс-баром и ссылкой на `BacktestResult`.
9. **Пороги и подписи (шаг A).** Все числа, которые сейчас захардкожены и подписаны как константы (50/50, 0.14%, 0.10%, 5%, $0.39), либо переносятся в `SystemGlobalSettings`, либо получают явную подпись «ориентир, не порог исполнения». Никаких новых настроек без миграции.

---

## 6. План по слоям (что именно трогать)

### Срез A — «честные подписи» (первый, сам по себе зелёный)
Файлы: `templates/{strategies_studio,carry_radar,arbitrage,research}.html`, точечные правки `apps/execution/views.py`, `apps/execution/mvp_views.py`.

- Добавить везде блок «Данные: <время/дата>» и цветной бейдж устарелости.
- `carry_radar.html`: подписи «кандидат, требует проверки execution», показать сплит и источник порога; убрать иллюзию, что 50/50 редактируется на странице.
- `arbitrage.html`: подпись «ориентировочный нетто без вывода/перевода», детальный список ошибок бирж, timestamp кэша как `as of`.
- `research.html`: в истории — `engine_version`, `data_end`, возраст; предупреждение о дате кросс-секционного рейтинга; явная формулировка причины блокировки LIVE.
- `strategies_studio.html`: переименовать подсказку бэктеста в «быстрая проверка на 500 свечах, не walk-forward/OOS»; уточнить, что ИИ-арбитр в превью работает на данных счёта.
- Никаких изменений в расчётах и/models.

### Срез B1 — Carry: один расчёт с исполнением
- `apps/strategies/services.py` или новый `apps/strategies/carry_radar.py`: `CarryRadarService.rows(account, settings)`.
- `apps/execution/views.py:634-666`: GET не пишет БД; POST `refresh_carry` → `LabJob(kind='carry_scan')`.
- `apps/strategies/models.py`: `LabJob`, миграция.
- Тесты: страница не создаёт `CarrySnapshot` на GET; статус совпадает с `CarryEngine.analyze_pair`; stale/fresh котировки.

### Срез B2 — Studio: арбитр и допуск
- `apps/strategies/studio.py`: убрать арбитр из `evaluate_live`, добавить `evaluate_with_arbiter`, перейти на `StudioStrategy` (БД) с fallback на JSON.
- `apps/execution/mvp_views.py:938-965`: `api_studio_run` зовёт `evaluate_with_arbiter`, возвращает объяснение арбитра.
- `apps/strategies/backtest.py`: `studio_rules` в allowed-списках, `simulate`, `_build_indicators`, `_default_grid`, `_indicator_cache_key`, warmup.
- `apps/strategies/gate.py`: `STUDIO_ACTIVE → studio_rules`, снять hard-block.
- `templates/strategies_studio.html`: кнопка «Прогнать walk-forward для LIVE» → создаёт `LabJob(kind='research_wf', strategy='studio_rules')` и ведёт в `/research/`.
- Тесты: превью получает арбитр с `account/strategy`; resolver не вызывает арбитр дважды; `studio_rules` проходит/не проходит гейт по тем же правилам, что и встроенные; миграция `studio.json` → БД без потерь.

### Срез B3 — Research: фоновые задачи и обратная связь
- `apps/strategies/tasks.py` (новый) или `lab_jobs.py`: `LabJobManager`, execution `research_wf` через `BacktestEngine.run_walk_forward`.
- `apps/execution/views.py:670-767`: POST → enqueue + редирект с `job_id`; GET → опрос статуса, рендер результата.
- `config/urls.py`: `/api/lab/jobs/`.
- `templates/research.html`: прогресс, ссылка на результат, колонки давности/исхода.
- Тесты: absence of double-submit, single-flight, stale job, чужие аккаунты недоступны, PASSED старого движка не открывает LIVE.

### Срез B4 — Arbitrage: персистентность и честная экономика
- `apps/strategies/arbitrage.py`: убрать class-level cache; `scan()` остаётся чистым расчётом; результат сохраняется через `ArbScan`.
- `apps/strategies/models.py`: `ArbScan` + настройки порогов в `SystemGlobalSettings`.
- `apps/execution/mvp_views.py:106-168`: GET читает последний scan из БД; POST → `LabJob(kind='arb_scan')`.
- `templates/arbitrage.html`: статус задачи, история сканов, ссылка в терминал.
- Тесты: кэш живёт между запросами/воркерами, ошибки бирж изолированы, funding APR считается по фактическому интервалу, порог из настроек.

---

## 7. Порядок верификации и определения готового среза

Срез считается готовым, когда:
- `python manage.py test apps.strategies apps.execution` зелёный (или зелёный поднабор + явно перечисленные/flaky);
- `python manage.py makemigrations --check --dry-run` чистый после каждой миграции;
- страница открыта в Orca-браузере под `admin/admin` и ключевые действия воспроизведены вживую;
- по `detect_changes()` из codebase-memory нет незапланированных затронутых символов в `resolver.py`, `terminal_api.py`, `decision/*` без явного упоминания в срезе.

---

## 8. Что остаётся на builder'а

Порядок между срезами и разбиение их на коммиты; конкретные имена полей/настроек и уровни порогов (разумные значения по умолчанию — 0.5% минимальный нетто-профит арбитража, 30 мин stale, 1 сутки давности рейтинга); детали UI-верстки в рамках `nautilus-ds.css`; выбор, выносить ли `LabJobManager` в отдельный модуль или держать в `apps/strategies/tasks.py`. Всё остальное в документе зафиксировано.

---

## 9. Уточнения после builder-check (решения проектировщика)

Builder-рецензент задал 8 вопросов. Все они — о том, как именно построить уже выбранный подход B; отдельного выбора владельца они не требуют. Ответы ниже дополняют, а где нужно заменяют формулировки разделов 5–6.

1. **Привязка результата `studio_rules` к конфигурации.** `ResearchGate.evaluate()` ищет `BacktestResult` только по `(pair, strategy)`. Чтобы один `PASSED` не открывал LIVE для любого изменившегося конфига, вводится `config_hash = sha256` канонического JSON sanitized-конфига Studio. Хэш хранится в `StudioStrategy.config_hash`, в `LabJob.params_hash` и в `BacktestResult.params['config_hash']`. Для `strategy='studio_rules'` гейт дополнительно сравнивает хэш активного конфига с хэшом результата; при несовпадении отказ с причиной «конфигурация изменена после бэктеста». Проверка engine_version, давности и OOS-порогов сохраняется.
2. **Симуляция `studio_rules`.** Один фиксированный конфиг без оптимизации: `grid=[sanitized_cfg]`, `_trials=1`, `_optimize` возвращает тот же конфиг. В `simulate()` отдельная ветка: сигнал берётся из `_score_bar` на закрытой свече `i-1`, вход/стоп/TP — из `_compute_stop_tp`, дальше общая машина состояний (trailing, cooldown, комиссии, funding). Warmup и `min_train_bars` = 220, если включено правило EMA с периодом >= 200, иначе 50. DSR считается по одному проходу: это честно отражает один зафиксированный конфиг, а не поиск по сетке.
3. **Что значит «движок подтвердил» на Carry.** Зелёный статус «готово к исполнению» выставляется только при `CarryEngine.analyze_pair(...).is_actionable == True` **и** `PathConfig.CARRY.is_enabled` **и** `execution_ready` **и** `SystemGlobalSettings.carry_execution_enabled` **и** числе открытых позиций `< carry_max_positions`. В LIVE дополнительно требуется `PathConfig.CARRY.live_ready`. Сейчас `live_ready=False` для carry — зелёного LIVE-статуса на странице не будет до реальных тестов, и это правильно. Во всех остальных случаях статус «кандидат» с перечислением конкретных причин из `carry_reason`.
4. **Откуда `metrics` и `strategy` для арбитра в превью Studio.** Менять `apps/decision/arbiter.py` не требуется: арбитр сам читает `signal['strategy']` и `signal['metrics']['funding_rate_pct']`. `evaluate_with_arbiter` кладёт в сигнал `strategy = cfg['id']` и `metrics = {'funding_rate_pct': <последний funding из DerivativesMetric для пары>}`; затем передаёт `account`, `fundamental_snapshot`, `influencer_ctx`. Если funding-метрики нет, поле равно 0, а в UI явно написано «нет данных funding», а не «арбитр не работает».
5. **`StudioStrategy.user`.** Nullable только для совместимости при миграции: хранилище остаётся глобальным, записи создаются с `user=None`, персональных CRUD и user-specific activation нет. `is_staff` по-прежнему единственный фильтр мутаций.
6. **Связь `TradeProposal` с реальным исходом.** Для строк Studio исход ищется по `signal['strategy'] == config_id`, где `config_id` берётся из `BacktestResult.params['studio_config_id']`; дополнительно принимается алиас `studio_active`. Если совпадений нет — прочерк, а не «0 сделок».
7. **Контракт опроса `LabJob`.** Одна задача = одна пара + один конфиг, не батч. `GET /api/lab/jobs/?job_id=…` возвращает `status/stage/progress_pct/error_text` и `result: {backtest_result_id, status, oos_net_return_pct, deflated_sharpe, …}` — указатель и короткую сводку без `fold_results`. `/research/?job_id=…` продолжает опрос после редиректа и после перезагрузки страницы; без `job_id` берётся последняя задача по паре за 24 часа. Второго синхронного пути запуска не остаётся.
8. **Арбитраж: интервал funding и минимум прибыли.** "ET-profit" означает ожидаемую чистую прибыль в долларах на одну сделку после всех издержек; это отдельный порог в `SystemGlobalSettings`, отличный от процентного `net_spread`. `interval_hours` берётся из данных `load_markets()[sym]['info']` или `fetchFundingRates`, когда биржа его отдаёт; при отсутствии — fallback 8 часов с явной пометкой «interval=8h (по умолчанию)» в `ArbScan`. Без пометки APR не показывается. Поле `interval_hours` добавляется в quote payload `_fetch_exchange_snapshot`.

---

## 10. Ожидаемое утверждение

Пользователь утверждает этот документ целиком. После утверждения вызывается `writing-plans`, затем реализация по срезам A → B1 → B2 → B3 → B4 с проверкой после каждого. До утверждения код не пишется.
