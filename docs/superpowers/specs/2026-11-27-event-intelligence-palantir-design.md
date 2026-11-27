# Архитектурный дизайн: Битемпоральная событийная аналитика (Event Intelligence Graph) и многослойный ИИ-анализ рынка в Nautilus

**Дата:** 2026-11-27  
**Статус:** Draft for Review  
**Целевые подсистемы:** `apps/decision/`, `apps/market_data/`, `apps/execution/`, `apps/core/`, `scripts/fetch_youtube_subs.py`, `templates/knowledge.html`, `templates/signals_desk.html`, `templates/terminal.html`  
**Режим поставки:** 3 последовательные волны (Wave 1 → Wave 2 → Wave 3), каждая со своим планом, TDD и проверкой без регрессий.

---

## 1. Контекст и решаемые проблемы

Текущий контур базы знаний (`/knowledge/`) и арбитража сигналов (`SignalArbiter`) имеет пять системных ограничений:

1. **Блокирующая синхронизация YouTube/RSS в HTTP-запросе.** Нажатие «Все YouTube» в `POST /api/knowledge/sources/` выполняет `sync_youtube_source()` синхронно (до 240 секунд на канал при `timeout=240`), из-за чего интерфейс надолго зависает на статусе «Загрузка субтитров YouTube…», а кнопки `↻` у каналов не отражают реальный прогресс.
2. **Разрыв между загрузкой источников и индексацией RAG.** `api_knowledge_sources()` скачивает RSS (`memory/news/rss_*.json`) и субтитры YouTube (`memory/recent_*/clean_txt/*.txt`), но не вызывает `index_rag_documents()` автоматически (в отличие от `/api/knowledge/fundamentals/`). Новые материалы попадают в `InfluencerContextService` через файловую систему, но не индексируются в `KnowledgeChunk` для гибридного поиска и цитирования до ручного переиндексирования.
3. **Уплощённая агрегация настроений вместо структуры событий.** `InfluencerContextService` считает глобальный лексический баланс по всем документам: повтор 10 перепечаток одной макро-новости в RSS завышает штраф в 10 раз, а бычий ролик по одной монете способен снизить размер позиции по другой через глобальный штраф `penalty += 1`.
4. **Отсутствие исторической прослеживаемости (Год → Месяц → День) и атрибуции последствий.** События GDELT (`GeopoliticalEvent`), макро-серии (`MacroSeriesPoint`), RSS и видео не сведены в единую хронологию, не связаны с графиком цены на момент публикации и не показывают фактическую реакцию рынка (`+4ч`, `+24ч`, `+72ч`, `+7д`, MFE/MAE).
5. **Отсутствие оценки точности источников и структурных расхождений.** Нельзя отличить канал с устойчивой предсказательной способностью (Skill/Lift относительно базовой вероятности роста актива) от источника, отражающего перегретый консенсус толпы на экстремуме фандинга и открытого интереса.

---

## 2. Ключевые архитектурные принципы

1. **Строгая битемпоральность (Bitemporal Truth — защита от lookahead bias):**
   Каждая сущность в событийной системе хранит три независимые временные метки в UTC:
   - `event_time` — время фактического события в мире (когда возможно определить из текста/метаданных, иначе равно `published_at`);
   - `published_at` — **строгая каузальная граница доступности**: момент публикации видео/новости/макро-релиза (учитывает publication lag). Используется во всех расчётах реакции цены, точности источников, `SignalArbiter`, конусов сценариев и режиме «Машина времени (As-Of)»;
   - `ingested_at` — время загрузки и разбора системой Nautilus.
2. **Гибридный экстрактор (Rule Baseline + LLM Extractor) с бесперебойной работой без API-ключей:**
   - Детерминированный парсер (`rules`) работает локально без сети и внешних ключей — гарантирует прохождение headless-тестов и сохранность базового разбора.
   - При настроенном LLM-провайдере (через существующую конфигурацию Советника `NautilusAdvisorService` / `AdvisorCredential` или переменные окружения) запускается структурный LLM-экстрактор (`llm`), валидируемый Pydantic-схемой и проверками заземления тикеров/уровней.
3. **Предвычисление в фоне и быстрые GET-страницы (`<= 250 ms` warm SLA):**
   Тяжёлая загрузка субтитров, LLM-экстракция, кластеризация нарративов, расчёт пост-эффектов (`EventImpact`), точности источников (`SourceCredibility`), матриц каскадов и дивергенций выполняются в фоне (`KnowledgeSyncJob` / `run_scheduler` / management commands) и сохраняются в БД SQLite. HTTP GET страниц `/knowledge/`, `/signals/`, `/` только читают индексированные таблицы.
4. **Единый источник правды без дублирования:**
   Новые модули переиспользуют `_COIN_ALIASES`, `KnowledgeRAGService`, `NautilusAdvisorService`, `MacroAnalogService`, `FundamentalRegimeService`, `SignalOutcomeEvaluator`, `closed_candle_cutoff` и `RuntimeServiceManager`.

---

## 3. Единая модель данных (`apps/decision/models.py`)

### 3.1 Волна 1: Фоновые задачи, события, кластеры, тезисы и рыночные реакции

