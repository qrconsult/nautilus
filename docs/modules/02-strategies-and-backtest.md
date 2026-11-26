# Модуль 2: Стратегии, Strategy Studio, Сигналы и Бэктестинг

**Основные файлы:**
- `apps/strategies/studio.py` — движок Strategy Studio (конструктор правил, ансамбль, мгновенный бэктест)
- `apps/strategies/services.py` — встроенные стратегии (`TripleSuperTrendStrategy`, `ModerateTrendStrategy`, `FundingOISqueezeStrategy`, `build_trailing_ladder`)
- `apps/strategies/backtest.py` — Walk-Forward OOS движок (`BacktestEngine`)
- `apps/strategies/gate.py` — допуск стратегий к LIVE (`ResearchGate`)
- `apps/strategies/carry.py` — `CarryAnalyzer` (Funding/Basis Carry Radar)
- `templates/strategies_studio.html`, `templates/signals_desk.html`, `templates/research.html`, `templates/carry_radar.html`

---

## 1. Strategy Studio (`/strategies/`)
Визуальный конструктор собственных стратегий и ансамблей без правки кода (хранится в `memory/strategies/studio.json`):
- **Встроенные пресеты:**
  1. `Triple SuperTrend + EMA200 (4h)`
  2. `Отскок Bollinger + RSI (1h)`
  3. `Ансамбль «НейроБОГ» (3 из 5 + RAG)`
- **Настраиваемые параметры:** таймфрейм (`15m / 1h / 4h / 1d`), порог голосования ансамбля (`min_votes`: вход при совпадении `N` из `M` правил), тип стоп-лосса (`ATR × множитель` или фиксированный `%`), `Take-Profit (R)` и шаг ступенчатого трейлинга (`trailing_step_r`).
- **7 подключаемых блоков правил:**
  - `EMA Тренд` (настраиваемый период)
  - `SuperTrend` (период и множитель)
  - `RSI Зоны` (перепроданность / перекупленность)
  - `WaveTrend (WT1 / WT2)`
  - `Donchian Пробой`
  - `Bollinger Отскок`
  - `ИИ-Арбитр (RAG + Новости)` как фильтр риска
- **Мгновенная проверка:** кнопка **«Проверить (Сигнал + Бэктест)»** рассчитывает текущий сигнал с расшифровкой голоса каждого правила и прогоняет бэктест по закрытым свечам с учётом комиссий (`0.05%` на сторону) и ступенчатого трейлинга (`Net Return %`, `Winrate %`, `Max DD %`, `Profit Factor`, `Avg R`, таблица последних сделок).

---

## 2. Пульт Сигналов (`/signals/`)
Выделенный экран ручной торговли по сигналам **без API-ключей**:
- Автоматический расчёт объёма позиции (`$`, `qty`) от депозита и процента риска на сделку через `ExecutionEngine.calculate_position_size` (округление `ROUND_DOWN`).
- Ступенчатая лесенка стоп-лоссов (`+1R → БУ`, `+2R → +1R`, `+3R → +2R`).
- Сопровождение открытых `MANUAL`-позиций с уведомлениями в Telegram при достижении ступени переноса стопа или срабатывании стопа/тейка.

---

## 3. Research Gate (`/research/`) и Carry Radar (`/carry/`)
- **Research Gate:** запускает строгий Walk-Forward Out-of-Sample бэктест (train/test/step) и проверяет допуск к `LIVE` по числу OOS-сделок, положительной доходности, максимальной просадке и Deflated Sharpe Ratio.
- **Carry Radar:** оценивает дельта-нейтральные возможности (`spot long + perp short`) по ставкам funding rate с учётом 50/50 деления капитала и комиссий round-trip.
