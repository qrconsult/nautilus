# Интеграция вкладок сигналов

Для переноса на чистую копию сначала подключите отдельный пакет исходных изменений владельца:

- `apps/execution/migrations/0013_order_account_symbol.py` и соответствующие поля `Order` в `apps/execution/models.py`. От этой миграции зависит `0014_signalidea`.
- Поддержка `compute_missing=False` в `RadarSnapshotService.get_or_compute_for_account` (`apps/strategies/snapshots.py`) и передача этого аргумента в `signals_desk_view` (`apps/execution/views.py`). При отсутствии снимков открытие вкладки не должно запускать сканирование.

На отдельной SQLite (`DB_ENGINE=sqlite`, `DATABASE_PATH` — абсолютный путь к новому файлу) выполните:

1. `python manage.py makemigrations execution strategies --check --dry-run` и `python manage.py migrate --plan`. Проверьте цепочку `execution.0013_order_account_symbol` → `execution.0014_signalidea` → `execution.0015_signalreview` → `execution.0016_review_radar_time` и наличие `strategies.0016_signalvalidation`.
2. `python manage.py migrate`, затем `python manage.py showmigrations execution strategies`. Обе миграции 0016 и их зависимости должны быть отмечены `[X]`. `execution.0016_review_radar_time` переносит время снимка радара в отдельное поле: время самой котировки неизвестно.
3. `python manage.py test apps.execution.tests_signal_review apps.execution.tests_signals`.

После загрузки локальной истории запустите `python manage.py validate_signal 42 trend_breakout 1h`, заменив `42` на ID торговой пары нужного аккаунта и указав нужные стратегию и таймфрейм. Проверка создаёт отдельный результат `SignalValidation` и не выдаёт разрешений LIVE.
