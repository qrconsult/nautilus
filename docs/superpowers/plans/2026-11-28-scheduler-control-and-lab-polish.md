# Scheduler Control And Lab Polish Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Дать администратору кнопки разового обновления данных и управления внешним `run_scheduler` на `/signals/`, затем разобрать безопасные отложенные мелочи предыдущего проекта.

**Architecture:** Разовый цикл переиспользует `LabJob` (`kind='scheduler_once'`) и не запускает непрерывный поток в вебе. Внешний воркер запускается отдельным detached-процессом через новый модуль `apps/core/scheduler_worker.py`, состояние подтверждается heartbeat и PID-файлом; стоп доступен только для воркера, запущенного из UI. `resolver.py`, `terminal_api.py`, `apps/decision/*` не трогаются.

**Tech Stack:** Django 5 / Python 3.13, SQLite ORM, `subprocess.Popen` (detached), `LabJob` queue, `nautilus-ds.css`, `window.NautilusHTTP.fetchJson`.

**Spec:** `docs/superpowers/specs/2026-11-28-scheduler-control-and-lab-polish-design.md`

## Global Constraints

- Не возвращать `ensure_scheduler_running()` в HTTP-вьюхи (`signals_desk_view`, `dashboard_view`, `api_signals_live_view`) — это отменяет spec 2026-11-27.
- Не добавлять внешние зависимости (никакого `psutil`). Все тексты на русском, без эмодзи и иероглифов.
- Запуск/остановка воркера и `scheduler_once` — только для `is_staff`. Остальные `kind` LabJob остаются доступными авторизованным пользователям.
- Heartbeat живого внешнего воркера: `source in ('docker','worker')` и возраст <= 15 мин (`RuntimeServiceManager.external_scheduler_active()`).
- Разовый цикл не должен запускаться, пока жив внешний воркер: 409 и скрытая/неактивная кнопка.
- Не убивать процесс, PID которого не совпадает с PID в heartbeat или для которого нет PID-файла UI.
- Новые пользовательские элементы — в стиле `nautilus-ds.css`; JSON-контракты `isoformat()` / `'%H:%M:%S UTC'` не меняются, для показа передаются отдельные `*_display`-поля.

## Review Focus

1. Двойной клик по «Включить авто-сканер» не должен создать второй воркер — тест в задаче 2 проверяет 409 при свежем PID-файле.
2. `scheduler_once` при активном воркере возвращает 409 и не пишет heartbeat — тест в задаче 1.
3. Попытка остановить Docker/legacy-воркер (нет PID-файла или PID не совпадает) не убивает процесс и возвращает 409 — тест в задаче 2.
4. Не-staff не может поставить `scheduler_once` через `/api/lab/jobs/` и не может дернуть `start_worker`/`stop_worker` — тесты в задачах 1 и 2.
5. После успешной остановки зелёный бейдж «авто-сканер активен» не залипает — тест в задаче 2 проверяет `source='stopped'` в heartbeat.

---

### Task 1: Разовый цикл `scheduler_once`

**Files:**
- Modify: `apps/strategies/models.py:359-372` (`KIND_CHOICES`)
- Create: `apps/strategies/migrations/0012_labjob_scheduler_once.py`
- Modify: `apps/strategies/lab_jobs.py:18, 171-178`
- Modify: `apps/strategies/lab_api.py:44-72`
- Test: `apps/strategies/tests_lab_jobs.py`, `apps/execution/tests_mvp.py`

**Interfaces:**
- Consumes: `RuntimeServiceManager.external_scheduler_active() -> bool`; `run_market_data_scheduler() -> int`; `SystemHeartbeat(name='market_data_scheduler')` с `details`.
- Produces: `kind='scheduler_once'` в `KINDS`/`KIND_CHOICES`; `LabJobManager._execute_scheduler_once(job) -> dict` с ключами `ok, updated, signals, carry_opened`.

- [ ] **Step 1: Write the failing test**

```python
def test_scheduler_once_rejected_while_external_worker_active(self):
    # patch external_scheduler_active -> True
    resp = self.client.post('/api/lab/jobs/', data=json.dumps({
        'action': 'enqueue', 'kind': 'scheduler_once', 'account_id': self.account.id,
        'params': {},
    }), content_type='application/json')
    self.assertEqual(resp.status_code, 409)
```