#### `KnowledgeSyncJob`
Отслеживание асинхронной загрузки и обработки знаний (YouTube, RSS, глубокий бэкфилл, LLM-переразбор).
- `id` (UUIDField PK, editable=False)
- `kind` (`'rss' | 'youtube' | 'youtube_backfill' | 'extract_llm' | 'all'`, db_index)
- `source_id` (`CharField(64)`, пусто для группового запуска)
- `status` (`'QUEUED' | 'RUNNING' | 'DONE' | 'FAILED'`, db_index)
- `stage` (`CharField(64)` — например: `'fetching_rss'`, `'fetching_youtube'`, `'indexing_rag'`, `'extracting_events'`, `'clustering'`, `'scoring_impacts'`, `'done'`)
- `progress_pct` (`PositiveSmallIntegerField`, default=0, `0..100`)
- `processed_items` (`PositiveIntegerField`, default=0)
- `total_items` (`PositiveIntegerField`, default=0)
- `summary_json` (`JSONField`, default=dict — добавленные/обновлённые документы, ошибки по источникам, счётчики событий)
- `error_text` (`TextField`, blank=True)
- `created_by_id` (`IntegerField`, null=True)
- `started_at` (`DateTimeField`, auto_now_add=True)
- `updated_at` (`DateTimeField`, auto_now=True)
- `finished_at` (`DateTimeField`, null=True)

#### `NarrativeCluster`
Дедуплицированный сюжет/нарратив, объединяющий перепечатки и пересказы одной рыночной истории в скользящем окне.
- `cluster_key` (`CharField(80)`, unique=True)
- `canonical_title` (`CharField(300)`)
- `topic` (`CharField(32)`, db_index: `'macro_rates' | 'geopolitics' | 'etf_regulation' | 'exchange_flow' | 'hack_exploit' | 'narrative_hype' | 'technical_call' | 'other'`)
- `primary_asset` (`CharField(16)`, db_index — `'BTC'`, `'ETH'`, ..., `'GLOBAL'`)
- `direction` (`CharField(16)` — `'BULLISH' | 'BEARISH' | 'MIXED' | 'NEUTRAL'`)
- `importance` (`PositiveSmallIntegerField`, default=2, `1..5`)
- `event_count` (`PositiveIntegerField`, default=1)
- `source_count` (`PositiveIntegerField`, default=1)
- `first_seen_at` (`DateTimeField`, db_index)
- `last_seen_at` (`DateTimeField`, db_index)
- `summary` (`TextField`, blank=True)

#### `TimelineEvent`
Нормализованное битемпоральное событие из общих глобальных источников (`youtube`, `rss`, `geo`, `macro`). Частные пользовательские заметки (`note`) и загруженные файлы (`file`) остаются строго в контуре `KnowledgeRAGService` (`KnowledgeChunk`) с изоляцией `rag_per_user` и не попадают в глобальный граф событий и метрики источников.
- `external_key` (`CharField(128)`, unique=True — идемпотентный ключ вида `yt:<video_id>`, `rss:<sha256_url_or_title>`, `geo:<external_id>`, `macro:<series_code>:<obs_date>`)
- `cluster` (`ForeignKey(NarrativeCluster, null=True, on_delete=SET_NULL, related_name='events')`)
- `source_id` (`CharField(64)`, db_index — `'yt_frontman'`, `'rss_coindesk'`, `'gdelt'`, `'fred'`, ...)
- `source_kind` (`CharField(16)`, db_index — `'youtube' | 'rss' | 'geo' | 'macro'`)
- `source_label` (`CharField(120)`)
- `doc_id` (`CharField(255)`, blank=True, db_index — связь с `KnowledgeChunk.doc_id`)
- `url` (`CharField(500)`, blank=True)
- `title` (`CharField(320)`)
- `summary` (`TextField`, blank=True — краткая выжимка фактов на русском)
- `event_time` (`DateTimeField`, null=True, blank=True)
- `published_at` (`DateTimeField`, db_index)
- `date_precision` (`CharField(12)`, default=`'day'` — `'exact' | 'day' | 'approx'`)
- `ingested_at` (`DateTimeField`, auto_now_add=True)
- `content_hash` (`CharField(64)`, db_index)
- `topic` (`CharField(32)`, db_index)
- `sentiment` (`CharField(16)`, db_index — `'BULLISH' | 'BEARISH' | 'NEUTRAL'`)
- `sentiment_score` (`FloatField`, default=0.0 — от `-1.0` до `+1.0`)
- `novelty_score` (`FloatField`, default=1.0 — `1.0` для первоисточника в кластере, `1 / sqrt(rank)` для последующих эхо-публикаций)
- `importance` (`PositiveSmallIntegerField`, default=2, `1..5`)
- `horizon_tag` (`CharField(16)`, default=`'swing'` — `'intraday' | 'swing' | 'macro'`)
- `assets_json` (`JSONField`, default=list — канонические тикеры `['BTC', 'ETH']` или `['GLOBAL']`)
- `extractor_mode` (`CharField(16)`, db_index — `'rules' | 'llm'`)
- `extractor_model` (`CharField(80)`, blank=True)
- `extracted_json` (`JSONField`, default=dict)

Индексы: `(published_at)`, `(source_kind, published_at)`, `(topic, published_at)`, `(cluster, published_at)`.

