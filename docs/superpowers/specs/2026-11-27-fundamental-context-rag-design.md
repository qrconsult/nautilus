# Дизайн: Фундаментальный и геополитический слой + Гибридный векторный RAG для Nautilus

**Дата:** 2026-11-27  
**Статус:** Готов к финальному согласованию (прошёл builder-check)  
**Выбранный подход:** Подход 1 (Встроенный SQLite + Гибридный RAG) с архитектурной точкой масштабирования в Подход 2 (Postgres+pgvector / Qdrant)  
**Объём реализации:** Единый поэтапный план — сначала полная сдача и проверка Этапа 1, затем Этап 2 (`MacroAnalogService`) в рамках этого же плана.

---

## 1. Назначение и мотивация

Сейчас Nautilus принимает решения и формирует контекст для ИИ-ассистента преимущественно на базе технических данных (свечи OHLCV, индикаторы, графические фигуры, funding/OI) и простого текстового поиска по крипто-RSS и транскриптам YouTube (`apps/decision/rag.py`, `apps/decision/sources.py`).

**Зачем это нужно:** добавить в систему фундаментальный и геополитический контекст (нефть, макроэкономика, вооружённые конфликты, санкции, макро-новости), чтобы:
1. **В реальном времени** понимать текущий рыночный режим (`RISK_ON / NEUTRAL / RISK_OFF`), причины движений и автоматически корректировать размер риска в `SignalArbiter`.
2. **В историческом разрезе** находить похожие макро- и нефтяные/геополитические эпизоды в прошлом и считать фактическую реакцию BTC/ETH по локальным свечам `Candle` на горизонтах 3–14 дней (без заглядывания в будущее).
3. **Улучшить RAG-поиск** за счёт эмбеддингов, чтобы русскоязычные запросы находили англоязычные макро- и геополитические материалы по смыслу, а не только по точному совпадению слов.

---

## 2. Цели, не-цели и анти-цели

### Цели
- Единая схема хранения временных рядов (макро, нефть, крипто-ликвидность) и структурированных геополитических событий в БД Django, пригодная сразу для живого режима (Этап 1) и исторических аналогов (Этап 2).
- Гибридный поиск в `KnowledgeRAGService` (keyword/phrase + векторный cosine-поиск через Reciprocal Rank Fusion) с обязательной фильтрацией по дате (`as_of`) и сменным бэкендом хранения векторов.
- Детерминированный расчёт рыночного режима (`FundamentalRegimeService`), встроенный в `NautilusAdvisorService`, `SignalArbiter` и `scripts/nautilus_mcp.py`.
- Расчёт исторических аналогов (`MacroAnalogService`) поверх локальной таблицы `Candle` с метриками win-rate, median return, MFE, MAE на горизонтах 3d / 7d / 14d.

### Не-цели (вне рамок данного проекта)
- Высокочастотный (тиковый/секундный) парсинг новостей для скальпинга.
- Полная замена существующей архитектуры `StrategyStudioService` или автоматическая торговля исключительно по новостям.
- Развёртывание тяжёлого ML-стека (`torch`, `transformers`) внутри основного Python-окружения Nautilus.
- Обязательное поднятие Qdrant/pgvector на первом этапе (остаётся точкой масштабирования).

### Анти-цели (что считается провалом, даже если код работает)
- **Look-ahead bias (заглядывание в будущее):** использование даты наблюдения вместо даты фактической публикации (`published_at`) или подтягивание будущих документов RAG при историческом анализе.
- **Ложная блокировка торговли из-за шума:** поток шумных заголовков GDELT не должен постоянно переводить `SignalArbiter` в `VETO` и парализовать систему.
- **Поломка автономного/безключевого режима:** если API-ключи (FRED, OpenAI/Gemini, ACLED) не заданы или сеть недоступна, терминал, `SignalArbiter`, `Advisor` и keyword-RAG обязаны продолжать работать без падений.

---

## 3. Ограничения и контекст существующей системы

