# Fundamental & Geopolitical Context + Hybrid Vector RAG Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use `superpowers:subagent-driven-development` (recommended) or `superpowers:executing-plans` to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Добавить в Nautilus фундаментальный и геополитический слой (нефть, макро, индекс геополитического риска GPR, GDELT/RSS, стейблкоины) и гибридный векторный RAG поверх SQLite (с абстракцией под масштабирование на pgvector/Qdrant), подключив их в `SignalArbiter`, `NautilusAdvisorService`, `RuntimeServiceManager`, MCP и поиск исторических аналогов по локальным свечам `Candle`.

**Architecture:** Новые временные ряды (`MacroSeriesPoint`) и события (`GeopoliticalEvent`) хранятся в `apps/market_data/models.py`, а текстовые чанки с векторами (`KnowledgeChunk`) — в `apps/decision/models.py` за интерфейсом `VectorStoreBackend` (`SQLiteVectorStore` по умолчанию, переключаемо на `pgvector`/`qdrant`). Этап 1 собирает данные, строит гибридный RRF-поиск с отсечкой `as_of`, вычисляет режим рынка (`FundamentalRegimeService`) и интегрируется в Арбитр, Советник и MCP; Этап 2 добавляет `MacroAnalogService` для расчёта эмпирической реакции BTC/ETH (3/7/14d) на исторических свечах.

**Tech Stack:** Python 3.13 (`uv`), Django 5.1, SQLite WAL / PostgreSQL (`DB_ENGINE`), `requests`, `openai` / `google-genai` (опционально, с fallback), stdlib `array`/`math`/`csv`.

**Spec:** [`docs/superpowers/specs/2026-11-27-fundamental-context-rag-design.md`](../specs/2026-11-27-fundamental-context-rag-design.md)

## Global Constraints

- Keyless & offline resilient: отсутствие API-ключей (`FRED_API_KEY`, `ACLED_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY`) или недоступность сети не должны ронять терминал, `SignalArbiter`, `NautilusAdvisorService` или keyword-RAG.
- Не добавлять тяжёлые ML-зависимости (`torch`, `transformers`, `sentence-transformers`) в `pyproject.toml`.
- Не менять схему существующих моделей `Candle`, `DerivativesMetric`, `FundingHistory`, `OpenInterestHistory`, `TradingPair`.
- Жёсткая защита от look-ahead bias: все выборки временных рядов, событий, RAG-чанков и исторических аналогов фильтруются по `published_at <= as_of`, а свечи — по `closed_candle_cutoff`.
- После правок кода обязательно прогонять `uv run python manage.py check`, релевантные `uv run python manage.py test ...` и `uv run graphify update .`.

## Review Focus

1. **Утечка будущего (look-ahead) в RAG и макро-рядах:** документ или месячный CPI с `observation_date <= as_of`, но `published_at > as_of` обязан полностью отсекаться и в `KnowledgeRAGService.search(as_of=...)`, и в `FundamentalRegimeService.get_snapshot(as_of=...)`, и в `MacroAnalogService`.
2. **Падение или таймаут провайдера эмбеддингов:** при ошибке сети / 401 / отсутствии ключа `index_rag_documents` и `KnowledgeRAGService.search` обязаны тихо деградировать в рабочий keyword-режим без исключений.
3. **Зашумлённый GDELT / пустая БД фундаментала в `SignalArbiter`:** свежий количественный стресс заменяет `HIGH_MACRO_KEYWORDS` (шкала 0–3, `RISK_OFF` штрафует только `LONG`, шок нефти/геополитики — оба направления); при пустых или устаревших (>72ч) данных фундаментала арбитр откатывается на прежний keyword-фильтр.
4. **Отсутствие 5-летних новостей GDELT на Этапе 2:** `MacroAnalogService` обязан находить исторические эпизоды по `GPR_INDEX` + FRED-рядам даже при полностью пустых таблицах `GeopoliticalEvent` и `KnowledgeChunk` за прошлые годы.
5. **Двойной подсчёт одного затяжного кризиса в аналогах:** 10 подряд идущих дней `RISK_OFF` с `min_spacing_days=7` обязаны засчитываться максимум как 2 эпизода, а не как 10 зависимых точек выборки.

