# Быстрый локальный цикл тестов

**Дата:** 2026-11-29
**Статус:** черновик на утверждение
**Причина:** полный suite 594 теста идёт ~16 минут из-за реальных внешних вызовов.

## Проблема

Замер `manage.py test apps.decision apps.market_data --timing`: 209 тестов за 220 с. По логам время съедают:

- `apps/execution`→`apps.decision.tests_advisor.AdvisorExpandedContractTests`: реальные попытки `opencode run` с таймаутами 60/75/75/90 с (`test_opencode_cli_popen_cancel_and_success`, `test_opencode_cli_retries_once_after_timeout`, `test_opencode_cli_stops_after_two_attempts_and_reports_attempts`, `test_provider_failure_sets_fallback`, `test_provider_timeout_is_reported_without_technical_dump`, `test_opencode_cli_retries_empty_answer`).
- `apps.decision.tests_llm_cli_extractor.FatalLlmErrorTests.test_extraction_stops_after_first_provider_error` — реальный LLM-CLI с «Free usage limit reached».
- `apps.market_data.tests_fundamentals_ingestion`: `test_gdelt_retries_on_429_and_paces_topic_requests`, `test_gdelt_skips_failing_topic_without_losing_others`, `test_gdelt_network_error_does_not_abort_sync`, `test_network_error_isolated_per_connector`, `test_http_error_sanitizes_fred_and_acled_secrets_from_errors_and_logs` — реальные HTTP/429 и задержки.
- `apps.market_data.tests.CollectorPublicFallbackAndBackfillTests.test_unlisted_symbol_uses_public_exchange_fallback_and_auto_backfills_funding`, `apps.market_data.tests_funding.GhostPairCandleTests` (2 теста) — реальные публичные вызовы CCXT.

Остальные тесты чисто локальные и быстрые.

## Решение

1. Пометить перечисленные тесты декоратором Django `@tag('network')`. Тесты остаются в suite и запускаются в CI/полном прогоне.
2. Добавить `scripts/run_tests_fast.ps1`:
   ```
   .\.venv\Scripts\python.exe manage.py test --exclude-tag=network apps.accounts apps.strategies apps.execution apps.market_data apps.decision apps.core
   ```
   и задокументировать его в `README.md` как основной локальный цикл.
3. Для двух CLI-тестов, которые проверяют retry-логику, а не сам процесс, заменить реальные ожидания на моки `time.sleep`/`subprocess.Popen` — они останутся в быстром прогоне. Конкретно: `test_opencode_cli_retries_once_after_timeout`, `test_opencode_cli_retries_empty_answer` уже патчат `_call_opencode_cli_once`; убрать реальный `time.sleep` в `_call_opencode_cli` через патч в этих тестах.
4. Ничего не менять в production-коде; только тесты, скрипт и README.

## Ожидаемый результат

- Быстрый локальный прогон: 2–4 минуты.
- Полный прогон ( `--tag network` отдельно или без exclude) — прежний, ~16 минут, для проверки реальных интеграций.
- Ни один тест не удалён и не ослаблен; сетевые просто вынесены в отдельную группу.

## Что остаётся на builder'а

Точный список декораторов по именам тестов, формат README-раздела. Список выше — обязательный минимум.