- **Стек:** Django 5.1, SQLite (по умолчанию) или PostgreSQL (`DB_ENGINE=postgres` уже поддерживается в `config/settings.py`), без тяжёлых ML-зависимостей (`pyproject.toml` уже содержит `openai`, `google-genai`, `anthropic`, `requests`, `psycopg`).
- **Существующие точки интеграции:**
  - `apps/market_data/models.py` — хранит `Candle`, `DerivativesMetric`, `FundingHistory`, `OpenInterestHistory`.
  - `apps/decision/rag.py` (`KnowledgeRAGService`) — текущий zero-dependency keyword-поиск по `memory/`.
  - `apps/decision/sources.py` (`KnowledgeSourcesService`) — управление RSS и YouTube источниками.
  - `apps/decision/arbiter.py` (`SignalArbiter`) — детерминированный риск-арбитр (`APPROVE 1.0x` / `REDUCE_50 0.5x` / `VETO 0.0x`).
  - `apps/decision/advisor.py` (`NautilusAdvisorService._build_market_context`) — сборка контекста для ИИ-советника.
  - `apps/decision/historical_stats.py` (`HistoricalStatsService`) — эмпирические базовые ставки по `Candle` с защитой `closed_candle_cutoff`.
  - `apps/core/runtime_manager.py` (`RuntimeServiceManager`) — фоновые циклы обновления.
  - `scripts/nautilus_mcp.py` — stdio JSON-RPC 2.0 MCP-сервер (7 текущих инструментов).

---

## 4. Рассмотренные подходы

| Подход | Суть | Компромиссы | Решение |
|---|---|---|---|
| **1. Встроенный SQLite + Гибридный RAG** | Временные ряды и события в Django ORM (SQLite/Postgres), векторы в таблице `KnowledgeChunk` через абстрактный `VectorStoreBackend`, гибридный поиск поверх `rag.py`. | Ноль новых Docker-сервисов, быстрый старт, простая отладка. Потолок SQLite-векторов — ~50–100k чанков. | **Выбран пользователем** с закладкой перехода на Подход 2. |
| **2. Выделенный векторный стек (Postgres+pgvector / Qdrant)** | Отдельный векторный сервис в Docker с самого начала. | Масштабируется на миллионы новостей, но усложняет локальный запуск и разработку на старте. | **Целевой путь масштабирования** через замену `VectorStoreBackend`. |
| **3. Внешние MCP-серверы без своей БД** | Ассистент ходит в FRED/новости на лету во время диалога. | Не работает для детерминированного `SignalArbiter`, нет исторических аналогов по `Candle`, нет контроля look-ahead. | Отклонён. |

---

## 5. Детальная архитектура

> *Примечание по разделению решений:* выбор Подхода 1 с масштабированием в Подход 2 и поэтапная реализация в единой схеме — **решение пользователя**. Конкретные имена моделей, провайдеры эмбеддингов, формулы расчёта режима и состав MCP-инструментов ниже — **архитектурные решения разработчика**, которые можно скорректировать при согласовании.

### 5.1. Источники данных и пайплайн сбора

Разделяем сбор на 3 независимых коннектора (каждый идемпотентен, устойчив к таймаутам и отсутствию ключей):

1. **Макроэкономика и нефть (числовые ряды):**
   - **FRED API** (требуется бесплатный ключ `FRED_API_KEY` в `.env`, опционально прямой CSV-fallback по публичным ссылкам FRED `fredgraph.csv` без ключа для базовых серий):
     - `DCOILWTICO` (WTI Crude Oil, дневной)
     - `DCOILBRENTEU` (Brent Crude Oil, дневной)
     - `DTWEXBGS` (Trade Weighted USD Index / прокси DXY, дневной)
     - `DGS10` (US 10Y Treasury Yield, дневной)
     - `FEDFUNDS` (Effective Federal Funds Rate, месячный)
     - `VIXCLS` (CBOE VIX, дневной)
     - `CPIAUCSL` (US CPI, месячный — с учётом лага публикации)
   - **DefiLlama Stablecoins API** (без ключа): суммарная капитализация стейблкоинов (`STABLECOIN_MCAP_USD`, дневной).
   - **Alternative.me Fear & Greed API** (без ключа): индекс страха и жадности (`CRYPTO_FNG`, дневной).

2. **Геополитика и события (исторический индекс + живые события):**
   - **Caldara–Iacoviello Daily GPR Index** (без API-ключа, прямой публичный файл/CSV, история с 1985 года): ежедневный академический индекс геополитического риска (`GPR_INDEX`, `GPR_THREATS`, `GPR_ACTS`) кладётся в `MacroSeriesPoint`. Закрывает 5-летний исторический бэкфилл (`--backfill-days 1825`) для Этапа 2 без зависимости от окна хранения GDELT.
   - **GDELT DOC 2.0 API** (без ключа, окно ~90 дней + постоянное накопление в локальной БД): регулярная выборка строго по курируемым темам (`oil OR brent OR hormuz OR opec`, `war OR airstrike OR escalation OR sanctions`, `federal reserve OR fomc OR tariff`) с агрегацией в событийные записи (дедупликация по URL/заголовку, тональность `tone`, регион, `severity` 1–5).
   - **ACLED API** (опциональный коннектор, включается при наличии `ACLED_API_KEY` + `ACLED_EMAIL`): агрегированные события вооружённых конфликтов и протестов (регион, тип, `fatalities`, `severity`). Пока ключ не задан — коннектор пропускается без ошибки.