---

## Этап 1: База данных, сбор источников, гибридный RAG, режим рынка и интеграции

### Task 1: Модели данных (`MacroSeriesPoint`, `GeopoliticalEvent`, `KnowledgeChunk`) и миграции

**Files:**
- Modify: `apps/market_data/models.py` (добавить `MacroSeriesPoint`, `GeopoliticalEvent`)
- Modify: `apps/market_data/admin.py` (зарегистрировать новые модели)
- Modify: `apps/decision/models.py` (добавить `KnowledgeChunk`)
- Modify: `apps/decision/admin.py` (зарегистрировать `KnowledgeChunk`)
- Create: миграции `apps/market_data/migrations/000X_macroseriespoint_geopoliticalevent.py`, `apps/decision/migrations/000X_knowledgechunk.py`
- Test: `apps/market_data/tests_fundamentals_models.py`

**Interfaces:**
- Consumes: Django ORM (`apps.market_data`, `apps.decision`).
- Produces:
  - `MacroSeriesPoint(series_code, source, observation_date, published_at, value)` с `unique_together = ('series_code', 'observation_date')` и индексом `['series_code', 'published_at']`.
  - `GeopoliticalEvent(external_id, source, event_date, published_at, region, topic, title, summary, severity, tone, fatalities, url)` с `unique=True` на `external_id` и индексом `['published_at', 'region']`.
  - `KnowledgeChunk(doc_id, chunk_index, source, category, title, text, url, published_at, user_id, content_hash, embedding_model, embedding_dim, embedding_blob)` с `unique_together = ('doc_id', 'chunk_index')` и индексом `['category', 'published_at']`.

- [ ] **Step 1: Написать падающие тесты моделей**

Создать `apps/market_data/tests_fundamentals_models.py` с тестами:
- `test_macro_series_point_uniqueness_and_ordering`: создание двух точек с одинаковыми `(series_code, observation_date)` поднимает `IntegrityError`; выборка по `published_at__lte` отсекает будущую публикацию.
- `test_geopolitical_event_external_id_unique`: дубликат `external_id` поднимает `IntegrityError`.
- `test_knowledge_chunk_blob_roundtrip`: сохранение `bytes` в `embedding_blob` и уникальность `(doc_id, chunk_index)`.

- [ ] **Step 2: Запустить тесты и убедиться, что они падают**

Run: `uv run python manage.py test apps.market_data.tests_fundamentals_models -v 2`
Expected: FAIL (`ImportError` — моделей ещё нет).

- [ ] **Step 3: Реализовать модели, admin и сгенерировать миграции**

Добавить модели в `apps/market_data/models.py` и `apps/decision/models.py` строго по полям из спецификации (раздел 5.2), зарегистрировать в `admin.py`, создать и применить миграции:
Run: `uv run python manage.py makemigrations market_data decision && uv run python manage.py migrate`

- [ ] **Step 4: Прогнать тесты и `manage.py check`**

Run: `uv run python manage.py check && uv run python manage.py test apps.market_data.tests_fundamentals_models -v 2`
Expected: PASS.

- [ ] **Step 5: Коммит**

```bash
git add apps/market_data/models.py apps/market_data/admin.py apps/market_data/migrations/ apps/decision/models.py apps/decision/admin.py apps/decision/migrations/ apps/market_data/tests_fundamentals_models.py
git commit -m "feat: add MacroSeriesPoint, GeopoliticalEvent, and KnowledgeChunk models"
```

---

### Task 2: Коннекторы фундаментальных источников, макро-RSS и команда `sync_fundamentals`

**Files:**
- Create: `apps/market_data/fundamentals_ingestion.py`
- Modify: `apps/decision/sources.py:25-78` (добавить макро/энергетические RSS-ленты в `DEFAULT_SOURCES`)
- Create: `apps/market_data/management/commands/sync_fundamentals.py`
- Test: `apps/market_data/tests_fundamentals_ingestion.py`