#### `AssetClaim`
Конкретное утверждение источника по активу внутри `TimelineEvent`.
- `event` (`ForeignKey(TimelineEvent, on_delete=CASCADE, related_name='claims')`)
- `source_id` (`CharField(64)`, db_index)
- `asset` (`CharField(16)`, db_index — `'BTC'`, `'ETH'`, ..., `'GLOBAL'`)
- `stance` (`CharField(16)`, db_index — `'BULLISH' | 'BEARISH' | 'NEUTRAL'`)
- `claim_type` (`CharField(24)` — `'direction_call' | 'target_level' | 'risk_warning' | 'macro_driver' | 'onchain_flow'`)
- `confidence` (`FloatField`, default=0.5 — `0.0..1.0`)
- `entry_zone_usd` (`FloatField`, null=True, blank=True)
- `target_price_usd` (`FloatField`, null=True, blank=True)
- `invalidation_price_usd` (`FloatField`, null=True, blank=True)
- `horizon_hours` (`PositiveIntegerField`, default=72)
- `quote` (`CharField(400)`, blank=True — дословный фрагмент текста)
- `published_at` (`DateTimeField`, db_index)

Индексы: `(asset, published_at)`, `(source_id, asset, published_at)`.

#### `EventImpact`
Предвычисленная фактическая реакция рынка по закрытым свечам строго после `published_at`.
- `event` (`ForeignKey(TimelineEvent, on_delete=CASCADE, related_name='impacts')`)
- `asset` (`CharField(16)`, db_index — конкретный тикер или `'BTC'` как референсный прокси для `'GLOBAL'` макро/гео-событий)
- `is_global_proxy` (`BooleanField`, default=False)
- `candle_timeframe` (`CharField(8)`, default=`'1h'` — `'1h' | '1d'`)
- `entry_price` (`FloatField`, null=True)
- `ret_4h_pct` (`FloatField`, null=True)
- `ret_24h_pct` (`FloatField`, null=True)
- `ret_72h_pct` (`FloatField`, null=True)
- `ret_7d_pct` (`FloatField`, null=True)
- `mfe_72h_pct` (`FloatField`, null=True)
- `mae_72h_pct` (`FloatField`, null=True)
- `regime_at_event` (`CharField(16)`, blank=True — `'RISK_ON' | 'RISK_OFF' | 'NEUTRAL'`)
- `settled_mask` (`PositiveSmallIntegerField`, default=0 — битовая маска закрытых горизонтов, чтобы пересчитывать только созревшие окна `+4h/+24h/+72h/+7d`)
- `computed_at` (`DateTimeField`, auto_now=True)

`unique_together = ('event', 'asset')`.

---

### 3.2 Волна 2: Точность источников, структурные дивергенции и матрица каскадов

#### `SourceCredibility`
Байесовская (сжатая к априорному базовому уровню) оценка точности источника по `AssetClaim` и `EventImpact`.
- `source_id` (`CharField(64)`, db_index)
- `source_label` (`CharField(120)`)
- `asset_scope` (`CharField(16)`, default=`'ALL'` — `'ALL'` или конкретный тикер `'BTC'`, `'ETH'`)
- `regime` (`CharField(16)`, default=`'ALL'` — `'ALL' | 'RISK_ON' | 'RISK_OFF' | 'NEUTRAL'`)
- `horizon_hours` (`PositiveSmallIntegerField`, default=72 — `24 | 72 | 168`)
- `sample_size` (`PositiveIntegerField`, default=0)
- `win_rate_pct` (`FloatField`, default=50.0)
- `base_rate_pct` (`FloatField`, default=50.0 — безусловная доля движений актива в том же направлении за аналогичный период/режим)
- `skill_lift_pp` (`FloatField`, default=0.0 — `win_rate_pct - base_rate_pct` в п.п.)
- `avg_call_return_pct` (`FloatField`, default=0.0 — знаковая доходность по направлению thesis)
- `effective_weight` (`FloatField`, default=1.0 — сглаженный множитель от `0.35` до `1.65`)
- `contrarian_flag` (`BooleanField`, default=False — `True`, если `sample_size >= 12` и `skill_lift_pp <= -12.0`)
- `as_of_cutoff` (`DateTimeField`, null=True — для сохранённых исторических или текущих срезов)
- `updated_at` (`DateTimeField`, auto_now=True)

`unique_together = ('source_id', 'asset_scope', 'regime', 'horizon_hours')`.

#### `DivergenceSnapshot`
Предвычисленное состояние 3-слойного конфликта (`Нарратив ↔ Деривативы ↔ Макро-ликвидность`) по ключевым активам.
- `asset` (`CharField(16)`, db_index)
- `computed_at` (`DateTimeField`, db_index)
- `narrative_score` (`FloatField` — `-1.0..+1.0`, взвешено по `novelty_score` и `SourceCredibility.effective_weight`)
- `derivatives_score` (`FloatField` — `-1.0..+1.0` из перцентиля `FundingHistory` 30d и динамики `OpenInterestHistory` 24h/72h)
- `macro_score` (`FloatField` — `-1.0..+1.0` из `FundamentalRegimeService`)
- `divergence_index` (`FloatField` — `0.0..100.0`, степень расхождения между слоями)
- `pattern_code` (`CharField(40)` — `'ALIGNED_BULL' | 'ALIGNED_BEAR' | 'BULLISH_HYPE_CROWDED_TOP' | 'PANIC_CAPITULATION_DIVERGENCE' | 'MACRO_HEADWIND_ALT_HYPE' | 'NEUTRAL'`)
- `details_json` (`JSONField`, default=dict — активные кластеры, funding перцентиль, OI дельта, пояснение)

