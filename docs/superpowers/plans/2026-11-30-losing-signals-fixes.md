# Убыточные сигналы: Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** убрать сигналы по парам без пройденного исследования, честно разделить счётчики, переключить режим на активную Studio-стратегию и пересчитать статистику.

**Architecture:** фильтр ResearchGate переносится на момент создания карточки сигнала; сводка исходов расширяется явными счётчиками; режим и пересчёт — операционные действия через существующие сервисы.

**Tech Stack:** Django, SQLite, `ResearchGate`, `SignalOutcomeEvaluator`, `LabJobManager`, management command `reevaluate_outcomes`.

**Spec:** анализ в диалоге 2026-11-30; данные: 140 оценённых сигналов, 136 без бэктеста, WR 17,2%.

## Global Constraints

- Не трогать файлы другого агента (его незакоммиченный `docs/superpowers/specs/2026-11-30-studio-badge-and-all-mode-design.md`).
- ResearchGate уважает `require_research_approval`: если администратор его отключил, фильтр не применяется.
- `NOT_FILLED`, `TRACKING`, `INVALID_RISK` не считаются убыточными сделками.
- Каждая правка кода — с падающим тестом RED→GREEN.

---

### Task 1: ResearchGate перед созданием карточки сигнала

**Files:** Modify `apps/market_data/tasks.py`; Test `apps/execution/tests_signals.py`

- [ ] **Step 1:** failing test — при заблокированном gate карточка не создаётся, уведомление не уходит.
- [ ] **Step 2:** run test, expect FAIL.
- [ ] **Step 3:** implement gate check before `_create_manual_signal_proposal`; existing success test patch gate to allowed.
- [ ] **Step 4:** run tests, expect OK.
- [ ] **Step 5:** commit.

### Task 2: явные счётчики в сводке исходов

**Files:** Modify `apps/execution/outcome_evaluator.py`, `templates/signals_desk.html`; Test `apps/execution/tests_outcomes.py` (create)

- [ ] **Step 1:** failing test — `summarize()` возвращает `rejected_risk_count` и `exec_error_count`.
- [ ] **Step 2:** run test, expect FAIL.
- [ ] **Step 3:** implement counters; вынести их в отдельные ячейки/подписи в UI.
- [ ] **Step 4:** run tests, expect OK.
- [ ] **Step 5:** commit.

### Task 3: режим STUDIO_ACTIVE и walk-forward

**Files:** данные/сервисы, без миграций

- [ ] **Step 1:** проверить текущий `strategy_mode`.
- [ ] **Step 2:** установить `STUDIO_ACTIVE`.
- [ ] **Step 3:** поставить `research_wf` для активной стратегии через `LabJobManager`.
- [ ] **Step 4:** commit при изменении кода; данные фиксировать в отчёте.

### Task 4: пересчёт и сравнение

- [ ] **Step 1:** запустить `manage.py reevaluate_outcomes` (идемпотентно).
- [ ] **Step 2:** снять сводку до/после, записать числа.
- [ ] **Step 3:** полный suite зелёный.