**Interfaces:**
- Consumes: `MacroSeriesPoint`, `GeopoliticalEvent` (Task 1), `KnowledgeSourcesService` (`apps/decision/sources.py`).
- Produces:
  - `FRED_SERIES = ('DCOILWTICO', 'DCOILBRENTEU', 'DTWEXBGS', 'DGS10', 'FEDFUNDS', 'VIXCLS', 'CPIAUCSL')`
  - `FundamentalIngestionService.sync_fred(backfill_days: int = 1825, series: tuple[str, ...] = FRED_SERIES) -> dict` (использует `FRED_API_KEY`, при отсутствии ключа — публичный CSV `https://fred.stlouisfed.org/graph/fredgraph.csv?id={code}`; для месячных серий `CPIAUCSL`/`FEDFUNDS` ставит консервативный лаг `published_at = observation_date + 15d` при отсутствии vintage-даты).
  - `FundamentalIngestionService.sync_gpr_index(backfill_days: int = 1825) -> dict` (загружает дневной Caldara–Iacoviello GPR CSV/XLS в `MacroSeriesPoint` с `series_code='GPR_INDEX'`, `source='gpr'`).
  - `FundamentalIngestionService.sync_defillama_stablecoins(backfill_days: int = 1825) -> dict` (`STABLECOIN_MCAP_USD`, `source='defillama'`).
  - `FundamentalIngestionService.sync_fear_and_greed(backfill_days: int = 1825) -> dict` (`CRYPTO_FNG`, `source='alternative_me'`).
  - `FundamentalIngestionService.sync_gdelt_events(timespan: str = '72h') -> dict` (жёсткий фильтр по 3 темам: `oil_energy`, `armed_conflict`, `sanctions_trade`; дедупликация по `external_id`, оценка `severity` 1..5).
  - `FundamentalIngestionService.sync_acled_events(days: int = 30) -> dict` (если `ACLED_API_KEY` или `ACLED_EMAIL` не заданы — возвращает `{'skipped': True, 'count': 0}` без ошибки).
  - `FundamentalIngestionService.sync_all(backfill_days: int = 90, include_daily: bool = True) -> dict`.
  - Management-команда `python manage.py sync_fundamentals [--backfill-days 1825] [--only fred,gpr,defillama,fng,gdelt,acled,rss] [--reindex-rag]`.

- [ ] **Step 1: Написать падающие тесты коннекторов (полностью на mock HTTP, без сети)**

Создать `apps/market_data/tests_fundamentals_ingestion.py`:
- `test_fred_csv_fallback_and_cpi_publication_lag`: проверяет парсинг `fredgraph.csv` (пропуск значений `.`), идемпотентный повторный запуск (без дублей) и что для `CPIAUCSL` `published_at >= observation_date + timedelta(days=15)`.
- `test_gpr_index_ingestion_parses_daily_series`: проверяет загрузку `GPR_INDEX` и отсечку по `backfill_days`.
- `test_defillama_and_fng_ingestion`: проверяет парсинг `STABLECOIN_MCAP_USD` и `CRYPTO_FNG`.
- `test_gdelt_ingestion_deduplicates_and_assigns_topic_severity`: проверяет маппинг темы, региона, `severity` и дедупликацию по `external_id`.
- `test_acled_skips_gracefully_without_credentials`: без env-ключей возвращает `skipped=True`, 0 исключений.
- `test_network_error_isolated_per_connector`: падение одного коннектора в `sync_all` фиксируется в `errors`, остальные коннекторы успешно завершаются.

- [ ] **Step 2: Запустить тесты и убедиться, что они падают**

Run: `uv run python manage.py test apps.market_data.tests_fundamentals_ingestion -v 2`
Expected: FAIL (`ModuleNotFoundError`).

- [ ] **Step 3: Реализовать `fundamentals_ingestion.py`, расширить `DEFAULT_SOURCES` и добавить `sync_fundamentals.py`**

Реализовать `FundamentalIngestionService` с таймаутами `timeout=12`, обработкой `'.'`/`None`, безопасным парсингом CSV/JSON и идемпотентным `update_or_create`/`bulk_create(update_conflicts=True)`. Добавить 2–3 стабильных макро/энергетических RSS в `apps/decision/sources.py` (например, EIA Today in Energy, OilPrice). Создать `apps/market_data/management/commands/sync_fundamentals.py`.