Add `test_scheduler_once_is_staff_only`: non-staff POST with the same payload -> 403.

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv\Scripts\python.exe manage.py test apps.strategies.tests_lab_jobs apps.execution.tests_mvp -v 2`
Expected: FAIL — `scheduler_once` unknown / no 409 / no 403.

- [ ] **Step 3: Реализовать kind, executor и проверки**

Добавить `scheduler_once` в `KINDS`, `LabJob.KIND_CHOICES` и миграцию `AlterField`. В `lab_api.py` после проверки `kind` добавить: если `kind == 'scheduler_once' and not request.user.is_staff` → 403; если для этого `kind` активен внешний воркер → 409. В `lab_jobs.py` добавить dispatch и `_execute_scheduler_once`: повторно проверить `external_scheduler_active()` (fail closed), вызвать `run_market_data_scheduler()`, прочитать счётчики из `SystemHeartbeat.details` после цикла, вернуть сводку.

- [ ] **Step 4: Run tests and migration check**

Run: `.venv\Scripts\python.exe manage.py test apps.strategies.tests_lab_jobs apps.execution.tests_mvp -v 2 && .venv\Scripts\python.exe manage.py makemigrations --check --dry-run`
Expected: PASS; after generating `0012_labjob_scheduler_once.py` — `No changes detected`.

- [ ] **Step 5: Commit**

`git add apps/strategies/models.py apps/strategies/migrations apps/strategies/lab_jobs.py apps/strategies/lab_api.py apps/strategies/tests_lab_jobs.py apps/execution/tests_mvp.py && git commit -m "feat(lab): add scheduler_once job with staff and worker guards"`

---

### Task 2: Управление внешним воркером

**Files:**
- Create: `apps/core/scheduler_worker.py`
- Modify: `apps/execution/mvp_views.py` (`api_system_services`, actions `start_worker`/`stop_worker`)
- Modify: `apps/execution/tests_mvp.py`
- Create/append log target: `logs/scheduler_web_launch.log` (создаётся при запуске, не коммитится)

**Interfaces:**
- Consumes: `RuntimeServiceManager.external_scheduler_active()`, `SystemHeartbeat(name='market_data_scheduler').details['pid']`, `settings.BASE_DIR`.
- Produces:
  - `spawn_worker() -> dict` = `{'pid': int, 'started_at': iso, 'status': 'starting'}`, raises `RuntimeError('already active')`;
  - `stop_worker() -> dict` = `{'stopped': True, 'pid': int}`;
  - `read_launch() -> dict | None`; `pid_alive(pid: int) -> bool`.
  - API: POST `/api/system/services/`, `service='scheduler'`, `action='start_worker'|'stop_worker'`.

- [ ] **Step 1: Write the failing tests**

```python
def test_second_spawn_is_rejected(self):
    with patch('apps.core.scheduler_worker.pid_alive', return_value=True), \
         patch('apps.core.scheduler_worker.subprocess.Popen') as popen:
        spawn_worker()
        with self.assertRaises(RuntimeError):
            spawn_worker()
    self.assertEqual(popen.call_count, 1)

def test_stop_foreign_worker_is_rejected(self):
    # heartbeat pid=999, no launch record
    resp = self.client.post('/api/system/services/', data=json.dumps({
        'service': 'scheduler', 'action': 'stop_worker'}), content_type='application/json')
    self.assertEqual(resp.status_code, 409)
```

Add `test_stop_marks_heartbeat_stopped`: after stop, heartbeat `details['source'] == 'stopped'` and `external_scheduler_active()` is False.

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv\Scripts\python.exe manage.py test apps.execution.tests_mvp -v 2`
Expected: FAIL — module/actions absent.

- [ ] **Step 3: Реализовать менеджер процесса и API**

`apps/core/scheduler_worker.py`: PID-файл `memory/scheduler_worker.json` с `pid`/`started_at`; `spawn_worker()` проверяет `read_launch()` (запись моложе 60 с) и `external_scheduler_active()`, затем `Popen([sys.executable,'manage.py','run_scheduler'], cwd=BASE_DIR, env={**os.environ,'NAUTILUS_SCHEDULER_SOURCE':'worker'}, stdout/stderr в `logs/scheduler_web_launch.log`, detached-флаги по платформе)`. `stop_worker()` требует совпадения PID из файла и heartbeat, живости PID, затем завершает процесс (`os.kill`/`taskkill`), пишет heartbeat `source='stopped'` с `pid=None` и удаляет PID-файл.
В `api_system_services` добавить оба action только для `service='scheduler'`; staff-проверка уже есть в начале функции. Ответы: `{'ok': True, 'pid': ..., 'status': 'starting'}` / `{'ok': True, 'stopped': True, 'pid': ...}`; 409 с русским текстом при уже активном/чужом воркере.

- [ ] **Step 4: Run test to verify it passes**

Run: `.venv\Scripts\python.exe manage.py test apps.execution.tests_mvp -v 2`
Expected: PASS.

- [ ] **Step 5: Commit**

`git add apps/core/scheduler_worker.py apps/execution/mvp_views.py apps/execution/tests_mvp.py && git commit -m "feat(signals): add staff controls for external scheduler worker"`