#### `CascadeEdge`
Эмпирическая матрица перетока импульса (`Lead-Lag`): от макро/гео-катализаторов к BTC, от BTC к ETH и альтам.
- `leader_key` (`CharField(32)`, db_index — `'MACRO_STRESS'`, `'OIL_SPIKE'`, `'GEO_SHOCK'`, `'BTC'`, `'ETH'`)
- `follower_asset` (`CharField(16)`, db_index — `'BTC'`, `'ETH'`, `'SOL'`, ...)
- `lag_hours` (`PositiveSmallIntegerField` — `4 | 24 | 72`)
- `sample_size` (`PositiveIntegerField`)
- `beta_coef` (`FloatField` — медианный коэффициент передачи движения)
- `hit_rate_pct` (`FloatField` — совпадение направления каскада)
- `median_follower_move_pct` (`FloatField`)
- `window_days` (`PositiveSmallIntegerField`, default=365)
- `updated_at` (`DateTimeField`, auto_now=True)

`unique_together = ('leader_key', 'follower_asset', 'lag_hours')`.

---

## 4. Детальная архитектура Волны 1 (Фон, Глубокий YouTube, Экстрактор и Хронология)

### 4.1 Исправление зависания и асинхронный конвейер `/knowledge/`
1. **`POST /api/knowledge/sources/`** для действий `sync_rss`, `sync_youtube`, `sync_one`, `sync_all`, а также новых `backfill_youtube` и `reextract_llm`:
   - Проверяет `is_staff` (сохраняя текущий контракт `403` для обычных пользователей).
   - **Single-flight защита конкурентных запусков:** если уже активна задача `KnowledgeSyncJob(status__in=('QUEUED', 'RUNNING'))` с тем же `(kind, source_id)` или пересекающимся групповым типом (`all` / `youtube` / `backfill_youtube`), новый дублирующий поток **не запускается**, а эндпоинт возвращает `200 OK` с существующим `{ok: true, reused: true, job_id, job}`, к которому интерфейс бесшовно подключает поллинг прогресса.
   - При отсутствии конфликта создаёт запись `KnowledgeSyncJob(status='QUEUED')`, запускает одиночный фоновый поток с обязательным `django.db.close_old_connections()` в `finally` и возвращает `HTTP 202 Accepted` с `{"ok": true, "reused": false, "job_id": "...", "job": {...}}` за `< 50 ms`.
   - Сохраняется опциональный параметр `sync=true` исключительно для CLI/административных скриптов или явного синхронного вызова в тестах.
2. **Поллинг прогресса `GET /api/knowledge/jobs/?job_id=...` (и без `job_id` — список последних 5 задач):**
   - Возвращает текущий этап (`stage`), процент (`0..100`), `processed_items`, `total_items`, статус каждого источника и итоговый отчёт после завершения (`DONE`/`FAILED`).
3. **Единый хвостовой авто-конвейер (`run_knowledge_post_sync_pipeline`):**
   Общий идемпотентный helper вызывается:
   - по завершении фоновой задачи `KnowledgeSyncJob` (`sync_rss`, `sync_youtube`, `sync_one`, `sync_all`, `backfill_youtube`);
   - в `apps/market_data/management/commands/run_scheduler.py` (`run_full_cycle()`);
   - в `RuntimeServiceManager._run_arbitrage_rss_once()` и `_run_fundamentals_once()` (`apps/core/runtime_manager.py`).
   Конвейер последовательно выполняет:
   1. `index_rag_documents()` (обновление `KnowledgeChunk` + гибридных эмбеддингов);
   2. `EventExtractionService.extract_pending()` (создание `TimelineEvent` и `AssetClaim` для новых RSS/YouTube/GDELT/Macro записей);
   3. `NarrativeClusteringService.cluster_recent()` (группировка в `NarrativeCluster` и пересчёт `novelty_score`);
   4. `EventImpactService.backfill_pending()` (расчёт `+4h/+24h/+72h/+7d` по закрытым свечам);
   5. (в Волне 2+) пересчёт `SourceCredibility`, `DivergenceSnapshot` и плановое обновление `CascadeEdge`.
4. **Контракт `POST /api/knowledge/fundamentals/` (без регрессий):**
   Остаётся синхронным `200 OK` (как проверяют существующие тесты `tests_mvp.py`), но после `FundamentalIngestionService.sync_all()` и `index_rag_documents()` дополнительно запускает лёгкую `rules`-экстракцию новых `GeopoliticalEvent` / `MacroSeriesPoint` в `TimelineEvent` (`< 100 ms`).

### 4.2 Инкрементальный и глубокий бэкфилл YouTube (`scripts/fetch_youtube_subs.py` + `KnowledgeSourcesService`)
1. В `scripts/fetch_youtube_subs.py` при сохранении файла `<date>_[<id>]_<title>.txt` в `clean_txt/` дополнительно записывается компактный мета-файл `<date>_[<id>]_<title>.meta.json` с полями `{video_id, channel, url, title, upload_date, published_at_iso, duration_sec, fetched_at}`.
2. `sync_youtube_source(..., mode='incremental'|'backfill', limit=..., days=...)`:
   - В обычном режиме (`sync_youtube`, `limit=25`, `days=90`) проверяет уже скачанные `video_id` по именам файлов `_[video_id]_` и записям `TimelineEvent(external_key='yt:<video_id>')`: уже разобранные ролики пропускаются без повторного запуска субтитров, экономя время с 4 минут до 5–15 секунд.
   - В режиме **«Глубокий архив (2 года)»** (`backfill_youtube`, параметры по умолчанию `days=730`, `limit=150`, `timeout=900` с построчным чтением stdout/progress в `KnowledgeSyncJob`) выгружает исторические субтитры канала.
3. Точность даты `published_at`: парсер приоритетно берёт точную дату `upload_date` из `.meta.json` или префикса имени файла `YYYYMMDD_[id]_*`. Если дата в имени файла отсутствует (`00000000`), документ помечается `date_precision='approx'` и не искажает графики ложной привязкой к «сегодняшнему дню».