- [ ] **Step 4: Прогнать тесты**

Run: `uv run python manage.py test apps.market_data.tests_fundamentals_ingestion apps.decision.tests_rag -v 2`
Expected: PASS.

- [ ] **Step 5: Коммит**

```bash
git add apps/market_data/fundamentals_ingestion.py apps/market_data/management/commands/sync_fundamentals.py apps/decision/sources.py apps/market_data/tests_fundamentals_ingestion.py
git commit -m "feat: add fundamental data ingestion connectors (FRED, GPR, DefiLlama, GDELT, ACLED) and sync_fundamentals command"
```

---

### Task 3: Векторное хранилище (`EmbeddingProvider`, `SQLiteVectorStore`) и Гибридный RAG с `as_of`

**Files:**
- Create: `apps/decision/vector_store.py`
- Modify: `apps/decision/rag.py` (`_freshness_weight`, `list_documents`, `search`)
- Test: `apps/decision/tests_vector_rag.py`

**Interfaces:**
- Consumes: `KnowledgeChunk` (Task 1), `GeopoliticalEvent` (Task 1), `AdvisorCredential` (`apps/decision/models.py`), `KnowledgeRAGService` (`apps/decision/rag.py`).
- Produces:
  - `pack_embedding(vec: list[float]) -> bytes`, `unpack_embedding(blob: bytes) -> list[float]`, `cosine_similarity(a: list[float], b: list[float]) -> float`.
  - `chunk_text(text: str, max_chars: int = 1000, overlap: int = 150) -> list[str]`.
  - `EmbeddingProvider` (протокол) + `get_embedding_provider() -> EmbeddingProvider` (поддержка `NAUTILUS_EMBEDDING_BACKEND`: `none` | `openai` | `google` | `openai_compat` для Ollama `/v1/embeddings`; при отсутствии ключа/URL возвращает `NoopEmbeddingProvider`).
  - `VectorStoreBackend` (протокол: `upsert_chunks`, `delete_by_doc`, `search_similar(query_vec, limit, as_of=None, source=None, category=None, user_id=None, isolate_user=False)`) + `SQLiteVectorStore` + `get_vector_store() -> VectorStoreBackend` (переключатель `VECTOR_STORE_BACKEND=sqlite` с закладкой на `pgvector`/`qdrant`).
  - `index_rag_documents(user=None, force: bool = False) -> dict` (индексирует документы `KnowledgeRAGService.list_documents` + `GeopoliticalEvent` в `KnowledgeChunk`, пересчитывает эмбеддинг только при смене `content_hash` или `embedding_model`).
  - Обновлённая сигнатура `KnowledgeRAGService.search(query: str, limit: int = 8, source: str | None = None, category: str | None = None, user=None, as_of: datetime | date | None = None) -> dict` (гибридный RRF-скоринг keyword + vector, жёсткая отсечка `published_at <= as_of`, freshness относительно `as_of`).

- [ ] **Step 1: Написать падающие тесты гибридного RAG и anti-look-ahead**

Создать `apps/decision/tests_vector_rag.py` (с детерминированным mock `EmbeddingProvider`, без сетевых вызовов):
- `test_semantic_search_finds_cross_lingual_match_without_keyword_overlap`: запрос «нефть Ближний Восток» находит чанк «Strait of Hormuz tanker attack pushes Brent higher» через векторный скоринг.
- `test_hybrid_rrf_combines_keyword_and_vector_ranks`: документ, совпавший и по словам, и по вектору, выше документа с совпадением только по одному сигналу.
- `test_search_as_of_filters_out_future_documents_and_chunks`: документ с `published_at > as_of` полностью исключён из обоих каналов (и keyword, и vector).
- `test_embedding_provider_error_falls_back_to_keyword_search`: если `embed()` бросает `RuntimeError`, `KnowledgeRAGService.search()` не падает и возвращает keyword-результаты.
- `test_index_rag_documents_skips_unchanged_content_hash`: повторный вызов `index_rag_documents()` не вызывает `embed()` для неизменённых текстов.
- `test_vector_search_respects_per_user_isolation`: при `rag_per_user=True` чанки другого `user_id` не возвращаются.

