# Выбор уже загруженного тикера — план реализации

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Добавить в левую панель терминала список «Мои тикеры», чтобы выбирать уже загруженную пару одним движением, не набирая её заново в поиске по бирже.

**Architecture:** Нативный `<select>` под полем поиска, заполняется из `state.bootstrap.watchlist` (все активные пары счёта). Выбор вызывает существующий `focusSymbol(symbol)` — тот же путь, что клик по строке списка. Серверная часть не меняется.

**Tech Stack:** Django-шаблон, ванильный JS (`static/js/terminal/app.js`), CSS (`static/css/terminal.css`), тесты Django (`apps/execution/tests_terminal.py`).

**Spec:** `docs/superpowers/specs/2026-12-01-terminal-my-tickers-design.md`

## Global Constraints

- Все динамические строки в `innerHTML` проходят через `escapeHtml()` — правило из шапки `app.js`.
- Никаких новых сетевых запросов: данные берутся из уже загруженного `bootstrap`.
- Ответы и подписи интерфейса — на русском, без иероглифов и emoji.
- Стиль — существующие CSS-переменные (`--bg-canvas`, `--border`, `--text-primary`, `--accent-focus`).
- Не менять поведение поля «+ Добавить тикер» и список тикеров под ним.

## Review Focus

- Счёт с 1001 парой: раскрытие селекта и выбор не должны подвешивать страницу.
- Поллинг раз в минуту перерисовывает панель: выбор и фокус не должны сбрасываться на прежний тикер.
- Пустой список пар: селект скрыт, прежняя подсказка «Нет активных пар» остаётся видимой.
- Удаление текущего тикера: селект не должен оставаться со значением, которого больше нет в списке.
- Символы с двоеточием (`BTC/USDT:USDT`): значение опции не должно ломаться при экранировании.

---

### Task 1: Разметка и стиль селекта «Мои тикеры»

**Files:**
- Modify: `templates/terminal.html:101-106`
- Modify: `static/css/terminal.css:352-368`
- Test: `apps/execution/tests_terminal.py` (класс с `test_saas_shell_pages_render_cleanly`, строка ~518)

**Interfaces:**
- Produces: элемент `#myTickersSelect` внутри `.rail-head`, скрытый по умолчанию (класс `hidden`), плюс обёртка `#myTickersWrap`.

- [ ] **Step 1: Написать падающий тест**

В `apps/execution/tests_terminal.py`, рядом с `test_saas_shell_pages_render_cleanly`, добавить:

```python
    def test_terminal_rail_has_my_tickers_select(self):
        UserTradingProfile.objects.update_or_create(
            user=self.user, defaults={'has_completed_onboarding': True},
        )
        resp = self.client.get(f'/terminal/?account_id={self.account.id}')
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'id="myTickersSelect"')
        self.assertContains(resp, 'Мои тикеры')
```

- [ ] **Step 2: Убедиться, что тест падает**

Run: `python manage.py test apps.execution.tests_terminal.TerminalApiTests.test_terminal_rail_has_my_tickers_select --parallel 1`
Expected: FAIL — `AssertionError: False is not true : Couldn't find 'id="myTickersSelect"'`

- [ ] **Step 3: Добавить разметку**

В `templates/terminal.html` сразу после `</div>` блока `.rail-search-wrap` (строка ~106), перед `.rail-filters`:

```html
                <div id="myTickersWrap" class="rail-mine hidden">
                    <label class="rail-mine-label" for="myTickersSelect">Мои тикеры</label>
                    <select id="myTickersSelect" class="rail-mine-select" aria-label="Выбрать загруженный тикер"></select>
                </div>
```

- [ ] **Step 4: Добавить стиль**

В `static/css/terminal.css` после `.rail-search-icon` (строка ~368):

```css
.rail-mine { margin-top: 6px; }
.rail-mine-label {
    display: block;
    font-size: 10px;
    text-transform: uppercase;
    letter-spacing: 0.06em;
    color: var(--text-muted);
    margin-bottom: 3px;
}
.rail-mine-select {
    width: 100%;
    background: var(--bg-canvas);
    border: 1px solid var(--border);
    border-radius: 8px;
    color: var(--text-primary);
    padding: 6px 8px;
    font-size: 12px;
    outline: none;
}
.rail-mine-select:focus { border-color: var(--accent-focus); }
```

- [ ] **Step 5: Прогнать тест**

Run: `python manage.py test apps.execution.tests_terminal.TerminalApiTests.test_terminal_rail_has_my_tickers_select --parallel 1`
Expected: PASS

- [ ] **Step 6: Коммит**

