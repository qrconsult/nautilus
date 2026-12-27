# Signal Review Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Две вкладки сигналов, проверка выбранной идеи в Advisor и измерение результатов.

**Architecture:** Сервер сопоставляет снимки радара и карточки, сохраняет исходное состояние идеи и отдельно протоколирует проверки. Обе вкладки и Advisor используют один идентификатор идеи с проверкой владельца.

**Tech Stack:** Python, Django, существующие шаблоны и JavaScript.

**Spec:** [Согласованное поведение](../specs/2026-12-22-signal-review-design.md)

## Global Constraints

Сохранить навигацию, настройки аккаунта и LIVE. Не создавать заявки из наблюдений. Провайдер AI вызывается только по действию пользователя. Тесты на изолированной БД с подменой внешних сервисов. Не включать чужие изменения из рабочей копии в коммиты.

## Review Focus

- При пустом WATCHLIST радар доступен отдельно, даже если карточек нет.
- Одна пара с разными таймфреймами не сливается в один сигнал.
- Отключённая проверка LIVE не является подтверждением статистики.
- По чужому идентификатору нельзя получить условия или ответ.
- Повторные и запоздалые проверки не искажают статистику.

---

### 1. Подтверждение условий

Файлы: `apps/strategies/{services,resolver,gate}.py`, `apps/execution/signal_review.py`, `apps/execution/tests_signal_review.py`.

- [ ] Написать `EligibilityTests`: `assertEqual(signal['timeframe'], '12h')` для LONG и SHORT Triple SuperTrend; `assertFalse(decision.allowed)` для чужого ТФ, несовпавших или отсутствующих параметров, отключённого gate без статистики; `assertTrue(decision.allowed)` при точном совпадении и свежем результате.
- [ ] Выполнить `.venv/Scripts/python.exe manage.py test apps.execution.tests_signal_review.EligibilityTests`, подтвердить падение.
- [ ] Передать фактический ТФ и параметры из движка через резолвер. Реализовать `classify_signal(pair, signal: dict, result, settings) -> GateDecision`. Проверять последний результат по паре, ключу стратегии и ТФ, Studio по config_hash. Сверять параметры входа и выхода, включая лимит удержания. Последний набор walk-forward не выдавать за проверенный на всех окнах: при расхождении наборов требовать отдельной валидации фиксированной конфигурации. Не менять решения LIVE.
- [ ] Повторить тесты и `apps.strategies.tests.ResearchGateTests`; ожидать OK. Зафиксировать только свои изменения.

### 2. Снимки и две вкладки

Файлы: `apps/execution/{models,signal_review,views,tests_signal_review}.py`, новая миграция `apps/execution/migrations/`, `templates/signals_desk.html`.

- [ ] `DeskTests`: `assertEqual(TradeProposal.objects.count(), 0)` после показа радара без WATCHLIST; `assertEqual(len(observed), 2)` для дубля и другого ТФ; проверить отсутствие исполнения, причину, пустую основную вкладку и исключение просроченных идей.
- [ ] Запустить `.venv/Scripts/python.exe manage.py test apps.execution.tests_signal_review.DeskTests`, проверить красный результат.
- [ ] Добавить `SignalIdea` с уникальностью по аккаунту, паре, стратегии, ТФ, стороне и времени исходного сигнала, снимком уровней, параметров, источником, сроком, причиной и исходной группой. Не использовать текущее время вместо отсутствующей метки сигнала. Для неполной идеи использовать стабильный ID источника и исключить её из сравнения.
- [ ] `build_signal_lists(account, proposals, radar_rows, now) -> dict` пакетно загрузить результаты, объединить дубли с приоритетом карточки, сохранить снимок при первом появлении без перезаписи. Вызывать до ограничения выдачи и независимо от выбора вкладки. Не инициировать сканирование при переключении. Исключить обход через массовое оформление наблюдений.
- [ ] В `signals_desk_view` и шаблоне вывести вкладки со счётчиками и причинами, сохранить фильтры и активную вкладку при обновлении. Проверить тесты и `apps.execution.tests_signals`; ожидать OK. Зафиксировать изменения отдельно.

### 3. Проверка в Advisor

Файлы: `apps/execution/{models,mvp_views,tests_signal_review}.py`, новая миграция, `apps/decision/advisor.py`, `templates/{signals_desk,advisor}.html`.

- [ ] `AdvisorTests`: `assertEqual(response.status_code, 404)` для чужого аккаунта, `provider.assert_not_called()` при GET; проверить выбор точного сигнала за пределами последних 12 карточек, возврат, повторную отправку и истечение срока.
- [ ] Выполнить `.venv/Scripts/python.exe manage.py test apps.execution.tests_signal_review.AdvisorTests`, подтвердить падение.
- [ ] Добавить `SignalReview` со ссылкой на идею и пользователя, временем запроса и ответа, ценой проверки, текстом и вердиктом. `get_review_idea(user, account, idea_id) -> SignalIdea` проверяет доступ на GET и POST. Передавать серверный снимок в контекст Advisor отдельно от общего списка. Различать «Подтверждает», «Ждать», «Отклоняет», «Нет заключения». Ошибки провайдера не считать отказом от идеи.
- [ ] Вывести «Проверить в Advisor», исходные уровни, текущую цену с отметкой времени, возврат по внутренней ссылке на вкладку и якорь. Если идея исчезла, показать сохранённый снимок без действий. Тесты Advisor и `apps.decision.tests_advisor` должны пройти. Зафиксировать изменения.

### 4. Сравнение исходов и проверка интерфейса

Файлы: `apps/execution/{signal_review,outcome_evaluator,tests_signal_review,views}.py`, `templates/signals_desk.html`.

- [ ] `OutcomeTests`: для +2R и −1R, повтора, пропуска данных и неисполненного входа проверить `assertEqual(stats['n'], 2)`, `assertEqual(stats['win_rate'], 0.5)`, `assertEqual(stats['mean_r'], 0.5)`. Проверка после входа исключается из оценки AI.
- [ ] Запустить `.venv/Scripts/python.exe manage.py test apps.execution.tests_signal_review.OutcomeTests`, подтвердить падение.
- [ ] Выделить общий расчёт симуляции без записи TradeProposal. `summarize_ideas(ideas) -> dict` сравнивает обе исходные группы и первые своевременные вердикты по одной идее. Показывать число наблюдений, долю положительного чистого PnL, среднее R, учтённые комиссии и проскальзывание, пропуски, незавершённые входы и ограничения учёта funding. Реальные позиции считать отдельно.
- [ ] Запустить `.venv/Scripts/python.exe manage.py test apps.execution.tests_signal_review apps.execution.tests_outcomes apps.execution.tests_signals apps.decision.tests_advisor apps.strategies.tests.ResearchGateTests` и `manage.py check`. Проверить браузером обе вкладки, обновление, переход и возврат на узком и широком экране. Проверить diff и отсутствие изменений LIVE. Зафиксировать результаты и свои изменения.