- [ ] **Step 2: Запустить тесты и убедиться, что они падают**

Run: `uv run python manage.py test apps.decision.tests_vector_rag -v 2`
Expected: FAIL (`ModuleNotFoundError`).

- [ ] **Step 3: Реализовать `apps/decision/vector_store.py` и обновить `apps/decision/rag.py`**

Реализовать `pack_embedding`/`unpack_embedding` через `array('f')`, `EmbeddingProvider` + `SQLiteVectorStore` + `index_rag_documents`. В `apps/decision/rag.py`:
- обновить `_freshness_weight(value, ref_date=None)` для расчёта относительно `as_of`;
- включить свежие записи `GeopoliticalEvent` (если таблица не пуста) в `list_documents()`;
- добавить `as_of` фильтрацию и RRF-объединение keyword + `VectorStoreBackend.search_similar` с `try/except` fallback на keyword.
Подключить флаг `--reindex-rag` в `sync_fundamentals.py` к `index_rag_documents()`.

- [ ] **Step 4: Прогнать новые и существующие RAG-тесты**

Run: `uv run python manage.py test apps.decision.tests_vector_rag apps.decision.tests_rag apps.decision.tests_rag_levels -v 2`
Expected: PASS.

- [ ] **Step 5: Коммит**

```bash
git add apps/decision/vector_store.py apps/decision/rag.py apps/market_data/management/commands/sync_fundamentals.py apps/decision/tests_vector_rag.py
git commit -m "feat: add pluggable SQLite vector store and time-aware hybrid RRF RAG"
```

---

### Task 4: Движок рыночного режима (`FundamentalRegimeService`)

**Files:**
- Create: `apps/decision/fundamentals.py`
- Test: `apps/decision/tests_fundamentals_regime.py`

**Interfaces:**
- Consumes: `MacroSeriesPoint`, `GeopoliticalEvent` (Task 1).
- Produces:
  - `FundamentalRegimeService.get_snapshot(as_of: datetime | None = None, freshness_hours: int = 72) -> dict` со структурой:
    - `as_of`: ISO-строка
    - `available`: `bool` (есть ли хотя бы базовые макро/нефтяные ряды)
    - `is_fresh`: `bool` (последняя точка ключевых дневных рядов не старше `freshness_hours` от `as_of`, с учётом выходных — минимум 96ч в пн/вс)
    - `macro_regime`: `'RISK_ON' | 'NEUTRAL' | 'RISK_OFF' | 'UNKNOWN'`
    - `stress_score`: `int` (0..100)
    - `oil_shock`: `{'status': 'SPIKE_UP' | 'DROP' | 'NORMAL' | 'UNKNOWN', 'wti': float|None, 'brent': float|None, 'chg_5d_pct': float|None, 'chg_20d_pct': float|None, 'zscore_60d': float|None}`
    - `geo_stress`: `{'level': 'LOW' | 'ELEVATED' | 'HIGH' | 'UNKNOWN', 'gpr_value': float|None, 'gpr_zscore_90d': float|None, 'events_7d_weighted': float, 'top_events': list[dict]}`
    - `crypto_liquidity`: `{'stablecoin_mcap_usd': float|None, 'stablecoin_7d_pct': float|None, 'stablecoin_30d_pct': float|None, 'fear_greed': int|None}`
    - `drivers`: `list[str]` (короткие объяснения на русском)
    - `missing_series`: `list[str]`
    - `summary_line`: `str` (однострочная сводка для Советника/Арбитра).

- [ ] **Step 1: Написать падающие тесты движка режима**