---

### Task 3: Кнопки и статусы на `/signals/`

**Files:**
- Modify: `apps/execution/views.py:2112-2157` (контекст), `apps/execution/views.py:599-604` (dashboard-контекст при необходимости)
- Modify: `templates/signals_desk.html:210-225, 1251-1548`
- Modify: `apps/execution/tests_signals.py:800-820`

**Interfaces:**
- Consumes: Task 1 (`kind='scheduler_once'`), Task 2 (`start_worker`/`stop_worker`), `RuntimeServiceManager.external_scheduler_active()`.
- Produces: контекст `worker_managed: bool`, `worker_active: bool`, `worker_pid: int | None`, `data_as_of_display: str | None`; кнопки `#btnRefreshNow`, `#btnWorkerToggle`, блок `#workerStatus`.

- [ ] **Step 1: Write the failing test**

```python
def test_signals_page_shows_worker_buttons_for_staff(self):
    self.user.is_staff = True; self.user.save(update_fields=['is_staff'])
    resp = self.client.get('/signals/?account_id=1&radar_tf=ALL&radar_strategy=AUTO')
    self.assertContains(resp, 'btnRefreshNow')
    self.assertContains(resp, 'btnWorkerToggle')
    self.assertTrue(resp.context['worker_managed'] in (True, False))
```

Also: non-staff GET must not contain `btnWorkerToggle`.

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv\Scripts\python.exe manage.py test apps.execution.tests_signals -v 2`
Expected: FAIL.

- [ ] **Step 3: Сверстать кнопки и статусы**

В `signals_desk_view` добавить в контекст `worker_active`, `worker_managed` (PID-файл из Task 2 и совпадение с heartbeat), `worker_pid`, `data_as_of_display` (локальное время для баннера; исходный ISO-формат не трогать). В шаблоне рядом с бейджами показать кнопки только staff; при активном управляемом воркере — «Выключить авто-сканер», иначе «Включить авто-сканер»; для внешнего неуправляемого воркера — бейдж «внешний воркер» без кнопки. Текстовую подсказку про `scripts\start_dev.ps1` оставить мелким вторичным текстом.

- [ ] **Step 4: Добавить JS-опрос**

В `extra_js`: «Обновить данные сейчас» → POST `/api/lab/jobs/` с `kind='scheduler_once'`, затем опрос `/api/lab/jobs/?job_id=…` и однократное обновление статуса; «Включить/Выключить» → POST `/api/system/services/`, затем опрос `/api/system/services/` до свежего heartbeat (до 6 мин) с отображением прогресса. Ошибки 403/409 показывать текстом в `#workerStatus`. Использовать `NautilusHTTP.fetchJson`.

- [ ] **Step 5: Run test to verify it passes**

Run: `.venv\Scripts\python.exe manage.py test apps.execution.tests_signals -v 2`
Expected: PASS; legacy assertion про `scripts\start_dev.ps1` обновлена на новую подпись.

- [ ] **Step 6: Commit**

`git add apps/execution/views.py templates/signals_desk.html apps/execution/tests_signals.py && git commit -m "feat(signals): add refresh and worker toggle buttons"`

---

### Task 4: Безопасный пакет отложенных мелочей (backend)

**Files:**
- Modify: `apps/strategies/lab_jobs.py` (валидация `params_json` до dispatch; `user_id` обязательный)
- Modify: `apps/strategies/studio.py` (`arbiter=None` в early return)
- Modify: `apps/execution/tests_cross_page_qa.py` (убрать patches неиспользуемого `CarryAnalyzer`, переписать проверку гейта на `config_hash`)
- Modify: `apps/execution/views.py` (`age_days = max(0, age_days)`, `data_as_of_display`)
- Test: `apps/strategies/tests_lab_jobs.py`, `apps/strategies/tests_studio.py`, `apps/execution/tests_cross_page_qa.py`

**Interfaces:**
- Consumes: всё из задач 1–3.
- Produces: `LabJobManager.enqueue_or_reuse(*, kind, account, pair=None, params, user_id) -> tuple[LabJob, bool]` (без default `user_id`).

- [ ] **Step 1: Write the failing tests**

```python
def test_enqueue_requires_user_id(self):
    with self.assertRaises(TypeError):
        LabJobManager.enqueue_or_reuse(kind='carry_scan', account=self.account, params={})

def test_age_days_never_negative(self):
    # create BacktestResult with data_end in the future
    self.assertGreaterEqual(resp.context['results'][0]['age_days'], 0)
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv\Scripts\python.exe manage.py test apps.strategies.tests_lab_jobs apps.execution.tests_cross_page_qa -v 2`
Expected: FAIL.

- [ ] **Step 3: Implementing the minimal changes**

