# Хвосты Nautilus — 07.12.2026

План: [[plan.md]]. Каждый пункт закрывается только с записанным результатом проверки.

- [x] 1. Отправить `e346276` в `origin` (`HEAD == origin/master == e346276`, расхождение 0).
- [x] 2. Посчитать точное число теневых вердиктов и записать (`SignalVerdict` всего 305: `APPROVE=40`, `REJECT=255`, `UNAVAILABLE=10`; на счёте 20 `Research` — 44 вердикта: `APPROVE=11`, `REJECT=29`, `UNAVAILABLE=4`; теневая сводка набора: `rejected_finished=11 / 30`, `approved_finished=6`, `rejected_pf=0.78`, `approved_pf=0.24`, `reject_share=0.72`, `alarm=True`).
- [x] 3. Перемерить задержку эмбеддингов (`nvidia/nemotron-3.5-embed-8b`, timeout 60 с): `0.93 s`, `ok=True`, `dim=4096`; деградация стабилизировалась, П15 перенесена в решённые.
- [x] 4. Проверить задачи Базы знаний через Django Client / API (Orca в CLI недоступна): `KnowledgeSyncJob` 24 (`DONE=11`, `FAILED=13` старые не трогались, последние 3 `DONE 100%`), `GET /knowledge/` 200, `GET /api/knowledge/jobs/` 200 (`ok=True`, 5 задач).
- [x] 5. Сформулировать вариант B (`N=776`) и последствия: по `BacktestResult` 4/1827 (37 `approved_for_live`) -> 1/1839 (`approved_for_live=1`); по 12 связкам 4/12 -> 1/12 (`BTC/USDT:USDT trend_breakout 1d`, DSR `0.9682`).
- [x] 6. Падающий тест на множественную поправку в гейте (`apps/strategies/tests_dsr.py`, подтверждён RED `ModuleNotFoundError: apps.strategies.dsr`).
- [x] 7. Реализация (`apps/strategies/dsr.py`, `models.py` + миграция `0015`, `backtest.py`, `gate.py`, `pair_rotation.py`, `views.py`, `templates/research.html`, `lab_jobs.py`, `run_backtest.py`, `scripts/run_*.py`, `math_audit.py`, `audit_math.py`) + пересчёт 12 связок.
- [x] 8. Сверить гейт с `manage.py audit_math --out docs/MATH_AUDIT_2026-12-07.md`: 12/12 совпадение `dsr_campaign` с `deflated_sharpe_multiplicity` в БД, расхождений 0, число строк `BacktestResult` до/после `audit_math`: 1839 -> 1839.
- [x] 9. Обновить Obsidian и закоммитить изменения.

## Checkpoint 1 (после 1–4)
- [x] Внешние хвосты закрыты с точными замерами.

## Checkpoint 2 (после 5–8)
- [x] `manage.py check` чистый, `apps.strategies` (252 OK) и `apps.execution.tests` (73 OK) зелёные, гейт и аудит согласованы.