Создать `apps/decision/tests_fundamentals_regime.py`:
- `test_empty_database_returns_safe_unknown_snapshot`: `available=False`, `is_fresh=False`, `macro_regime='UNKNOWN'`, заполнен `missing_series`, без исключений.
- `test_oil_shock_spike_up_and_drop_thresholds`: рост WTI с 60-дневным z-score >= 2.0 (или 5d >= +8%) даёт `oil_shock['status'] == 'SPIKE_UP'`; падение <= -2.0 (или <= -8%) даёт `'DROP'`.
- `test_macro_regime_risk_off_and_risk_on`: высокий VIX (>28) + растущий DXY + нефтяной шок -> `RISK_OFF` (`stress_score >= 60`); низкий VIX (<16) + снижающийся DXY + спокойная нефть -> `RISK_ON` (`stress_score <= 35`).
- `test_geo_stress_uses_gpr_index_and_events`: скачок `GPR_INDEX` (`zscore_90d >= 2.0`) переводит `geo_stress['level']` в `'HIGH'` даже при пустой таблице `GeopoliticalEvent`.
- `test_snapshot_respects_as_of_without_lookahead`: точки с `published_at > as_of` не влияют на расчёт режима на прошлую дату.

- [ ] **Step 2: Запустить тесты и убедиться, что они падают**

Run: `uv run python manage.py test apps.decision.tests_fundamentals_regime -v 2`
Expected: FAIL (`ModuleNotFoundError`).

- [ ] **Step 3: Реализовать `apps/decision/fundamentals.py`**

Реализовать `FundamentalRegimeService` с чистыми вспомогательными функциями расчёта процентного изменения и z-score (только stdlib `statistics`/`math`, защита от `stdev == 0` и `len < 5`).

- [ ] **Step 4: Прогнать тесты**

Run: `uv run python manage.py test apps.decision.tests_fundamentals_regime -v 2`
Expected: PASS.

- [ ] **Step 5: Коммит**

```bash
git add apps/decision/fundamentals.py apps/decision/tests_fundamentals_regime.py
git commit -m "feat: add FundamentalRegimeService for oil shock, macro regime, and geopolitical stress"
```

---

### Task 5: Интеграция Этапа 1 в `SignalArbiter`, `NautilusAdvisorService`, `RuntimeServiceManager` и MCP

**Files:**
- Modify: `apps/decision/arbiter.py` (`SignalArbiter.evaluate`)
- Modify: `apps/decision/advisor.py` (`NautilusAdvisorService._build_market_context`)
- Modify: `apps/core/runtime_manager.py` (`RuntimeServiceManager` — служба `fundamentals`)
- Modify: `scripts/nautilus_mcp.py` (`TOOLS`, `call_tool` — 4 новых инструмента)
- Test: `apps/decision/tests_arbiter.py`, `apps/decision/tests_advisor.py`, `apps/core/tests_mcp.py`

**Interfaces:**
- Consumes: `FundamentalRegimeService` (Task 4), `FundamentalIngestionService` (Task 2), `index_rag_documents` (Task 3), `KnowledgeRAGService` (Task 3).
- Produces:
  - Обновлённый `SignalArbiter.evaluate(signal, influencer_ctx=None, rag_limit=3, fundamental_snapshot=None) -> dict` (добавляет поле `fundamental_regime` в ответ; при `is_fresh=True` заменяет `HIGH_MACRO_KEYWORDS`, штрафуя `+1` для `LONG` при `RISK_OFF` и `+1` для `LONG`/`SHORT` при `oil_shock == 'SPIKE_UP'` или `geo_stress == 'HIGH'`; при `is_fresh=False` сохраняет прежний fallback на `HIGH_MACRO_KEYWORDS`).
  - Блок `Фундаментальный режим: ...` в `facts_text` и поле `fundamentals` в возвращаемом словаре `NautilusAdvisorService._build_market_context`.
  - Фоновая служба `'fundamentals'` в `RuntimeServiceManager._state` и `start_loop('fundamentals', interval_min=60)` (раз в 60 мин GDELT/RSS/RAG-индексация, раз в 24ч дневные ряды FRED/GPR/DefiLlama/FnG).
  - 4 новых MCP-инструмента в `scripts/nautilus_mcp.py`:
    - `nautilus_get_macro_context(as_of?, lookback_days?)`
    - `nautilus_get_geopolitical_events(region?, topic?, min_severity?, days?)`
    - `nautilus_oil_shock_analysis(as_of?)`
    - `nautilus_similar_historical_regimes(symbol?, horizon_days?, as_of?)` (в Task 5 возвращает `{'available': False, 'status': 'stage2_pending', ...}`; в Task 6 переключается на `MacroAnalogService`).