3. **Новости и нарративы (тексты для RAG):**
   - Расширение `DEFAULT_SOURCES` в `apps/decision/sources.py` макро- и энергетическими RSS-лентами (EIA Today in Energy, OilPrice, Reuters/Investing/Macro RSS — с тем же SSRF-фильтром `_is_safe_public_http_url`).
   - Автоматическая генерация коротких текстовых сводок дневных макро-шоков и геополитических событий, чтобы они также индексировались в RAG.

### 5.2. Модель данных (единая схема для Этапа 1 и Этапа 2)

Новые модели размещаются в существующих приложениях без создания лишнего Django-app:

#### В `apps/market_data/models.py` (временные ряды и события)
1. **`MacroSeriesPoint`**
   - `series_code` (`CharField`, indexed, напр. `DCOILWTICO`, `DCOILBRENTEU`, `DTWEXBGS`, `DGS10`, `VIXCLS`, `FEDFUNDS`, `CPIAUCSL`, `STABLECOIN_MCAP_USD`, `CRYPTO_FNG`, `GPR_INDEX`)
   - `source` (`CharField`: `fred`, `defillama`, `alternative_me`, `gpr`)
   - `observation_date` (`DateField`, indexed) — дата, к которой относится значение
   - `published_at` (`DateTimeField`, indexed) — дата/время, когда значение реально стало известно рынку (защита от look-ahead; для дневных рыночных серий = закрытие торгового дня, для месячных макро вроде CPI = реальная дата релиза или консервативный лаг +15 дней при исторической загрузке без vintage)
   - `value` (`DecimalField(max_digits=20, decimal_places=6)`)
   - `unique_together = ('series_code', 'observation_date')`

2. **`GeopoliticalEvent`**
   - `external_id` (`CharField`, unique) — детерминированный хэш источника + URL/ID для идемпотентности
   - `source` (`CharField`: `gdelt`, `acled`, `rss`, `manual`)
   - `event_date` (`DateField`, indexed)
   - `published_at` (`DateTimeField`, indexed)
   - `region` (`CharField`: `middle_east`, `europe`, `asia`, `us`, `global`)
   - `topic` (`CharField`: `oil_energy`, `armed_conflict`, `sanctions_trade`, `central_banks`, `other`)
   - `title` (`CharField(max_length=300)`)
   - `summary` (`TextField`)
   - `severity` (`PositiveSmallIntegerField`, 1..5)
   - `tone` (`FloatField`, null=True) — тональность (из GDELT или эвристики)
   - `fatalities` (`PositiveIntegerField`, null=True) — для ACLED
   - `url` (`URLField(max_length=500, blank=True)`)

#### В `apps/decision/models.py` (гибридный векторный индекс)
3. **`KnowledgeChunk`**
   - `doc_id` (`CharField`, indexed) — ссылка на исходный документ (`note:...`, `news:...`, `file:...`, `geo:...`, `macro_digest:...`)
   - `chunk_index` (`PositiveSmallIntegerField`)
   - `source` (`CharField`, indexed)
   - `category` (`CharField`, indexed: `macro`, `geopolitics`, `oil`, `news`, `influencer`, `thesis`)
   - `title` (`CharField(max_length=300)`)
   - `text` (`TextField`)
   - `url` (`CharField(max_length=500, blank=True)`)
   - `published_at` (`DateTimeField`, null=True, indexed) — для time-aware фильтра `as_of`
   - `user_id` (`IntegerField`, null=True, indexed) — сохранение совместимости с `rag_per_user`
   - `content_hash` (`CharField(max_length=64)`, indexed) — пересчёт эмбеддинга только при изменении текста
   - `embedding_model` (`CharField(max_length=80, blank=True)`)
   - `embedding_dim` (`PositiveSmallIntegerField`, default=0)
   - `embedding_blob` (`BinaryField`, null=True) — упакованный `float32` (`array('f')`)
   - `unique_together = ('doc_id', 'chunk_index')`

### 5.3. Гибридный векторный RAG и точка масштабирования (Подход 1 → Подход 2)

Для безболезненного перехода с SQLite на `pgvector` / `Qdrant` вводим два узких интерфейса в `apps/decision/vector_store.py`:

1. **`EmbeddingProvider` (адаптер расчёта векторов):**
   - `openai` (через `openai` SDK, модель по умолчанию `text-embedding-3-small`)
   - `google` (через `google-genai` SDK, `text-embedding-004`)
   - `openai_compat` (локальный **Ollama** / LM Studio через `/v1/embeddings`, напр. `bge-m3` или `nomic-embed-text`)
   - `none` (graceful fallback: если ключ/URL не настроены или провайдер недоступен — индексация не падает, а `KnowledgeRAGService.search()` работает в существующем keyword-режиме).
   - Конфигурация хранится рядом с настройками Советника (`embedding_backend`, `embedding_model`, `embedding_base_url`) и переиспользует зашифрованный `AdvisorCredential` или `.env` (`NAUTILUS_EMBEDDING_*`).

2. **`VectorStoreBackend` (адаптер хранения и поиска):**
   - Методы: `upsert_chunks(chunks)`, `delete_by_doc(doc_id)`, `search_similar(query_vec, limit, filters)` (где `filters` включает `as_of`, `source`, `category`, `user_id`).
   - **Реализация Этапа 1 — `SQLiteVectorStore`:** читает предварительно отфильтрованные ORM-строки `KnowledgeChunk` (по `published_at <= as_of`, `category`, `source`, `user_id`, `embedding_model == current`), распаковывает `embedding_blob` и считает cosine similarity в памяти.
   - **Путь масштабирования (Подход 2):** добавляется `PgVectorStore` или `QdrantVectorStore`, реализующий тот же `VectorStoreBackend`, переключаемый одной переменной окружения `VECTOR_STORE_BACKEND=sqlite|pgvector|qdrant`. Остальной код (RAG, Advisor, Arbiter, MCP) не меняется.

3. **Гибридный скоринг в `KnowledgeRAGService.search(..., as_of=None)`:**
   - Выполняет два ранжирования: (а) текущий keyword/phrase score, (б) векторный cosine score (если включены эмбеддинги).
   - Объединяет результаты через **Reciprocal Rank Fusion (RRF)**: `score = w_kw / (60 + rank_kw) + w_vec / (60 + rank_vec) + freshness_bonus(as_of)`.
   - **Важно:** `_freshness_weight` переводится на расчёт относительно `as_of or date.today()`, а все документы с `published_at > as_of` жёстко отсекаются до ранжирования.

### 5.4. Этап 1 — Живой фундаментальный контур

1. **`FundamentalRegimeService` (`apps/decision/fundamentals.py`):**
   - Читает последние данные `MacroSeriesPoint` и `GeopoliticalEvent` на дату `as_of` (по умолчанию `now`).
   - Вычисляет структурированный срез:
     - **Нефтяной шок (`oil_shock`):** WTI/Brent текущая цена, `% change` за 5 и 20 торговых дней, 60-дневный `z-score` доходности, флаг состояния (`SPIKE_UP`, `DROP`, `NORMAL`).
     - **Макро-режим (`macro_regime`):** композитная оценка по направлению DXY (20d), US10Y (20d), VIX (уровень >25 / >30 и 5d-скачок) и нефтяному шоку → `RISK_ON` / `NEUTRAL` / `RISK_OFF` с числовым `stress_score` (0..100) и списком драйверов.
     - **Геополитический стресс (`geo_stress`):** комбинирует количественный `GPR_INDEX` (z-score за 90 дней, работает на всей 5-летней истории) и взвешенный по `severity` скользящий счёт свежих событий `GeopoliticalEvent` за 7 дней → `LOW` / `ELEVATED` / `HIGH` + топ-3 свежих события (если есть за период).
     - **Крипто-ликвидность (`crypto_liquidity`):** 7d/30d изменение `STABLECOIN_MCAP_USD` + текущий `CRYPTO_FNG`.
   - Если часть серий ещё не загружена — возвращает частичный срез с явным полем `missing_series` (никогда не падает).