```bash
git add templates/terminal.html static/css/terminal.css apps/execution/tests_terminal.py
git commit -m "feat(terminal): add My Tickers select markup and styles"
```

---

### Task 2: Заполнение селекта и переключение тикера

**Files:**
- Modify: `static/js/terminal/app.js` (`renderWatchlist` ~364, `bindEvents` ~1265, `focusSymbol` ~1076)
- Test: `apps/execution/tests_terminal.py`

**Interfaces:**
- Consumes: `#myTickersSelect`, `#myTickersWrap` из Task 1; `state.bootstrap.watchlist` (массив объектов с полями `symbol`, `base_asset`); `focusSymbol(symbol)`.
- Produces: `renderMyTickers()` — заполняет селект; обработчик `change` на `#myTickersSelect` вызывает `focusSymbol`.

- [ ] **Step 1: Добавить функцию заполнения**

В `static/js/terminal/app.js` перед `renderWatchlist()`:

```javascript
    /**
     * Заполняет список «Мои тикеры» активными парами счёта.
     * Контрол скрыт, если пар нет: пустой селект только мешает.
     */
    function renderMyTickers() {
        var wrap = $('#myTickersWrap');
        var sel = $('#myTickersSelect');
        if (!wrap || !sel) return;
        var items = toArray((state.bootstrap || {}).watchlist)
            .slice()
            .sort(function (a, b) {
                return String(a.symbol || '').localeCompare(String(b.symbol || ''));
            });
        if (!items.length) {
            sel.innerHTML = '';
            wrap.classList.add('hidden');
            return;
        }
        var html = '';
        items.forEach(function (p) {
            var sym = String(p.symbol || '');
            var selected = sym === state.symbol ? ' selected' : '';
            html += '<option value="' + escapeHtml(sym) + '"' + selected + '>' + escapeHtml(sym) + '</option>';
        });
        sel.innerHTML = html;
        if (!sel.value && items.length) sel.value = String(items[0].symbol || '');
        wrap.classList.remove('hidden');
    }
```

- [ ] **Step 2: Вызвать её из `renderWatchlist()`**

В начале `renderWatchlist()` (сразу после `renderSnapshotStaleBadge();`) добавить строку:

```javascript
        renderMyTickers();
```

- [ ] **Step 3: Добавить обработчик выбора**

В `bindEvents()`, рядом с обработчиком `#accountSelect` (строка ~1355):

```javascript
        var myTickers = $('#myTickersSelect');
        if (myTickers) {
            myTickers.addEventListener('change', function () {
                focusSymbol(this.value);
            });
        }
```

- [ ] **Step 4: Прокрутить к выбранной строке**

В конце `renderWatchlist()`, после установки `host.innerHTML`, добавить прокрутку активной строки в видимую область:

```javascript
        var activeRow = host.querySelector('.watch-row.active');
        if (activeRow && typeof activeRow.scrollIntoView === 'function') {
            activeRow.scrollIntoView({ block: 'nearest' });
        }
```

- [ ] **Step 5: Тест на сквозной путь**

В `apps/execution/tests_terminal.py` добавить проверку, что после добавления пары она попадает в bootstrap, из которого селект заполняется:

```python
    def test_terminal_bootstrap_lists_all_active_pairs_for_my_tickers(self):
        second = TradingPair.objects.create(
            symbol='ETH/USDT:USDT',
            exchange=self.account,
            base_asset='ETH',
            quote_asset='USDT',
            is_active=True,
        )
        inactive = TradingPair.objects.create(
            symbol='SOL/USDT:USDT',
            exchange=self.account,
            base_asset='SOL',
            quote_asset='USDT',
            is_active=False,
        )
        data = self.client.get(f'/api/terminal/bootstrap/?account_id={self.account.id}').json()
        symbols = [row['symbol'] for row in data['watchlist']]
        self.assertIn(self.pair.symbol, symbols)
        self.assertIn(second.symbol, symbols)
        self.assertNotIn(inactive.symbol, symbols)
```

- [ ] **Step 6: Прогнать тесты**

Run: `python manage.py test apps.execution.tests_terminal --parallel 1`
Expected: OK

- [ ] **Step 7: Проверить в браузере**

Открыть `http://127.0.0.1:8000/?account_id=20`, затем `?account_id=1`. На каждом:
- селект «Мои тикеры» виден, содержит все активные пары счёта;
- выбор другого тикера переключает график и подсвечивает строку в списке;
- консоль браузера без ошибок.

- [ ] **Step 8: Коммит**

```bash
git add static/js/terminal/app.js apps/execution/tests_terminal.py
git commit -m "feat(terminal): fill My Tickers select and switch symbol on change"
```