- [ ] **Step 1: Написать падающие тесты для Арбитра, Советника и MCP**

Добавить тесты:
- В `apps/decision/tests_arbiter.py`:
  - `test_fresh_risk_off_penalizes_long_but_not_short_and_replaces_keywords`: при свежем `RISK_OFF` и наличии слова «война» в RAG — `LONG` получает ровно `penalty=1` (`REDUCE_50`, не стакается с keywords), а `SHORT` получает `APPROVE` (`1.0x`).
  - `test_oil_spike_or_high_geo_penalizes_both_long_and_short`: при `oil_shock='SPIKE_UP'` или `geo_stress='HIGH'` оба направления получают `penalty=1` (`REDUCE_50`).
  - `test_stale_or_missing_fundamentals_falls_back_to_rag_keywords`: при `is_fresh=False` срабатывает прежний `HIGH_MACRO_KEYWORDS`.
- В `apps/core/tests_mcp.py`:
  - `test_fundamental_mcp_tools_registered_and_callable`: проверка схем всех 4 новых инструментов в `TOOLS` и вызова `call_tool` для `nautilus_get_macro_context`, `nautilus_get_geopolitical_events`, `nautilus_oil_shock_analysis`, `nautilus_similar_historical_regimes`.
- В `apps/decision/tests_advisor.py`:
  - `test_market_context_includes_fundamental_regime_summary`: при наличии `MacroSeriesPoint` в `facts_text` попадает строка `Фундаментальный режим:`.

- [ ] **Step 2: Запустить тесты и убедиться, что новые тесты падают**

Run: `uv run python manage.py test apps.decision.tests_arbiter apps.decision.tests_advisor apps.core.tests_mcp -v 2`
Expected: FAIL на новых тестах.

- [ ] **Step 3: Реализовать интеграцию в `arbiter.py`, `advisor.py`, `runtime_manager.py` и `scripts/nautilus_mcp.py`**

Аккуратно внести изменения, сохранив 100% обратную совместимость существующих сигнатур и тестов.

- [ ] **Step 4: Прогнать весь набор тестов Этапа 1**

Run: `uv run python manage.py check && uv run python manage.py test apps.market_data.tests_fundamentals_models apps.market_data.tests_fundamentals_ingestion apps.decision.tests_vector_rag apps.decision.tests_fundamentals_regime apps.decision.tests_arbiter apps.decision.tests_advisor apps.decision.tests_rag apps.core.tests_mcp -v 2`
Expected: PASS (Этап 1 полностью сдан и проверен).

- [ ] **Step 5: Коммит**

```bash
git add apps/decision/arbiter.py apps/decision/advisor.py apps/core/runtime_manager.py scripts/nautilus_mcp.py apps/decision/tests_arbiter.py apps/decision/tests_advisor.py apps/core/tests_mcp.py
git commit -m "feat: integrate fundamental regime into SignalArbiter, Advisor, RuntimeServiceManager, and MCP"
```

---

## Этап 2: Исторические аналоги на свечах (`MacroAnalogService`)

### Task 6: Движок исторических аналогов (`MacroAnalogService`) + подключение в Советник и MCP

**Files:**
- Create: `apps/decision/macro_analogs.py`
- Modify: `scripts/nautilus_mcp.py` (подключить `MacroAnalogService` в `nautilus_similar_historical_regimes`)
- Modify: `apps/decision/advisor.py` (добавить сводку аналогов в `_build_market_context`, если `available=True`)
- Test: `apps/decision/tests_macro_analogs.py`