Сделать `user_id` обязательным параметром (все текущие вызовы уже передают), поднять валидацию `params_json` до dispatch в `_execute`, добавить `arbiter=None` в early-return `evaluate_live`, зажать `age_days`, убрать мёртвые patches и переписать legacy-проверку гейта на хэш. Не трогать best-effort single-flight, 500-лимит, неатомарный импорт `studio.json`.

- [ ] **Step 4: Run test to verify it passes**

Run: `.venv\Scripts\python.exe manage.py test apps.strategies.tests_lab_jobs apps.strategies.tests_studio apps.execution.tests_cross_page_qa -v 2`
Expected: PASS.

- [ ] **Step 5: Commit**

`git add apps/strategies/lab_jobs.py apps/strategies/studio.py apps/execution/views.py apps/execution/tests_cross_page_qa.py apps/strategies/tests_lab_jobs.py apps/strategies/tests_studio.py && git commit -m "fix(lab): apply safe deferred hygiene fixes"`

---

### Task 5: Безопасный пакет отложенных мелочей (UI)

**Files:**
- Modify: `templates/carry_radar.html` (подпись KPI «Модель капитала», локальное время, убрать полный UUID)
- Modify: `templates/strategies_studio.html` (скрыть статус-карту от не-staff, терминальный guard polling)
- Modify: `templates/research.html` (использовать `*_display` для давности)
- Modify: `apps/execution/tests_cross_page_qa.py`, `apps/execution/tests_mvp.py`
- Modify: `apps/strategies/arbitrage.py` (удалить неиспользуемый `get_cached_scan()`), `apps/strategies/tests_arbitrage.py`

**Interfaces:**
- Consumes: `data_as_of_display` из задачи 3/4.
- Produces: стабильные подписи и отображение времени; публичные JSON-контракты не меняются.

- [ ] **Step 1: Write the failing test**

```python
def test_non_staff_does_not_see_studio_job_card(self):
    resp = self.client.get('/strategies/?account_id=1')
    self.assertNotContains(resp, 'job-progress')
```

- [ ] **Step 2: Run test to verify it fails**

Run: `.venv\Scripts\python.exe manage.py test apps.execution.tests_cross_page_qa -v 2`
Expected: FAIL.

- [ ] **Step 3: Внести UI-правки**

Скрыть карту статуса Studio от не-staff; добавить терминальный guard и таймаут в polling (остановка интервала на терминальном статусе и при уходе со страницы); подписать KPI carry как «доля первой пары»; показывать локальное время через `*_display`, не меняя ISO в API; убрать мёртвый `get_cached_scan()` и его тесты.

- [ ] **Step 4: Run test to verify it passes**

Run: `.venv\Scripts\python.exe manage.py test apps.execution.tests_cross_page_qa apps.execution.tests_mvp apps.strategies.tests_arbitrage -v 2`
Expected: PASS.

- [ ] **Step 5: Commit**

`git add templates/ apps/strategies/arbitrage.py apps/strategies/tests_arbitrage.py apps/execution/tests_cross_page_qa.py apps/execution/tests_mvp.py && git commit -m "fix(lab): apply safe deferred UI fixes"`

---

### Task 6: Финальная верификация

**Files:** нет новых.

- [ ] **Step 1: Полный suite**

Run: `.venv\Scripts\python.exe manage.py test apps.accounts apps.strategies apps.execution apps.market_data apps.decision apps.core -v 1`
Expected: PASS (447+ tests).

- [ ] **Step 2: Миграции**

Run: `.venv\Scripts\python.exe manage.py makemigrations --check --dry-run`
Expected: `No changes detected` (после единственной ожидаемой миграции из задачи 1).

- [ ] **Step 3: Живая проверка в Orca**

Открыть `/signals/?account_id=1&radar_tf=ALL&radar_strategy=AUTO&side_filter=BOTH` под `admin/admin`: кнопки видны только staff, разовое обновление создаёт `LabJob`, воркер включается/выключается, бейдж меняет состояние без устаревшего зелёного.

- [ ] **Step 4: Проверка границ изменений**

Убедиться, что `resolver.py`, `terminal_api.py`, `apps/decision/*` не изменены, а `ensure_scheduler_running` не вызывается из HTTP-вьюх.

---

## Self-review

- Spec §1–3 (причины, цели, ограничения) — Global Constraints и Review Focus.
- Spec §4 (варианты) — Architecture.
- Spec §5 (разовый цикл, кнопки, стоп, состояния) — задачи 1–3.
- Spec §6 (мелочи) — задачи 4–5; осознанно оставленные пункты перечислены в spec и не включены в план.
- Spec §7 (проверка) — задача 6.
- Spec §8 (уточнения builder-check) — задачи 1–4.
- Непокрытых требований нет.
