# Интеграция вкладок сигналов

Для переноса на чистую копию сначала подключите отдельный пакет исходных изменений владельца:

- `apps/execution/migrations/0013_order_account_symbol.py` и соответствующие поля `Order` в `apps/execution/models.py`. От этой миграции зависит `0014_signalidea`.
- Поддержка `compute_missing=False` в `RadarSnapshotService.get_or_compute_for_account` (`apps/strategies/snapshots.py`) и передача этого аргумента в `signals_desk_view` (`apps/execution/views.py`). При отсутствии снимков открытие вкладки не должно запускать сканирование.

Проверьте на отдельной SQLite: `python manage.py makemigrations execution strategies --check --dry-run` и `python manage.py test apps.execution.tests_signal_review.DeskTests apps.execution.tests_signals`. Для работы нужны миграции `strategies.0016_signalvalidation` и `execution.0014_signalidea`. Результаты ручной проверки создаются отдельно через `validate_signal`.