**Interfaces:**
- Consumes: `Candle` (`apps/market_data/models.py`), `MacroSeriesPoint`, `GeopoliticalEvent` (Task 1), `FundamentalRegimeService` (Task 4), `KnowledgeRAGService.search(..., as_of=...)` (Task 3), `HistoricalStatsService._resolve_deepest_pair` (`apps/decision/historical_stats.py`), `closed_candle_cutoff` (`apps/market_data/quality.py`).
- Produces:
  - `MacroAnalogService.find_similar_regimes(symbol_or_pair, as_of: datetime | None = None, horizons: tuple[int, ...] = (3, 7, 14), min_spacing_days: int = 7, min_sample_size: int = 5) -> dict` со структурой:
    - `available`: `bool`
    - `symbol`: `str`
    - `current_bucket`: `{'oil_shock': str, 'macro_regime': str, 'geo_stress': str}`
    - `match_level`: `'strict' | 'relaxed_macro_oil' | 'relaxed_macro_only' | 'insufficient'`
    - `sample_size`: `int`
    - `horizons`: `{3: {'win_rate_pct', 'median_return_pct', 'median_mfe_pct', 'median_mae_pct'}, 7: ..., 14: ...}`
    - `episodes`: `list[dict]` (до 5 ближайших дат: `date`, `return_7d_pct`, `rag_context: list[str]`)
    - `summary_line`: `str`

- [ ] **Step 1: Написать падающие тесты `MacroAnalogService`**

Создать `apps/decision/tests_macro_analogs.py`:
- `test_finds_similar_regimes_using_gpr_and_fred_without_news_events`: при полностью пустых `GeopoliticalEvent` и `KnowledgeChunk`, но заполненных `MacroSeriesPoint` (`DCOILWTICO`, `DTWEXBGS`, `VIXCLS`, `GPR_INDEX`) и дневных `Candle` BTC — возвращает `available=True`, `sample_size >= 5` и корректные `win_rate_pct`, `median_return_pct`, `median_mfe_pct`, `median_mae_pct` для горизонтов 3/7/14d.
- `test_enforces_7_day_episode_cooldown_spacing`: 10 последовательных дней с одинаковым режимом `RISK_OFF` дают не более 2 независимых эпизодов (интервал >= 7 дней).
- `test_strict_anti_lookahead_excludes_episodes_whose_horizon_exceeds_as_of`: эпизод за 2 дня до `as_of` не включается в расчёт 7d/14d горизонта.
- `test_insufficient_sample_size_returns_unavailable`: при < 5 совпадений после ослабления фильтра возвращает `available=False`, `match_level='insufficient'`.
- `test_mcp_similar_historical_regimes_returns_real_analogs`: вызов `call_tool('nautilus_similar_historical_regimes', ...)` возвращает результат `MacroAnalogService`.

- [ ] **Step 2: Запустить тесты и убедиться, что они падают**

Run: `uv run python manage.py test apps.decision.tests_macro_analogs -v 2`
Expected: FAIL (`ModuleNotFoundError`).

- [ ] **Step 3: Реализовать `apps/decision/macro_analogs.py` и подключить в `nautilus_mcp.py` и `advisor.py`**

Реализовать `MacroAnalogService`:
- предзагружает нужные `MacroSeriesPoint` (`published_at <= as_of`) и закрытые дневные `Candle` (с fallback на `4h`, агрегированные по дням, если `1d` нет) одним запросом без N+1;
- вычисляет исторические бакеты режима с дедупликацией по `min_spacing_days=7`;
- при `< min_sample_size` каскадно ослабляет фильтр (`strict` -> `relaxed_macro_oil` -> `relaxed_macro_only`);
- для топ-5 эпизодов опционально подтягивает до 1 сниппета из `KnowledgeRAGService.search(..., as_of=episode_dt)` (если есть документы на эту дату).
Подключить в `scripts/nautilus_mcp.py` и `apps/decision/advisor.py`.

- [ ] **Step 4: Прогнать полный регрессионный набор и обновить граф**

Run: `uv run python manage.py check && uv run python manage.py test apps.market_data.tests_fundamentals_models apps.market_data.tests_fundamentals_ingestion apps.decision.tests_vector_rag apps.decision.tests_fundamentals_regime apps.decision.tests_macro_analogs apps.decision.tests_arbiter apps.decision.tests_advisor apps.decision.tests_rag apps.core.tests_mcp -v 2 && uv run graphify update .`
Expected: PASS, 0 errors, graphify updated.

- [ ] **Step 5: Коммит**

```bash
git add apps/decision/macro_analogs.py scripts/nautilus_mcp.py apps/decision/advisor.py apps/decision/tests_macro_analogs.py
git commit -m "feat: add MacroAnalogService for historical fundamental regime analogs on candles"
```