2. **Интеграция в `SignalArbiter` (`apps/decision/arbiter.py`):**
   - Добавляется детерминированная проверка `FundamentalRegimeService.get_snapshot()`.
   - **Замена, а не сложение (шкала штрафов остаётся 0–3):**
     - Если свежие количественные данные `FundamentalRegimeService` доступны, они **заменяют** старую проверку `HIGH_MACRO_KEYWORDS` в RAG (одиночный заголовок больше не штрафует и не вызывает ложных `VETO`).
     - Если данных фундаментала в БД ещё нет или они устарели — автоматический откат на существующую проверку `HIGH_MACRO_KEYWORDS` / `risk_flags`.
   - **Направленность штрафа (`+1` к `penalty`):**
     - `macro_regime == 'RISK_OFF'` штрафует **только `LONG`** (не мешает шортить снижение).
     - Шоки резкой двусторонней волатильности (`oil_shock == 'SPIKE_UP'` ИЛИ `geo_stress == 'HIGH'`) штрафуют **и `LONG`, и `SHORT`** (риск резких сквизов в обе стороны).
     - Максимальный вклад фундаментального блока — `+1` (в паре с конфликтом инфлюенсеров и перегретым funding сохраняется порог `>=1 -> REDUCE_50 (0.5x)` и `>=3 -> VETO (0.0x)`).

3. **Интеграция в `NautilusAdvisorService` (`apps/decision/advisor.py`):**
   - В `_build_market_context` добавляется компактный блок `Фундаментальный режим:` (нефть, DXY/VIX, геополитический индекс, стейблкоины) и гибридные хиты RAG.

4. **Новые MCP-инструменты (`scripts/nautilus_mcp.py`):**
   - `nautilus_get_macro_context(as_of?, lookback_days?)` — текущий/исторический макро-режим и ключевые ряды.
   - `nautilus_get_geopolitical_events(region?, topic?, min_severity?, days?)` — структурированная лента событий.
   - `nautilus_oil_shock_analysis(as_of?)` — WTI/Brent динамика, z-score, статус шока и связь с макро.
   - `nautilus_similar_historical_regimes(symbol?, horizon_days?, as_of?)` — исторические аналоги (в Этапе 1 регистрируется контракт инструмента с явным статусом готовности данных, в Этапе 2 этого же плана подключается полный расчёт `MacroAnalogService`).

5. **Обновление данных и расписание:**
   - Management-команда `python manage.py sync_fundamentals [--backfill-days 1825] [--reindex-rag]` для первичной исторической загрузки и ручного запуска.
   - Новый фоновый цикл `fundamentals` в `RuntimeServiceManager` (`apps/core/runtime_manager.py`, интервал по умолчанию 60 минут для GDELT/RSS/индексации и 1 раз в день для дневных серий FRED/DefiLlama).

### 5.5. Этап 2 — Исторические аналоги на свечах

- **`MacroAnalogService` (`apps/decision/macro_analogs.py`):** работает по тому же эмпирическому принципу, что и `HistoricalStatsService` (`apps/decision/historical_stats.py`).
- Для заданной даты `as_of` берётся текущий вектор признаков режима: `(oil_shock_bucket, macro_regime, geo_stress_bucket)` (с возможностью ослабления фильтра, если строгих совпадений меньше `MIN_SAMPLE_SIZE = 5`).
- По истории `MacroSeriesPoint` (включая `GPR_INDEX` на всю 5-летнюю глубину) и `GeopoliticalEvent` (там, где накоплены события, строго с `published_at <= date`) находятся прошлые даты с тем же режимом, с минимальным интервалом между эпизодами **7 дней** (чтобы один затяжной кризис не считался 10 раз подряд как 10 независимых событий).
- Для каждого найденного эпизода по локальным дневным/4h свечам `Candle` (строго закрытым, без заглядывания в будущее) считаются форвардные метрики BTC/ETH на горизонтах **3d, 7d, 14d**:
  - `sample_size`
  - `win_rate_pct` (% положительных исходов)
  - `median_return_pct`
  - `median_mfe_pct` / `median_mae_pct` (максимальный ход в плюс и просадка)
  - список 3–5 наиболее близких исторических дат с кратким контекстом из RAG (`as_of = episode_date`, опционально — если в базе есть документы на эту дату).
- Итоговая строка автоматически подключается в `NautilusAdvisorService._build_market_context` и отдаётся через MCP-инструмент `nautilus_similar_historical_regimes`.

---

## 6. Что остаётся на усмотрение исполнителя (на этапе планирования/реализации)

- Конкретный размер чанка и overlap при разбивке длинных транскриптов YouTube в `KnowledgeChunk` (ориентир: ~800–1200 символов с перекрытием ~150).
- Точный список бесплатных стабильных URL макро/энергетических RSS-лент (с проверкой доступности).
- Формат кеширования индекса в памяти процесса для `SQLiteVectorStore` (при необходимости ускорения повторных запросов).
- UI-виджеты отображения фундаментального режима в веб-интерфейсе (не блокируют бэкенд/RAG/MCP и могут быть вынесены отдельной задачей после стабилизации данных).