### 4.3 Гибридный экстрактор событий и тезисов (`apps/decision/event_extractor.py`)
1. **Единый адаптер LLM-вызова (`LLMExtractorClient`) и допустимые бэкенды:**
   - **Разрешённые бэкенды:** в фоновой пакетной экстракции используются **только прямые API-провайдеры** (`openai_compat` — включая Ollama/OpenRouter/DeepSeek, `google`, `anthropic`). Агентные CLI (`hermes_cli`, `opencode_cli`) сознательно **исключены** из пакетного разбора недоверенного внешнего контента (RSS/YouTube) по соображениям безопасности, детерминизма JSON и таймаутов.
   - **Политика `quant_local` по умолчанию:** если в `NautilusAdvisorService.get_config(mask_secret=False)` выбран `backend == 'quant_local'`, внешний LLM **не вызывается автоматически** даже при наличии случайных переменных окружения (`GEMINI_API_KEY`/`OPENAI_API_KEY`); система работает в детерминированном режиме `RuleBasedExtractor`.
   - Активация LLM происходит строго когда:
     1) в `NautilusAdvisorService` выбран `backend in ('openai_compat', 'google', 'anthropic')` и задан ключ (через `AdvisorCredential` или env) / локальный `base_url` (для Ollama), ИЛИ
     2) задана явная переменная `NAUTILUS_LLM_EXTRACTOR_BACKEND` (`google | openai_compat | anthropic`), ИЛИ
     3) staff-пользователь явно запускает `action='reextract_llm'` с настроенным API-провайдером.
   - При ошибке API, таймауте или отсутствии ключа экстрактор без сбоя переключается на `RuleBasedExtractor`.
   - Входной текст нормируется до `6 000` символов (начало + середина + все абзацы, содержащие тикеры из `_COIN_ALIASES` или числовые уровни).
   - Ответ модели парсится в строгую Pydantic-схему `ExtractedEventPayload`:
     - `topic` (из фиксированного enum), `sentiment` (`BULLISH | BEARISH | NEUTRAL`), `sentiment_score` (`-1..+1`), `importance` (`1..5`), `horizon_tag` (`intraday | swing | macro`), `event_date_mentioned` (`YYYY-MM-DD` или `null`), `summary_ru` (1–3 предложения без воды),
     - `claims`: массив объектов `{asset, stance, claim_type, target_price_usd, invalidation_price_usd, horizon_hours, confidence, quote}`.
2. **Защита от галлюцинаций и повторной тарификации:**
   - **Ticker Grounding:** тикер в `claim.asset` принимается только если входит в активный пул `TradingPair.base_asset`, `_COIN_ALIASES` или `'GLOBAL'` (и упоминается в тексте/заголовке либо является `'BTC'`/`'ETH'`/`'GLOBAL'` для макро-роликов).
   - **Price Sanity Guard:** если указан `target_price_usd` или `invalidation_price_usd`, проверяется его адекватность относительно ближайшей свечи по активу (если цена отличается более чем в 10 раз или меньше 0.1x, уровень сбрасывается в `null` с пометкой в `raw_json.warnings`, а направление `stance` сохраняется).
   - **Идемпотентность по `content_hash`:** неизменившийся документ с тем же `extractor_mode` повторно не парсится. При появлении API-ключа позже, пользователь может запустить фоновую задачу `reextract_llm` (`batch_size=30` за запуск, ограничение rate-limit и экспоненциальный backoff при HTTP 429).
3. **Rule-Based Extractor (гарантированный базовый слой):**
   - Расширяет текущую логику `InfluencerContextService` разбиением текста на предложения, сопоставлением каждого упоминания актива из `_COIN_ALIASES` с локальным контекстом (`+/- 2` предложения) и ценовыми паттернами (`цель/тейк/сопротивление/поддержка/стоп/ликвидность`), чтобы даже без LLM YouTube-ролики генерировали по-активные `AssetClaim` (включая `BTC`, `ETH`, `SOL`, `TON` в одном видео по отдельности, а не общим котлом!).
   - Дополнительно импортирует в `TimelineEvent` существующие и новые записи `GeopoliticalEvent` (`importance = severity`) и значимые сдвиги `MacroSeriesPoint` (пороги VIX/DXY/WTI/10Y/Fed).

### 4.4 Дедупликация историй (`NarrativeCluster`) и матрица последствий (`EventImpact`)
1. **Алгоритм кластеризации:**
   - Для каждого нового `TimelineEvent` ищутся кластеры с таким же `topic` и пересекающимся множеством активов (`primary_asset == ev.primary_asset` или пересечение `assets_json`) в окне `[published_at - 36h, published_at + 12h]`.
   - Если коэффициент сходства Жаккара по лемматизированным токенам заголовка/тезиса `>= 0.38` или совпадает внешний URL/идентификатор макро-серии за тот же день, событие присоединяется к кластеру.
   - `novelty_score = 1.0 / math.sqrt(cluster.event_count)` — первое сообщение получает вес `1.0`, пятая перепечатка этой же новости в СМИ — `0.45`, десятая — `0.32`.
