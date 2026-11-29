# Исследование публичных стратегий для конструктора правил Studio

Дата: 2026-11-29. Решение пользователя: задача 4 переопределена — сначала изучить публичный материал, затем делать этап A; этап B (мультитаймфрейм) отдельно.

## Источники

- https://github.com/iterativv/NostalgiaForInfinity — README, GPL-3.0, 3.5k звёзд.
- https://iterativv.github.io/NostalgiaForInfinity/nostalgia-for-infinity-x8-architecture/ — архитектура X8.
- https://iterativv.github.io/NostalgiaForInfinity/trading-modes/long-trading-modes/normal-long-mode/ — шесть условий входа и 30+ проверок-защит.
- https://github.com/freqtrade/freqtrade-strategies — GPL-3.0, 20 проанализированных файлов, включая `user_data/strategies/futures/`.
- https://github.com/jesse-ai/jesse — MIT, 8.8k звёзд; эталон рабочего терминала: paper/live, market/limit/stop-ордера, частичные исполнения, мультитаймфрейм без look-ahead, встроенный риск, проверка значимости правил и Monte Carlo перед LIVE. Для нашего терминала берём подход к жизненному циклу ордера и проверке правила перед допуском, не код.

Лицензии обоих репозиториев GPL-3.0: заимствуются только идеи и наборы параметров, не код.

## Найденное

**NostalgiaForInfinity:** монолит 39k строк (X) / 58k (X5), базовый TF 5m + подтверждения 15m/1h/4h/1d, около 70 параметров верхнего уровня. Индикаторы: RSI 4/14/84/112; EMA 8/12/13/16/20/25/26/50/100/200; SMA 15/28/30/75/200; Bollinger 20 и 40 с 2σ/3σ; ADX, ATR, CCI, MFI, CMF, Aroon, StochRSI, ROC, OBV, EWO, CTI, RMI, KAMA/MAMA, heikin-ashi. Вход — 6 условий по 30+ защит, параметры входа/выхода выносятся в `buy_params`/`sell_params` для hyperopt. Режимы: normal/pump/quick/rapid/scalp/grind/rebuy.

**freqtrade-strategies:** частота индикаторов — EMA (24), RSI (10), SMA (7), ADX (7), Bollinger (6), StochF (4), SAR (3), CCI (3), ATR (3), MFI/MACD/OBV/±DI (по 2). Параметры: `buy_ema_enabled`, `buy_fastema`/`buy_slowema`, `buy_rsi`, `buy_mfi`, `adx_period`, `pos_entry_adx`, `ema_fast`/`ema_slow`, `rsi_pullback_low/high`, `buy_ma_count`/`buy_ma_gap`, три набора Supertrend `p1/p2/p3` + `m1/m2/m3`.

## Решение по объёму

- **Этап A (реализуется сейчас):** вывести скрытые knobs (RSI period, WT n1/n2, Bollinger σ); добавить блоки ADX, ATR-волатильность, EMA fast/slow crossover, MACD, Stochastic, объём, MFI, CCI, второй/третий наборы SuperTrend и фандинг/OI. Все голосуют по существующей схеме, формат конфигурации не ломается.
- **Этап B (отложен):** таймфрейм подтверждения на каждый блок; меняется загрузка свеч и кэш индикаторов.
- **Этап C (не переносится):** режимы входа/выхода и управление позицией — зона терминала и риск-менеджера.

Семантика новых блоков фиксируется в коде и тестах: ADX/ATR — фильтр по силе/волатильности с направлением от EMA; EMA cross — пересечение; MACD — сигнал против линии; Stochastic/MFI/CCI — зоны; объём — всплеск плюс направление свечи; Supertrend 2/3 — дополнительные наборы; funding/OI — порог фандинга с опциональным фильтром изменения OI.
