# NAUTILUS — PHASE B / B2-7 / PAPER: Final Operator Decisions Record

**Дата:** 2026-12-27 | **Автор:** Operator (text below is verbatim) | **Оформление записи:** agent (documentation only — no decision made by the agent)

**Дата и время решения:** [заполнить оператором]
**Оператор:** [подпись оператора]

**Источник листа:** `docs/PHASE_B_OPERATOR_ACCEPTANCE.md` (SHA-256 `FD7D0C70CD032826BC9DB399638B70E88735DE9552767682D4A0B38846EDA83F` после аннотации о записанных решениях).

---

## Decision A — G2 Acceptance: **ACCEPT**

**Operator text (verbatim):**

> ACCEPT G2.
>
> Принимаю результаты G2.1–G2.9 на основании представленных доказательств.
>
> Принимаю G2.10 как технически завершённый в пределах представленных тестов и проверок, с зафиксированными ограничениями.
>
> Приёмка не означает:
> - разрешение на production migrations;
> - разрешение на восстановление или изменение production DB;
> - разрешение на LIVE;
> - разрешение на реальные ордера;
> - разрешение на scheduler activation;
> - разрешение на B3/B4/B5.

**Effect:**
- **G2 → PASSED** (G2.10 closed by this sign-off; G2.1–G2.9 accepted on the evidence in `docs/PHASE_B_FINAL_REPORT.md` §D, with the recorded limitations from `docs/PHASE_B_OPERATOR_ACCEPTANCE.md` §2).
- The six non-authorizations above remain in force; they are not conditional on anything else and are not superseded by this record.

---

## Decision B — B2-7 Acceptance: **ACCEPT**

**Operator text (verbatim):**

> ACCEPT B2-7 IMPLEMENTATION.
>
> Подтверждаю, что интеграция M5 в PortfolioService выполнена в согласованном объёме.
>
> Основание авторизации: моё отдельное разрешение в переписке на интеграцию M5 при сохранении математической спецификации и всех установленных ограничений.
>
> Приёмка подтверждает результат реализации, но не разрешает production deployment.

**Effect:**
- **B2-7 → ACCEPTED** as implemented (`AVAILABLE_METHODS = ('M1','M2','M3','M4','M5')`, `apps/strategies/portfolio_service.py` SHA-256 `044EA9A6…`).
- **Documentation gap closed:** the operator states the authorization basis explicitly — a separate permission in correspondence to integrate M5 while preserving the mathematical specification and all established limitations. This record is the written confirmation that was missing (flagged in `docs/PHASE_B_OPERATOR_ACCEPTANCE.md` §1 and blocker 3).
- Acceptance confirms the implementation result only; **production deployment is NOT authorized**.

---

## Decision C — SQLite Recovery: **DEFERRED**

**Operator text (verbatim):**

> DEFERRED.
>
> Восстановление SQLite пока не разрешаю.
>
> Требуется отдельное решение после оценки потери данных и окончательного выбора процедуры восстановления.

**Effect:**
- **No restore performed and none authorized.** Production `db.sqlite3` remains malformed (`strategies_strategy`, invalid rootpage; mtime 2026-12-26 23:59:26) and untouched.
- Variants 1 (S4.6, recommended), 2 (S4.5) and 3 (no restore) from `docs/PHASE_B_OPERATOR_ACCEPTANCE.md` §4 remain open and available; a new explicit decision is required before any variant is executed.
- The separate decision line on migrations after restore (§4 of the acceptance sheet) is answered by Decision D below: **NOT AUTHORIZED**.

---

## Decision D — Production Migrations: **NOT AUTHORIZED**

**Operator text (verbatim):**

> Любые production migrations требуют отдельного явного разрешения после восстановления и проверки базы данных.

**Effect:**
- Migrations `strategies 0017–0029` and `core 0002` may not be applied to production `db.sqlite3` (or any restored copy) without a separate, explicit operator authorization issued **after** database restoration and verification.
- Disposable/test databases remain unaffected by this restriction (verification runs of Phase B were performed on disposable DBs only).

---

## Resulting status (2026-12-27)

| Item | Status |
|---|---|
| G2 | **PASSED** (with the limitations recorded in the acceptance package §2) |
| B2-7 | **ACCEPTED** (result only; no production deployment) |
| SQLite recovery | **DEFERRED** — production `db.sqlite3` stays corrupt; no restore |
| Production migrations | **NOT AUTHORIZED** (require a separate explicit decision post-restore) |
| LIVE / real orders / scheduler activation / B3 / B4 / B5 | **NOT AUTHORIZED** (never requested; unchanged) |
| PAPER launch | Possible only per `docs/PAPER_LAUNCH_PROCEDURE.md` on a disposable / separately provided database (fail-closed rule §1); production PAPER contour remains non-functional until Decision C |
| Overall | **PHASE B: G2 PASSED / B2-7 ACCEPTED — PRODUCTION CONTOUR BLOCKED BY SQLITE (DEFERRED)** |

**Still open (no agent action until operator decides):**
1. SQLite recovery variant choice (Decision C follow-up).
2. Production migrations after restore and verification (Decision D follow-up).
3. Operator signatures/date in this record and in `docs/PHASE_B_OPERATOR_ACCEPTANCE.md` §2–§4.

**Unchanged prohibitions:** no LIVE, no real orders, no scheduler activation, no heartbeat/lease changes, no `.env` changes, no production DB changes, no Git state changes — regardless of the decisions above.

---

## Source document hashes (recorded at the time of this record)

```
FD7D0C70CD032826BC9DB399638B70E88735DE9552767682D4A0B38846EDA83F  docs/PHASE_B_OPERATOR_ACCEPTANCE.md
C774F8BBA4DFAFF39B32DA458A310895CC152FAE83301BEB4618F66A45BE941C  docs/PHASE_B_FINAL_REPORT.md
492EAE330ECD485921E57156BDA65FE7D1654B0100073E4DE233CEC05CC414BD  docs/PAPER_LAUNCH_PROCEDURE.md
DA8DE3B6B07343C17BF027E4225E9D18A0D775868FE39A313957FBA174479EE9  docs/superpowers/specs/nautilus-phase-b-finalization-readiness.md
4CFE3BF8809585695EDCF577167C1E1A220103410D614386DF03EC8CC604C9BB  docs/superpowers/specs/nautilus-phase-b-b2-operator-decisions-record.md
```

B2-7 implementation report remains terminal-only (orca `term_310798c8-939e-455a-b4b6-d1eb761e6583`, tab `d39ff72e-b4d2-4514-89f7-e20641f87e9c`); no repository file exists to hash.