2. **`EventImpactService` (Zero-Lookahead Candle Lookup):**
   - Для каждого события с `published_at` (и `date_precision != 'approx'`, либо для `approx` только дневной горизонт `+7d` без интрадея) определяется цена входа: закрытие **последней полностью закрытой свечи** `timestamp <= published_at - bar_duration` (используя `1h` при наличии в истории, иначе `1d` для глубоких 5-летних событий).
   - Горизонты: `+4h` (`ret_4h_pct`), `+24h` (`ret_24h_pct`), `+72h` (`ret_72h_pct`), `+7d` (`ret_7d_pct`), а также `mfe_72h_pct` и `mae_72h_pct` по максимумам/минимумам свечей строго в интервале `(published_at, published_at + 72h]`.
   - Если горизонт ещё не закрылся на текущий момент `now`, поле остаётся `None`, а `settled_mask` запоминает, какие горизонты предстоит дозаполнить на следующих циклах `run_scheduler`.

### 4.5 Хронология (Год → Месяц → День) и интерактивный график событий на `/knowledge/`
1. **Новый API `GET /api/knowledge/timeline/`:**
   - Параметры: `granularity=year|month|day`, `year`, `month`, `day`, `asset`, `source_id`, `topic`, `sentiment`, `as_of` (подготовка под Волну 3), `limit`.
   - Возвращает:
     - `buckets`: агрегированные карточки по годам / месяцам / дням (`event_count`, `cluster_count`, преобладающая тема, баланс настроений, медиана `BTC +7d` / выбранного актива);
     - `clusters`: список кластеров и вложенных `events` + `claims` + `impacts` (`+4h`, `+24h`, `+72h`, `+7d`, MFE/MAE);
     - `chart_series`: серия цен закрытия (`1d` для года/месяца, `4h`/`1h` для дня) + массив `markers` (привязанных строго к `published_at`, с цветом по направлению и размером по `importance`).
2. **Обновление интерфейса `templates/knowledge.html`:**
   - В левой колонке добавляется вкладка **«Хронология (Год/Месяц/День)»**: навигатор `Все годы → 2026 → Ноябрь → 27.11`, фильтры по активу/источнику/теме, интерактивный график с маркерами событий (клик по маркеру подсвечивает карточку кластера ниже) и кнопка «Похожие кластеры в прошлом» (поиск по `topic` + `sentiment` в БД с выводом исторической реакции).
   - Правая панель «Источники»: асинхронный поллинг `GET /api/knowledge/jobs/?job_id=...`, живые спиннеры у конкретного обновляемого канала, отображение этапа (`Загрузка субтитров → Индексация RAG → Экстракция событий → Расчёт реакции рынка`), отдельная кнопка **«Глубокий архив YouTube (2 года)»** и статус активного экстрактора (`Rule` / `LLM: <model>`).

---

## 5. Детальная архитектура Волны 2 (Точность источников, Дивергенции, Каскады)

### 5.1 Движок точности источников (`apps/decision/credibility.py`)
Для каждого `source_id` и режима (`ALL`, `RISK_ON`, `RISK_OFF`, `NEUTRAL`) рассчитываются метрики по всем разрешённым `AssetClaim` (с `stance in ('BULLISH', 'BEARISH')`, включая макро/гео-тезисы `asset='GLOBAL'` через `EventImpact(asset='BTC', is_global_proxy=True)`) и закрытым `EventImpact` на горизонтах `24h`, `72h`, `168h`:
1. **Безусловный базовый уровень (`base_rate_pct`):** процент закрытых свечных окон по тому же активу и в том же макро-режиме (за скользящее окно 365 дней до `as_of`), когда рынок двигался в сторону `stance`. Не позволяет «быку на бычьем рынке» казаться оракулом только за счёт бета-роста BTC.
2. **Избыточная точность (`skill_lift_pp = win_rate_pct - base_rate_pct`) и Байесовское сглаживание:**
   $$w_{raw} = 1.0 + \frac{n}{n + 15} \cdot \frac{\text{skill\_lift\_pp}}{25.0}$$
   где `15` — сила априорного сжатия (`prior strength`). Результат ограничивается интервалом `[0.35, 1.65]`. При `sample_size < 5` вес жёстко фиксирован на `1.0` (`INSUFFICIENT_SAMPLE`).
3. **Порядок выбора веса (`resolve_claim_weight(source_id, asset, regime, horizon_hours)`):**
   1. `(source_id, asset, regime, horizon_hours)` при `sample_size >= 5`;
   2. `(source_id, 'ALL', regime, horizon_hours)` при `sample_size >= 5`;
   3. `(source_id, asset, 'ALL', 72)` при `sample_size >= 5`;
   4. `(source_id, 'ALL', 'ALL', 72)` при `sample_size >= 5`;
   5. Априор по умолчанию: `effective_weight = 1.0`, `contrarian_flag = False`.
4. **Полярность веса и Contrarian-детектор (`CROWD_FADE`):**
   Если `sample_size >= 12` и `skill_lift_pp <= -12.0`, устанавливается `contrarian_flag = True`. Вес `effective_weight` в агрегате `narrative_score` остаётся положительным (`0.35..0.52`, чтобы слабый источник просто затухал и не перетягивал консенсус); отдельно рассчитывается `contrarian_pressure` (доля активных кластеров от `CROWD_FADE`-источников в том же направлении). В `DivergenceSnapshot` высокий `contrarian_pressure` в паре с перегретым фандингом триггерит `BULLISH_HYPE_CROWDED_TOP`, который в `SignalArbiter V2` даёт защитный сигнал контр-тренда (`REDUCE_50`).

