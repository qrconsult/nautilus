# Nautilus Unified SaaS App Shell & Redesign Plan

**Goal:** Transform Nautilus from 8 disconnected HTML pages (including the 96KB cluttered `dashboard.html`) into one cohesive, calm, dark-mode quantitative trading SaaS application with a 220px left SaaS sidebar (auto-collapsed to 56px icon rail on `/terminal/` and `/`), landing directly on the Trading Terminal at `http://127.0.0.1:8000/`.

**Design Read:** Calm dark-mode quantitative trading SaaS in a Linear + TradingView aesthetic (`#0b0e14` canvas, `#131722` panels, `#1b202d` elevated surfaces, `#262c3a` hairline borders, `tabular-nums`, Bootstrap Icons, zero emoji clutter).

**Tasks:**
1. **Design System & App Shell (`static/css/nautilus-ds.css`, `templates/base_app.html`):**
   - Unified CSS tokens, typography, cards, tables, forms, badges, and responsive 220px/56px left SaaS sidebar.
   - Sidebar links: `Терминал` (`/`), `Сводка` (`/overview/`), `Сигналы` (`/signals/`), `Carry Radar` (`/carry/`), `Research Gate` (`/research/`), plus clean Release 2/3 roadmap items (`База знаний · Р2`, `MCP Агенты · Р3`) and `Настройки` (`/profile/settings/`).
2. **Routing & Root Entry (`config/urls.py`, `apps/execution/terminal_api.py`):**
   - `GET /` renders `terminal_view` (Trading Terminal immediately on entry).
   - `POST /` delegates to `dashboard_view` so legacy POST tests on `reverse('dashboard')` continue to pass, while `GET /overview/` serves the rebuilt clean SaaS Overview (`dashboard_view`).
   - `terminal_view` passes `'accounts': accounts` and `'account': account` in context (preserving `test_foreign_account_id_cannot_be_selected`).
3. **Terminal Integration (`templates/terminal.html`, `static/css/terminal.css`):**
   - Extend `base_app.html` with `shell_compact=True` (56px icon rail on the left, expandable to 220px).
4. **Rebuild `dashboard.html` (96KB -> calm SaaS Overview) & Unify All Other Pages:**
   - Rebuild `templates/dashboard.html` on `base_app.html` with 4 KPI cards, open positions, active signals, risk/autopilot, system heartbeat, and Kill Switch.
   - Migrate `templates/carry_radar.html`, `templates/research.html`, `templates/signals_desk.html`, `templates/user_settings.html` (fixing broken encoding), `templates/login.html`, `templates/onboarding.html` onto `nautilus-ds.css` & `base_app.html`.
5. **Verification:**
   - `uv run python manage.py check`
   - Full test suite (`apps.decision apps.accounts apps.market_data apps.execution apps.strategies`) — 0 failures.
   - `uv run graphify update .`
