from django.db import models
from django.contrib.auth.models import User

from apps.core.fields import EncryptedCharField


class SystemGlobalSettings(models.Model):
    """
    Глобальные настройки системы (задаются Администратором).
    Определяют каркас по умолчанию для всех пользователей.
    """
    PROVIDER_CHOICES = [
        ('openai', 'OpenAI (GPT-4o, GPT-4o-mini, o3)'),
        ('anthropic', 'Anthropic (Claude 3.5 Sonnet, Claude 3.5 Haiku)'),
        ('google', 'Google (Gemini 2.5 Flash, Gemini 2.5 Pro)'),
        ('deepseek', 'DeepSeek (DeepSeek V3, DeepSeek R1)'),
        ('local', 'Локальная LLM / Ollama (Llama 3, Qwen)'),
    ]
    STRATEGY_MODE_CHOICES = [
        ('AUTO', 'Авто — выбор стратегии по режиму рынка (ADX / Funding)'),
        ('ALL', 'ALL — все 6 стратегий сразу'),
        ('TREND_BREAKOUT', 'Пробой канала по тренду (лидер 4h/12h/1d)'),
        ('VOLATILITY_SQUEEZE', 'Пробой сжатия волатильности (4h, трейлинг 1.0R)'),
        ('MEAN_REVERSION', 'Возврат к среднему во флэте (ADX < 24)'),
        ('TRIPLE_SUPERTREND', 'Triple SuperTrend (4h, ступенчатый трейлинг 1.0R)'),
        ('MODERATE_TREND', 'Умеренный тренд (1h/4h, 0–3 сделки в день)'),
        ('FUNDING_SQUEEZE', 'Funding/OI Squeeze (экспериментальный)'),
        ('STUDIO_ACTIVE', 'Активная стратегия из Strategy Studio'),
        ('WATCHLIST', 'Рабочий набор — только связки из плана'),
        ('CARRY_ONLY', 'Только Carry Radar (без directional-входов)'),
    ]

    EXECUTION_MODE_CHOICES = [
        ('SIGNALS', 'Signals - ручная торговля по сигналам (без API-ключей)'),
        ('EXPERT', 'Expert - manual control'),
        ('HYBRID', 'Hybrid - system proposes, user confirms'),
        ('YOLO', 'YOLO - autonomous allocation with hard risk gates'),
    ]

    default_llm_provider = models.CharField(
        max_length=32, choices=PROVIDER_CHOICES, default='google',
        help_text="Глобальный провайдер нейросетей по умолчанию"
    )
    default_model_name = models.CharField(
        max_length=64, default="gemini-2.5-flash",
        help_text="Модель по умолчанию (например: gemini-2.5-flash, gpt-4o-mini, claude-3-5-haiku)"
    )
    global_system_prompt = models.TextField(
        default=(
            "Вы — квантовый аналитик и независимый риск-офицер криптофонда. "
            "Ваша задача — критически оценивать сигналы, отсекать ловушки манипуляторов, "
            "проверять макроэкономический контекст и защищать депозит от ликвидаций."
        ),
        help_text="Базовый системный промпт для всех агентов"
    )
    allow_live_trading = models.BooleanField(
        default=False,
        help_text="Разрешить переключение на реальные деньги в системе"
    )
    require_research_approval = models.BooleanField(
        default=True,
        help_text="LIVE разрешён только при свежем положительном walk-forward OOS-результате"
    )
    min_oos_trades = models.PositiveIntegerField(
        default=30,
        help_text="Минимальное число сделок в out-of-sample для допуска к LIVE"
    )
    research_max_age_days = models.PositiveIntegerField(
        default=180,
        help_text="Максимальный возраст бэктеста (дней) для допуска к LIVE"
    )
    min_deflated_sharpe = models.DecimalField(
        max_digits=8, decimal_places=4, default=0.95,
        help_text="Минимальный deflated Sharpe для допуска к LIVE"
    )
    max_oos_drawdown_pct = models.DecimalField(
        max_digits=5, decimal_places=2, default=20.0,
        help_text="Максимально допустимая OOS-просадка для допуска к LIVE, %"
    )
    research_top_pairs = models.PositiveSmallIntegerField(
        default=5,
        help_text="Сколько лучших пар держать в работе при автоматической ротации",
    )
    max_signal_cards_per_cycle = models.PositiveSmallIntegerField(
        default=20,
        help_text=(
            "Сколько карточек сигналов создавать за один цикл планировщика "
            "(берутся самые сильные сетапы). 0 — без ограничения."
        ),
    )
    max_pairs_by_liquidity = models.PositiveSmallIntegerField(
        default=150,
        help_text=(
            "Сколько пар обходить за цикл, начиная с самых ликвидных "
            "(по обороту за 24 часа). 0 — все пары."
        ),
    )
    futures_leverage_mode = models.CharField(
        max_length=8, default='AUTO',
        choices=(('FIXED', 'FIXED'), ('AUTO', 'AUTO')),
        help_text="FIXED — заданное плечо; AUTO — из риск-бюджета и ширины стопа",
    )
    futures_leverage = models.PositiveSmallIntegerField(
        default=1,
        help_text="Плечо для фьючерсов в режиме FIXED (1..3)",
    )
    # Настройки Telegram-бота
    telegram_bot_token = EncryptedCharField(max_length=512, blank=True, help_text="Токен Telegram бота от @BotFather")
    telegram_chat_id = models.CharField(max_length=64, blank=True, help_text="Chat ID для отправки сигналов и кнопок одобрения")
    telegram_alerts_enabled = models.BooleanField(default=False, help_text="Включить отправку алертов и кнопок одобрения в Telegram")
    strategy_mode = models.CharField(
        max_length=32, choices=STRATEGY_MODE_CHOICES, default='MODERATE_TREND',
        help_text="Какой торговый режим использует автопилот",
    )
    execution_mode = models.CharField(
        max_length=16, choices=EXECUTION_MODE_CHOICES, default='EXPERT',
        help_text="Expert / Hybrid / YOLO. YOLO never bypasses RiskGuard or LIVE confirmation.",
    )
    yolo_cash_buffer_pct = models.DecimalField(
        max_digits=5, decimal_places=2, default=30.0,
        help_text="Minimum cash allocation in YOLO mode, percent of equity.",
    )
    yolo_max_gross_pct = models.DecimalField(
        max_digits=5, decimal_places=2, default=70.0,
        help_text="Maximum gross allocation across all paths in YOLO mode, percent.",
    )
    yolo_max_path_pct = models.DecimalField(
        max_digits=5, decimal_places=2, default=35.0,
        help_text="Maximum allocation to a single path in YOLO mode, percent.",
    )
    carry_execution_enabled = models.BooleanField(
        default=False,
        help_text="Allow the carry path to execute. Requires a paired-leg executor; off until implemented.",
    )
    market_making_enabled = models.BooleanField(
        default=False,
        help_text="Allow market-making path. Requires L2 order book and inventory engine; off until implemented.",
    )
    carry_min_net_apr_pct = models.DecimalField(
        max_digits=6, decimal_places=2, default=5.0,
        help_text="Порог net APR для отметки carry-возможности как actionable",
    )
    carry_max_basis_pct = models.DecimalField(
        max_digits=6, decimal_places=2, default=0.50,
        help_text="Максимальный абсолютный basis perp/spot для входа и удержания carry, %",
    )
    carry_max_leverage = models.DecimalField(
        max_digits=4, decimal_places=2, default=2.0,
        help_text="Максимальное плечо perp-ноги carry (жёсткий потолок 2x)",
    )
    carry_margin_buffer_pct = models.DecimalField(
        max_digits=5, decimal_places=2, default=30.0,
        help_text="Доля капитала carry-позиции, остающаяся вне spot/perp-ног как буфер",
    )
    carry_max_positions = models.PositiveSmallIntegerField(
        default=2,
        help_text="Максимальное число одновременных carry-позиций на аккаунт",
    )
    carry_max_price_age_minutes = models.PositiveSmallIntegerField(
        default=30,
        help_text="Максимальный возраст spot/perp-котировки для входа в carry, минуты",
    )
    arb_min_net_spread_pct = models.DecimalField(
        max_digits=6, decimal_places=3, default=0.15,
        help_text="Минимальный чистый спред (%) для арбитраж-возможности",
    )
    arb_min_profit_usd = models.DecimalField(
        max_digits=10, decimal_places=2, default=1.0,
        help_text="Ожидаемая чистая прибыль на сделку в USD после всех издержек (ET-profit)",
    )
    arb_fee_round_trip_pct = models.DecimalField(
        max_digits=6, decimal_places=3, default=0.10,
        help_text="Комиссия туда-обратно (%) при оценке арбитраж-возможностей",
    )
    rag_per_user = models.BooleanField(
        default=False,
        help_text="Разделять новые заметки базы знаний по пользователям; старые остаются общими.",
    )
    ai_verdict_enabled = models.BooleanField(
        default=False,
        help_text="Оценивать карточки сигналов теневым вердиктом ИИ",
    )
    ai_verdict_batch_size = models.PositiveSmallIntegerField(
        default=5,
        help_text="Сколько карточек оценивать за один проход",
    )
    ai_verdict_timeout_sec = models.PositiveSmallIntegerField(
        default=120,
        help_text="Таймаут одного вызова провайдера, секунды",
    )
    ai_verdict_budget_sec = models.PositiveSmallIntegerField(
        default=300,
        help_text="Бюджет прохода по настенным часам, секунды",
    )
    active_llm_profile = models.ForeignKey(
        'decision.LLMProviderProfile', null=True, blank=True,
        on_delete=models.SET_NULL, related_name='+',
        help_text='Действующий провайдер ИИ для чата и теневых вердиктов',
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Глобальные настройки ИИ и системы"
        verbose_name_plural = "Глобальные настройки ИИ и системы"

    def __str__(self):
        return f"Глобальный ИИ: {self.get_default_llm_provider_display()} ({self.default_model_name})"

    @classmethod
    def get_settings(cls):
        obj = cls.objects.order_by('pk').first()
        if obj is not None:
            return obj
        # A fixed primary key makes concurrent first-run requests converge on
        # one row instead of creating multiple global settings records.
        return cls.objects.get_or_create(pk=1)[0]


class UserTradingProfile(models.Model):
    """
    Индивидуальный профиль пользователя:
    - Флаг первого входа (для онбординга/инструктажа)
    - Режим торговли: Тестовый на реальных данных (Paper) или Живые деньги на живых данных (Live)
    - Индивидуальные переопределения модели ИИ, API-ключей и промптов
    """
    TRADING_MODE_CHOICES = [
        ('PAPER', 'Тестовый режим (виртуальный баланс на реальных данных)'),
        ('LIVE', 'Живые деньги (реальное исполнение ордеров на бирже)'),
    ]

    ALLOWED_TERMINAL_INDICATORS = (
        'ema20', 'ema50', 'ema200', 'triple_supertrend',
        'bollinger', 'donchian', 'volume', 'rsi14', 'wavetrend',
        'patterns', 'figures', 'forecast_cone', 'macro_forecast_cone',
        'alts_strategy', 'safety_trade', 'trader_01', 'dca_pifagor',
    )
    ALLOWED_TERMINAL_TIMEFRAMES = ('15m', '1h', '4h', '12h', '1d')
    ALLOWED_TERMINAL_TRADE_MODES = ('MANUAL', 'PAPER', 'LIVE')
    ALLOWED_CHART_ENGINES = ('lightweight', 'tradingview')
    ALLOWED_BOTTOM_TABS = ('positions', 'signals', 'journal')
    ALLOWED_RIGHT_TABS = ('trade', 'strategy', 'context')
    DEFAULT_TERMINAL_PREFERENCES = {
        'timeframe': '4h',
        'chart_engine': 'lightweight',
        'trade_mode': 'MANUAL',
        'indicators': ['ema200', 'triple_supertrend', 'volume'],
        'bottom_tab': 'positions',
        'right_tab': 'trade',
    }

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='profile')
    has_completed_onboarding = models.BooleanField(
        default=False,
        help_text="Пройден ли первичный инструктаж и начальная настройка"
    )
    trading_mode = models.CharField(
        max_length=16, choices=TRADING_MODE_CHOICES, default='PAPER',
        help_text="Текущий режим торговли пользователя"
    )
    is_autopilot_enabled = models.BooleanField(
        default=False,
        help_text="Режим полного автопилота: автоматическое исполнение сделок при одобрении ИИ и Risk Guard"
    )
    trailing_stop_enabled = models.BooleanField(
        default=True,
        help_text="Включить динамический перевод в безубыток и трейлинг-стоп"
    )

    # Индивидуальные переопределения ИИ
    override_global_ai = models.BooleanField(
        default=False,
        help_text="Использовать свои индивидуальные настройки ИИ вместо глобальных"
    )
    custom_llm_provider = models.CharField(
        max_length=32, choices=SystemGlobalSettings.PROVIDER_CHOICES, default='google', blank=True
    )
    custom_model_name = models.CharField(max_length=64, blank=True)
    custom_api_key = EncryptedCharField(max_length=512, blank=True, help_text="Личный API-ключ к нейросети")
    custom_prompt = models.TextField(blank=True, help_text="Индивидуальный системный промпт")
    terminal_preferences = models.JSONField(
        default=dict, blank=True,
        help_text="Настройки единого торгового терминала (индикаторы, таймфрейм, режим тикета)",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Торговый профиль пользователя"
        verbose_name_plural = "Торговые профили пользователей"

    def get_terminal_preferences(self, account_id=None) -> dict:
        raw = self.terminal_preferences if isinstance(self.terminal_preferences, dict) else {}
        prefs = {
            'timeframe': self.DEFAULT_TERMINAL_PREFERENCES['timeframe'],
            'chart_engine': self.DEFAULT_TERMINAL_PREFERENCES['chart_engine'],
            'trade_mode': self.DEFAULT_TERMINAL_PREFERENCES['trade_mode'],
            'indicators': list(self.DEFAULT_TERMINAL_PREFERENCES['indicators']),
            'bottom_tab': self.DEFAULT_TERMINAL_PREFERENCES['bottom_tab'],
            'right_tab': self.DEFAULT_TERMINAL_PREFERENCES['right_tab'],
            'favorite_symbols': [],
        }
        if raw.get('timeframe') in self.ALLOWED_TERMINAL_TIMEFRAMES:
            prefs['timeframe'] = raw['timeframe']
        if raw.get('chart_engine') in self.ALLOWED_CHART_ENGINES:
            prefs['chart_engine'] = raw['chart_engine']
        if raw.get('trade_mode') in self.ALLOWED_TERMINAL_TRADE_MODES:
            prefs['trade_mode'] = raw['trade_mode']
        if raw.get('bottom_tab') in self.ALLOWED_BOTTOM_TABS:
            prefs['bottom_tab'] = raw['bottom_tab']
        if raw.get('right_tab') in self.ALLOWED_RIGHT_TABS:
            prefs['right_tab'] = raw['right_tab']
        if isinstance(raw.get('indicators'), list):
            seen = set()
            clean_ind = []
            for key in raw['indicators']:
                if isinstance(key, str) and key in self.ALLOWED_TERMINAL_INDICATORS and key not in seen:
                    seen.add(key)
                    clean_ind.append(key)
            prefs['indicators'] = clean_ind
        favorites_by_account = raw.get('favorite_symbols_by_account')
        account_favorites = (
            favorites_by_account.get(str(account_id), [])
            if account_id is not None and isinstance(favorites_by_account, dict)
            else []
        )
        if isinstance(account_favorites, list):
            seen_symbols = set()
            prefs['favorite_symbols'] = [
                symbol for symbol in account_favorites
                if isinstance(symbol, str) and symbol and len(symbol) <= 64
                and symbol not in seen_symbols and not seen_symbols.add(symbol)
            ][:500]
        return prefs

    def __str__(self):
        return f"Профиль: {self.user.username} [{self.trading_mode}]"