### 5.2 Трёхслойный индекс расхождений (`apps/decision/divergence.py`)
Пересчитывается планировщиком и после обновлений знаний в `DivergenceSnapshot`:
- **Слой 1 (Narrative Score `N ∈ [-1, +1]`):** сумма по `NarrativeCluster` за последние `72h` по активу + `GLOBAL`:
  $$N = \frac{\sum c.\text{sentiment\_score} \cdot c.\text{novelty} \cdot w_{\text{source}} \cdot e^{-\Delta t / 36h}}{\sum \dots}$$
- **Слой 2 (Derivatives Crowding `D ∈ [-1, +1]`):** перцентиль `FundingHistory` за 30 дней + знак `oi_change_24h_pct` относительно изменения цены за 24ч (экстремально положительный фандинг + рост OI на локальном пике → `+0.8..+1.0` как мера перекупленности лонгов).
- **Слой 3 (Macro Liquidity `M ∈ [-1, +1]`):** инвертированный нормализованный `stress_score` и импульс `DXY/US10Y/Oil` из `FundamentalRegimeService`.
- **Классификация структурных конфликтов:**
  - `BULLISH_HYPE_CROWDED_TOP`: `N >= +0.45`, фандинг > 80-го перцентиля (`D >= +0.50`), при этом `M <= -0.15` или присутствуют `CROWD_FADE`-источники → предупреждение о «длинном перегреве против ликвидности».
  - `PANIC_CAPITULATION_DIVERGENCE`: `N <= -0.45`, фандинг отрицательный (`D <= -0.45`), отсутствие ухудшения фундаментального тренда → возможная капитуляция толпы.
  - `MACRO_CRYPTO_CONFLUENCE`: все три слоя согласованы (`min(|N|, |D_trend|, |M|) >= 0.30` одного знака).

### 5.3 Кросс-рыночная матрица каскадов Lead-Lag (`apps/decision/cascade.py`)
Использует исторические `MacroSeriesPoint`, `GeopoliticalEvent` (`severity >= 4`) и закрытые `1h`/`1d` свечи в `db.sqlite3`:
- Измеряет условную реакцию ведомых активов (`BTC`, `ETH`, топ альты из пула `TradingPair`) через `+4h`, `+24h`, `+72h` после шоков `MACRO_STRESS` (скачок VIX/DXY), `OIL_SPIKE`, `GEO_SHOCK`, а также после импульсных движений `BTC >= ±3%` за 24ч и `ETH`.
- Вычисляет `beta_coef`, `hit_rate_pct` и `median_follower_move_pct`, сохраняет в `CascadeEdge` и отдаёт на `/knowledge/` в подвкладку «Дивергенции и Каскады» и `GET /api/knowledge/intelligence/`.

---

## 6. Детальная архитектура Волны 3 (Умный Арбитр, Сценарные конусы и Машина времени As-Of)

### 6.1 Контекстный `SignalArbiter V2` (`apps/decision/arbiter.py`) и обратная связь `TradeProposal`
1. **Атрибуция макро-режима на `TradeProposal` (`apps/execution/models.py`):**
   К модели `TradeProposal` добавляется индексированное поле `macro_regime = CharField(max_length=16, blank=True, default='', db_index=True)` (миграция `execution.0009`). При создании новых предложений в `tasks.py` оно заполняется текущим режимом из `FundamentalRegimeService`, а для уже существующих оценённых заявок однократно заполняется миграцией/командой бэкфилла через `FundamentalRegimeService.get_snapshot(as_of=proposal.created_at)` (без пересчёта на лету при каждом арбитраже).
2. **Сигнатура и скоуп `SignalArbiter.evaluate(...)`:**
   Метод сохраняет обратную совместимость (`evaluate(signal, influencer_ctx=None, rag_limit=3, fundamental_snapshot=None, account=None, account_id=None)`):
   - **Без-БД режим (unit-тесты `SimpleTestCase`):** если `account`/`account_id` не переданы и переданы предсобранные `influencer_ctx` / `fundamental_snapshot`, статистический запрос к `TradeProposal` пропускается (`strategy_fit = None`) — существующие тесты работают без БД.
   - **Рабочий режим (`tasks.py`, `advisor.py`, `terminal_api.py` передают `account`):** `SignalOutcomeEvaluator` агрегируется строго в границах активного `account` (`TradeProposal.objects.filter(account=account, macro_regime=...)`) по текущей стратегии и режиму (`RISK_ON / RISK_OFF / NEUTRAL`).
3. **Asset-Scoped & Credibility-Weighted расчёт и потолок эскалации `VETO`:**
   - Берутся только `NarrativeCluster` / `AssetClaim` для целевого `pair.base_asset` (вес `1.0`) и `'GLOBAL'` макро-событий (вес `0.6`), взвешенные на `novelty_score` и `resolve_claim_weight(...)`. Шум по посторонним альтам изолируется.
   - Учитываются `DivergenceSnapshot` (`BULLISH_HYPE_CROWDED_TOP` при `LONG`, `PANIC_CAPITULATION_DIVERGENCE` при `SHORT`) и `strategy_fit` (`sample_size >= 10`, `avg_r < -0.15` или `win_rate < 35%`).
   - **Потолок штрафа от новых слоёв:** суммарный штраф от дивергенции и слабой статистики стратегии (`strategy_fit`) ограничен **максимум `+1` пунктом штрафа** (`REDUCE_50`, `0.5x`) — сами по себе эти слои никогда не ставят жёсткий `VETO (0.0x)`. Достичь `VETO (penalty >= 3)` возможно только при суммировании с существующими жёсткими макро- или фандинг-гейтами (`RISK_OFF + LONG` / экстремальный фандинг).

