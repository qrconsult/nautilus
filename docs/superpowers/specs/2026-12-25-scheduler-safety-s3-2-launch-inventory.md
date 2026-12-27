# Scheduler Safety — S3.2 Read-only Launch Inventory

**Дата:** 2026-12-25  
**Статус:** read-only инвентаризация. Код, API, БД, процессы и настройки не изменялись.  
**Область:** все launch-каналы scheduler и проверка `onchain_dca` на соблюдение lease.

---

## 1. Найденные launch-каналы

| # | Канал | Точка входа | Source / heartbeat | Текущая защита | Вывод |
|---|---|---|---|---|---|
| 1 | Docker Compose `scheduler` | `docker-compose.yml:66-81` → `python manage.py run_scheduler` | `NAUTILUS_SCHEDULER_SOURCE=docker` | Контейнерный `restart: unless-stopped`; lease/safety package не подключён | Production-канал; должен быть enrolled через общий PostgreSQL lease |
| 2 | `scripts/start_dev.ps1` | `scripts/start_dev.ps1:107-113` → `manage.py run_scheduler` | `worker` (default в `Command.handle`) | Нет lease; скрипт убивает свой дочерний процесс в `finally` | Локальный dev-канал; должен проходить через guard |
| 3 | Manual CLI | `manage.py run_scheduler`, `manage.py run_scheduler --once` | `worker` (default) | Нет lease; `--once` выполняет `run_full_cycle(force_secondary=True)` | Должен быть enrolled, включая `--once` |
| 4 | UI-managed external worker | POST `/api/system/services/` `action=start_worker/stop_worker` → `apps/core/scheduler_worker.py:spawn_worker/stop_worker` | `worker` | Launch lock только на spawn; проверки heartbeat/PID; нет lifetime lease | Должен быть переведён на reservation/redeem + ownership stop |
| 5 | Local in-process scheduler | POST `/api/system/services/` `action=start` → `RuntimeServiceManager.start_loop('scheduler')` | `in_app` | In-memory `_state`; `external_scheduler_active()` проверяет heartbeat; нет lease | Должен проходить через общий guard/lease |
| 6 | `ensure_scheduler_running()` | `RuntimeServiceManager.ensure_scheduler_running` | `in_app` | Production-callers в текущем репозитории не найдены (только определение) | Оставить под guard / не допускать обхода при будущем вызове |
| 7 | LabJob `scheduler_once` | POST lab jobs → `apps/strategies/lab_jobs.py:_execute_scheduler_once` | `in_app` через прямой `run_market_data_scheduler()` | Проверяет только `external_scheduler_active()` (heartbeat + source); lease нет; staff-only | **Скрытый production-канал**, обязательно enrolled до S4 |
| 8 | Прямой вызов `run_market_data_scheduler()` | `apps/core/runtime_manager.py:79`; `apps/market_data/management/commands/run_scheduler.py:124`; `apps/strategies/lab_jobs.py:386` | зависит от вызывающего | Внутренняя функция цикла; lease должна брать внешняя enrolled entrypoint | Проверять при интеграции: новых production-вызовов вне guard быть не должно |

### Дополнительные факты

- `run_full_cycle()` вызывается в `run_scheduler.py` из `Command.handle` и APScheduler job; других production-вызовов не найдено.
- `spawn_worker()` вызывается только из `mvp_views.py` (API); `stop_worker()` — только оттуда же.
- `start_loop('scheduler')` вызывается из `RuntimeServiceManager.ensure_scheduler_running()` и API path (`mvp_views.py`); `ensure_scheduler_running` в production-коде не вызывается.
- Старые документация/README/`docs` описывают ручной `run_scheduler`, `start_dev.ps1`, Docker `scheduler` и локальный запуск; они не являются кодом, но подтверждают существование всех перечисленных каналов.
- Внешние ОС-каналы (Windows Task Scheduler, systemd, cron, ручные shell-команды, старые Docker images) репозиторием не управляются и требуют отдельного эксплуатационного подтверждения перед enrollment.

---

## 2. Проверка `onchain_dca`

`apps/market_data/management/commands/run_scheduler.py:145-147` вызывает:

```python
load_cached_onchain_snapshot(trigger_async_refresh=True)
```

В `apps/market_data/onchain_dca.py`:

- `load_cached_onchain_snapshot()` при устаревшем кэше создаёт daemon-thread `dca-pifagor-onchain-refresh` (`lines 374-379`);
- фоновая функция `refresh_onchain_snapshot(force=True)` выполняет сетевые запросы CoinMetrics/BGeometrics/Mempool и пишет `memory/knowledge/dca_pifagor_onchain.json` через tmp + `os.replace` (`lines 274-279, 282-338`);
- ссылок на `lease`/`scheduler_safety` в `onchain_dca.py` нет;
- поток может пережить завершение цикла, потерю lease или остановку scheduler;
- тот же `load_cached_onchain_snapshot(trigger_async_refresh=True)` вызывается также из web-path `apps/market_data/indicators.py:649` и использует общий disk cache/daemon-thread; это не создаёт отдельный scheduler, но подтверждает, что lease-unaware refresh не изолирован только внутри worker.

**Вывод:** `onchain_dca` **не соблюдает lease** и является lease-unaware фоновым side effect. До S4 необходимо:

1. привязать фоновый refresh к lease handle (проверка перед network/write и отказ от записи при `lease_lost`/`suspected`), либо
2. запретить/сделать синхронным запуск refresh из scheduler отдельным согласованным решением; либо
3. вынести refresh из scheduler-контура.

---

## 3. Блокеры и риски для S4

1. **Все каналы сейчас вне `scheduler_safety`** — `enrollment_complete` в production не включался и не должен включаться до интеграции всех каналов.
2. **LabJob `scheduler_once`** — прямой вызов цикла без lease; может конкурировать с local in-process scheduler или обойти stale/unknown защиту.
3. **`onchain_dca` daemon thread** — не lease-aware, может писать кэш/ходить в сеть после потери lease.
4. **Смешанная топология** — Docker Compose использует PostgreSQL/TimescaleDB; локальный host может использовать SQLite. Без deployment guard возможны два независимых lease-домена и два scheduler. После S3.1 PostgreSQL backend готов технически, но topology guard/конфигурация ещё не внедрены.
5. **Внешние каналы вне репозитория** — старые скрипты/образы/ОС-планировщики не видны из кода; enrollment требует операционной проверки.
6. **`ensure_scheduler_running`** — сейчас не вызывается в production-коде, но остаётся потенциальным обходом; при интеграции должен использовать тот же guard.
7. **`run_scheduler --once`** — должен захватывать lease и не выполнять цикл при `UNKNOWN/STALE/CONFLICT`.
8. **Heartbeat-only проверки** в существующих каналах (`external_scheduler_active`, UI) не заменяют authority lease; интеграция должна использовать единый effective state.

---

## 4. Рекомендация по этапам

- **S3.2:** инвентаризация выполнена; необходимо эксплуатационно подтвердить отсутствие внешних launch-каналов вне репозитория.
- **S4:** **NO-GO** до:
  1. интеграции guard/lease во все каналы таблицы §1 (включая LabJob `scheduler_once` и `--once`);
  2. решения по `onchain_dca`;
  3. deployment guard для SQLite/PostgreSQL/Docker-топологии;
  4. операционного подтверждения enrollment и очистки legacy;
  5. закрытия оставшихся рисков `lease.py` (см. отдельный code review).

Изменений production-кода, миграций, процессов и существующих незакоммиченных файлов в рамках S3.2 не выполнялось.