### 6.2 Многофакторный сценарный конус (`macro_forecast_cone`) без конфликта с `patterns.py`
1. **Чёткое разграничение с существующим конусом свечных форм (`apps/market_data/patterns.py`):**
   - Существующая функция `patterns.compute_forecast_cone()` сохраняет владение полем `compute_chart_payload()['forecast_cone']` (чистое cosine-сходство формы последних 12 свечей + UI-отрисовка `_renderForecastCone` в `static/js/terminal/chart.js`).
   - Расширение `MacroAnalogService` (Волна 3) добавляет параллельный метод `build_scenario_cone(..., multi_factor=True)` с фильтрацией по `(macro_regime, oil_shock, narrative_topic, funding_bucket)` (с каскадным ослаблением условий при `sample_size < min_n`).
2. **Контракт и отображение:**
   - `build_scenario_cone()` отдаёт как процентные квантили по горизонтам `(1, 3, 7, 14)` дней (для `/knowledge/` и `/signals/`), так и проекцию в USD-ценах `{time, horizon_h, p10, p25, p50, p75, p90}` от текущей цены закрытия под **отдельным ключом `macro_forecast_cone`** в `compute_chart_payload()` и контексте `NautilusAdvisorService`.
   - На графике `/terminal/` переключатель позволяет независимо включать «Конус формы 5Y» и «Макро+Нарратив конус».

### 6.3 Битемпоральный режим «Машина времени (As-Of)» в рамках SLA `<= 250 ms`
- В API `GET /api/knowledge/timeline/`, `GET /api/knowledge/intelligence/` и `MacroAnalogService` поддерживается query-параметр `as_of=YYYY-MM-DD[THH:MM:SSZ]`:
  - фильтрация всех `TimelineEvent`, `NarrativeCluster`, `AssetClaim` и `KnowledgeChunk` выполняется строго по `published_at <= as_of`;
  - в `EventImpact` скрываются любые горизонты, момент закрытия которых `published_at + horizon > as_of` (исключается утечка будущего результата);
  - **Историческая точность `SourceCredibility` в режиме `as_of`:** в БД хранится только живой срез (`unique_together = ('source_id', 'asset_scope', 'regime', 'horizon_hours')`), чтобы не перезаписывать продовые веса. Для исторического запроса `as_of` точность источников считается быстрым SQL-агрегатом на лету по `AssetClaim` + `EventImpact`, завершившимся строго до `as_of` (`< 50 ms` по индексам);
  - **Ограничение для `CascadeEdge` при `as_of`:** динамический пересчёт годовых каскадов по `1h` свечам на GET нарушил бы SLA `250 ms`, поэтому при переданном историческом `as_of` таблица `CascadeEdge` (отражающая текущий живой 365-дневный срез) не подмешивается в ответ (`cascade_mode = 'unavailable_historical'`, `cascade_edges: []`) с явным пояснением в интерфейсе.

---

## 7. Надёжность, производительность, безопасность и совместимость

1. **Производительность и SLA страниц:**
   - Ни один синхронный HTTP `GET` (`/knowledge/`, `/signals/`, `/`, `/api/knowledge/timeline/`) не вызывает LLM, сеть или сканирование сотен файлов на диске.
   - При наличии `5 000+` событий API `/api/knowledge/timeline/` использует пагинацию и агрегацию на уровне SQL (`TruncYear`, `TruncMonth`, `TruncDay` / индексированный `published_at`).
2. **Безопасность и приватность:**
   - Ручное добавление RSS/YouTube URL в `KnowledgeSourcesService` продолжает проходить проверку `_is_safe_public_http_url()` (SSRF-защита от `localhost` и приватных IP).
   - Запуск фоновых задач (`sync_*`, `backfill_youtube`, `reextract_llm`) и управление расписанием доступны строго `is_staff` (non-staff получает `403`).
   - Внешние API-ключи LLM читаются только на сервере через `AdvisorCredential` / env, никогда не попадают в HTML/JSON-ответы или тексты ошибок.
3. **Совместимость с существующими тестами и безключевыми окружениями:**
   - В тестовых и локальных средах без API-ключей система работает в режиме `rules`, не делает внешних LLM-запросов и сохраняет контракт всех существующих эндпоинтов (`/api/knowledge/sources/`, `/api/knowledge/fundamentals/`, `/api/knowledge/search/`, `SignalArbiter.evaluate()`).

---

## 8. План поэтапной проверки (Verification Gate)

- **Волна 1:** юнит- и интеграционные тесты на неблокирующий `KnowledgeSyncJob` (`202` + поллинг), автозапуск `index_rag_documents()` после sync, парсинг `meta.json` и `upload_date`, Pydantic-схемы и guard-проверки `LLMExtractorClient` (на моках) + `RuleBasedExtractor`, `NarrativeCluster` novelty decay, zero-lookahead `EventImpact`, SQL-агрегацию `/api/knowledge/timeline/` и отсутствие регрессий полного прогона `manage.py test`.
- **Волна 2:** тесты на базовую ставку и байесовское сжатие `SourceCredibility` (включая `CROWD_FADE`), 3-слойные конфликты `DivergenceSnapshot` и матрицу `CascadeEdge` без lookahead.
- **Волна 3:** тесты на изоляцию активов в `SignalArbiter V2`, влияние `SignalOutcomeEvaluator`, квантильный `forecast_cone` и строгую непроницаемость среза `as_of` (проверка, что будущие события и будущие исходы `EventImpact` невидимы при `as_of < T+horizon`).
