import uuid

from django.db import models

from apps.exchanges.models import ExchangeAccount, TradingPair


class StrategyParams(models.Model):
    """
    Сохранённые и применяемые параметры стратегии (результат Optuna или ручная настройка).
    Активной для пары считается последняя запись с is_active=True.
    """
    pair = models.ForeignKey(TradingPair, on_delete=models.CASCADE, related_name='strategy_params')
    high_funding_threshold = models.DecimalField(max_digits=12, decimal_places=8, default=0.0003)
    low_funding_threshold = models.DecimalField(max_digits=12, decimal_places=8, default=-0.0002)
    min_oi_change_24h_pct = models.DecimalField(
        max_digits=8,
        decimal_places=4,
        default=0.0,
        help_text="Минимальный рост Open Interest за 24ч (%) для входа; 0 = фильтр отключён",
    )
    stop_loss_pct = models.DecimalField(max_digits=8, decimal_places=6, default=0.015)
    take_profit_pct = models.DecimalField(max_digits=8, decimal_places=6, default=0.045)
    score = models.DecimalField(max_digits=16, decimal_places=6, default=0.0)
    trials = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Параметры стратегии"
        verbose_name_plural = "Параметры стратегии"
        ordering = ('-created_at',)

    def __str__(self):
        return f"{self.pair.symbol}: funding {self.low_funding_threshold}..{self.high_funding_threshold}"


class BacktestResult(models.Model):
    """
    Паспорт стратегии: walk-forward результат на реальных данных.

    LIVE разрешается только при наличии свежего результата с положительным
    out-of-sample (OOS) и достаточным числом OOS-сделок.
    """
    STATUS_CHOICES = [
        ('PASSED', 'OOS положительный'),
        ('FAILED', 'OOS отрицательный'),
        ('INSUFFICIENT', 'Недостаточно данных'),
        ('ERROR', 'Ошибка расчёта'),
    ]

    pair = models.ForeignKey(TradingPair, on_delete=models.CASCADE, related_name='backtest_results')
    strategy = models.CharField(max_length=64, default='funding_squeeze')
    engine_version = models.CharField(max_length=32, default='wf-v1')
    timeframe = models.CharField(max_length=8, default='1h')

    data_start = models.DateTimeField(null=True, blank=True)
    data_end = models.DateTimeField(null=True, blank=True)
    folds = models.PositiveIntegerField(default=0)

    params = models.JSONField(default=dict, blank=True)
    metrics = models.JSONField(default=dict, blank=True)
    fold_results = models.JSONField(default=list, blank=True)
    data_fingerprint = models.CharField(max_length=64, blank=True)

    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default='INSUFFICIENT')
    failure_reason = models.TextField(blank=True)

    oos_net_return_pct = models.DecimalField(max_digits=12, decimal_places=4, default=0)
    oos_max_drawdown_pct = models.DecimalField(max_digits=12, decimal_places=4, default=0)
    oos_sharpe = models.DecimalField(max_digits=12, decimal_places=4, default=0)
    oos_trades = models.PositiveIntegerField(default=0)
    deflated_sharpe = models.DecimalField(max_digits=12, decimal_places=4, default=0)
    deflated_sharpe_multiplicity = models.DecimalField(
        max_digits=12, decimal_places=4, null=True, blank=True, default=None,
    )
    deflated_sharpe_trials = models.PositiveIntegerField(
        null=True, blank=True, default=None,
    )
    is_oos_positive = models.BooleanField(default=False)
    approved_for_live = models.BooleanField(default=False)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Результат бэктеста"
        verbose_name_plural = "Результаты бэктестов"
        ordering = ('-created_at',)
        indexes = [models.Index(fields=['pair', '-created_at'])]

    def __str__(self):
        return f"{self.pair.symbol} {self.strategy} [{self.status}] OOS {self.oos_net_return_pct}%"


class SignalValidation(models.Model):
    """Fixed manual plans only. LIVE queries must never see these runs."""

    pair = models.ForeignKey(TradingPair, on_delete=models.CASCADE)
    strategy = models.CharField(max_length=64)
    timeframe = models.CharField(max_length=8)
    engine_version = models.CharField(max_length=32)
    created_at = models.DateTimeField(auto_now_add=True)
    data_end = models.DateTimeField(null=True)
    status = models.CharField(max_length=16)
    failure_reason = models.TextField(blank=True)
    params = models.JSONField(default=dict)
    folds = models.PositiveIntegerField(default=0)
    fold_results = models.JSONField(default=list)
    oos_net_return_pct = models.FloatField(default=0)
    oos_max_drawdown_pct = models.FloatField(default=0)
    oos_trades = models.PositiveIntegerField(default=0)
    deflated_sharpe_multiplicity = models.FloatField(null=True)
    deflated_sharpe_trials = models.PositiveIntegerField(null=True)

    @property
    def is_oos_positive(self):
        return self.oos_net_return_pct > 0 and self.oos_trades > 0

    class Meta:
        indexes = [models.Index(fields=['pair', 'strategy', 'timeframe', '-created_at'])]


class CarryPosition(models.Model):
    """Delta-neutral spot + perpetual carry position.

    The two legs are deliberately stored together: a carry position only makes
    sense as a pair, and closing only one leg leaves a naked directional
    exposure. PAPER is fully simulated; LIVE is intentionally rejected until a
    tested live paired-leg executor exists.
    """

    MODE_CHOICES = [
        ('PAPER', 'Paper'),
        ('LIVE', 'Live'),
    ]
    STATUS_CHOICES = [
        ('OPEN', 'Открыта'),
        ('CLOSED', 'Закрыта'),
        ('UNHEDGED', 'Авария: дисбаланс ног'),
    ]

    account = models.ForeignKey(
        ExchangeAccount, on_delete=models.CASCADE, related_name='carry_positions',
    )
    pair = models.ForeignKey(
        TradingPair, on_delete=models.CASCADE, related_name='carry_positions',
    )
    mode = models.CharField(max_length=8, choices=MODE_CHOICES, default='PAPER')
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default='OPEN')

    spot_symbol = models.CharField(max_length=64)
    perp_symbol = models.CharField(max_length=64)
    spot_qty = models.DecimalField(max_digits=24, decimal_places=8)
    perp_qty = models.DecimalField(max_digits=24, decimal_places=8)

    spot_entry_price = models.DecimalField(max_digits=18, decimal_places=8)
    perp_entry_price = models.DecimalField(max_digits=18, decimal_places=8)
    spot_current_price = models.DecimalField(max_digits=18, decimal_places=8)
    perp_current_price = models.DecimalField(max_digits=18, decimal_places=8)
    spot_exit_price = models.DecimalField(
        max_digits=18, decimal_places=8, null=True, blank=True,
    )
    perp_exit_price = models.DecimalField(
        max_digits=18, decimal_places=8, null=True, blank=True,
    )

    spot_entry_order_id = models.CharField(max_length=128, blank=True, default='')
    perp_entry_order_id = models.CharField(max_length=128, blank=True, default='')
    spot_exit_order_id = models.CharField(max_length=128, blank=True, default='')
    perp_exit_order_id = models.CharField(max_length=128, blank=True, default='')

    capital_usd = models.DecimalField(max_digits=16, decimal_places=8)
    leverage = models.DecimalField(max_digits=5, decimal_places=2, default=2.0)
    entry_basis_pct = models.DecimalField(max_digits=12, decimal_places=6, default=0)
    current_basis_pct = models.DecimalField(max_digits=12, decimal_places=6, default=0)
    entry_fees = models.DecimalField(max_digits=16, decimal_places=8, default=0)
    exit_fees = models.DecimalField(max_digits=16, decimal_places=8, default=0)
    fees_paid = models.DecimalField(max_digits=16, decimal_places=8, default=0)
    funding_received = models.DecimalField(max_digits=16, decimal_places=8, default=0)
    realized_pnl = models.DecimalField(max_digits=16, decimal_places=8, default=0)
    unrealized_pnl = models.DecimalField(max_digits=16, decimal_places=8, default=0)
    net_apr_at_entry = models.DecimalField(max_digits=12, decimal_places=4, default=0)

    opened_at = models.DateTimeField(auto_now_add=True)
    last_funding_at = models.DateTimeField(null=True, blank=True)
    last_reconciled_at = models.DateTimeField(null=True, blank=True)
    reconciliation_note = models.TextField(blank=True, default='')
    closed_at = models.DateTimeField(null=True, blank=True)
    close_reason = models.TextField(blank=True)
    snapshot = models.JSONField(default=dict, blank=True)

    class Meta:
        verbose_name = "Carry-позиция (spot + perp)"
        verbose_name_plural = "Carry-позиции (spot + perp)"
        ordering = ('-opened_at',)
        indexes = [
            models.Index(fields=['account', 'status']),
            models.Index(fields=['pair', 'status']),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['account', 'pair'],
                condition=models.Q(status='OPEN'),
                name='unique_open_carry_per_account_pair',
            ),
        ]

    def __str__(self):
        return (
            f"{self.pair.symbol} {self.status} "
            f"{self.spot_qty} spot / {self.perp_qty} perp"
        )


class CarryFundingPayment(models.Model):
    """One settled funding payment on the perpetual leg of a carry position."""

    carry_position = models.ForeignKey(
        CarryPosition, on_delete=models.CASCADE, related_name='funding_payments',
    )
    timestamp = models.DateTimeField(db_index=True)
    rate = models.DecimalField(max_digits=14, decimal_places=10)
    notional_usd = models.DecimalField(max_digits=18, decimal_places=8)
    amount = models.DecimalField(max_digits=18, decimal_places=8)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Carry funding payment"
        verbose_name_plural = "Carry funding payments"
        ordering = ('timestamp',)
        unique_together = ('carry_position', 'timestamp')

    def __str__(self):
        return f"{self.carry_position_id} {self.timestamp} {self.amount}"


class PathConfig(models.Model):
    """Runtime configuration for one of the three trading paths.

    ``execution_ready`` means a tested executor exists in PAPER. ``live_ready``
    is a separate, stricter flag: it must stay False until the live executor,
    exchange-side protection and reconciliation have passed real testnet tests.
    """

    PATH_CHOICES = [
        ('MARKET_MAKING', 'Inventory / Market-Making'),
        ('CARRY', 'Conditional Carry (delta-neutral)'),
        ('DIRECTIONAL', 'Directional / Swing'),
    ]

    path = models.CharField(max_length=32, choices=PATH_CHOICES, unique=True)
    is_enabled = models.BooleanField(default=True)
    execution_ready = models.BooleanField(
        default=False,
        help_text="True only when a tested PAPER executor exists for this path.",
    )
    live_ready = models.BooleanField(
        default=False,
        help_text="True only when the LIVE executor, exchange-side protection and reconciliation are tested.",
    )
    max_allocation_pct = models.DecimalField(
        max_digits=5, decimal_places=2, default=35.0,
        help_text="Hard cap for this path as percent of account equity.",
    )
    notes = models.TextField(blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Trading path configuration"
        verbose_name_plural = "Trading path configurations"

    def __str__(self):
        paper = "paper ready" if self.execution_ready else "paper not ready"
        live = "live ready" if self.live_ready else "live blocked"
        return (
            f"{self.get_path_display()} ({paper}, {live}, "
            f"max {self.max_allocation_pct}%)"
        )

    @classmethod
    def ensure_defaults(cls):
        defaults = {
            'MARKET_MAKING': {
                'is_enabled': False,
                'execution_ready': False,
                'live_ready': False,
                'max_allocation_pct': 35.0,
                'notes': 'Needs L2 order book, inventory control and cancel/replace engine.',
            },
            'CARRY': {
                'is_enabled': True,
                'execution_ready': True,
                'live_ready': False,
                'max_allocation_pct': 35.0,
                'notes': (
                    'PAPER spot+perp paired-leg executor exists. LIVE stays blocked '
                    'until the live pair executor and reconciliation are tested.'
                ),
            },
            'DIRECTIONAL': {
                'is_enabled': True,
                'execution_ready': True,
                'live_ready': True,
                'max_allocation_pct': 35.0,
                'notes': 'Existing ExecutionEngine; ResearchGate and RiskGuard remain mandatory.',
            },
        }
        rows = []
        for path, values in defaults.items():
            row, _ = cls.objects.get_or_create(path=path, defaults=values)
            rows.append(row)
        return rows


class OrchestratorDecision(models.Model):
    """Audit log of every YOLO/Hybrid allocation decision."""

    MODE_CHOICES = [
        ('EXPERT', 'Expert'),
        ('HYBRID', 'Hybrid'),
        ('YOLO', 'YOLO'),
    ]
    TRADE_MODE_CHOICES = [
        ('PAPER', 'Paper'),
        ('LIVE', 'Live'),
    ]

    account = models.ForeignKey(
        ExchangeAccount, on_delete=models.CASCADE, null=True, blank=True,
        related_name='orchestrator_decisions',
    )
    pair = models.ForeignKey(
        TradingPair, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='orchestrator_decisions',
    )
    mode = models.CharField(max_length=16, choices=MODE_CHOICES, default='YOLO')
    trade_mode = models.CharField(max_length=8, choices=TRADE_MODE_CHOICES, default='PAPER')
    regime = models.CharField(max_length=16, default='UNKNOWN')
    cash_pct = models.DecimalField(max_digits=5, decimal_places=2, default=100.0)
    allocations = models.JSONField(default=list, blank=True)
    reasons = models.JSONField(default=list, blank=True)
    risk_snapshot = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Orchestrator decision"
        verbose_name_plural = "Orchestrator decisions"
        ordering = ('-created_at',)
        indexes = [models.Index(fields=['account', '-created_at'])]

    def __str__(self):
        return f"{self.mode}/{self.trade_mode} {self.account_id} cash={self.cash_pct}%"


class RadarSnapshot(models.Model):
    """Precomputed multi-timeframe signal and market snapshot for Radar/Terminal O(1) reads."""

    account = models.ForeignKey(
        ExchangeAccount, on_delete=models.CASCADE, related_name='radar_snapshots',
    )
    pair = models.ForeignKey(
        TradingPair, on_delete=models.CASCADE, related_name='radar_snapshots',
    )
    strategy_mode = models.CharField(max_length=32, db_index=True)
    action = models.CharField(max_length=8, default='HOLD', db_index=True)
    timeframe = models.CharField(max_length=8, default='4h')
    signal_at = models.DateTimeField(null=True, blank=True)
    last_closed_bar_ts = models.DateTimeField(null=True, blank=True)
    mark_price = models.DecimalField(max_digits=20, decimal_places=8, null=True, blank=True)
    funding_rate = models.FloatField(null=True, blank=True)
    change_24h_pct = models.FloatField(null=True, blank=True)
    volume_24h_usd = models.FloatField(null=True, blank=True)
    open_interest_usd = models.FloatField(null=True, blank=True)
    has_candles = models.BooleanField(default=False)
    scan_payload = models.JSONField(default=dict, blank=True)
    computed_at = models.DateTimeField(auto_now=True, db_index=True)

    class Meta:
        verbose_name = "Radar snapshot"
        verbose_name_plural = "Radar snapshots"
        unique_together = ('account', 'pair', 'strategy_mode')
        indexes = [
            models.Index(fields=['account', 'strategy_mode', 'action']),
        ]

    def __str__(self):
        return f"{self.account_id}:{self.pair_id} [{self.strategy_mode}] {self.action} ({self.timeframe})"


class LabJob(models.Model):
    """Асинхронная задача лаборатории: исследование, carry-скан или арбитраж-скан."""

    KIND_CHOICES = [
        ('research_wf', 'Исследование walk-forward'),
        ('carry_scan', 'Скан carry'),
        ('arb_scan', 'Скан арбитража'),
        ('scheduler_once', 'Разовый цикл планировщика'),
    ]
    STATUS_CHOICES = [
        ('QUEUED', 'В очереди'),
        ('RUNNING', 'Выполняется'),
        ('DONE', 'Завершено'),
        ('FAILED', 'Ошибка'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    kind = models.CharField(max_length=24, choices=KIND_CHOICES, db_index=True)
    account = models.ForeignKey(
        ExchangeAccount, on_delete=models.CASCADE, related_name='lab_jobs',
    )
    pair = models.ForeignKey(
        TradingPair, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='lab_jobs',
    )
    params_hash = models.CharField(max_length=64, db_index=True)
    params_json = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default='QUEUED', db_index=True)
    stage = models.CharField(max_length=64, blank=True, default='queued')
    progress_pct = models.PositiveSmallIntegerField(default=0)
    result_json = models.JSONField(default=dict, blank=True)
    error_text = models.TextField(blank=True, default='')
    created_by_id = models.IntegerField(null=True, blank=True)
    started_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = 'Задача лаборатории'
        verbose_name_plural = 'Задачи лаборатории'
        ordering = ('-started_at',)
        indexes = [
            models.Index(fields=['status', '-started_at']),
            models.Index(fields=['kind', 'account', 'pair', 'params_hash', 'status']),
        ]

    def __str__(self):
        return f"[{self.status}] {self.kind} ({self.progress_pct}%)"


class StudioStrategy(models.Model):
    """Глобальная конфигурация Strategy Studio (без привязки к пользователю).

    Хранит каноническую sanitized-конфигурацию и её SHA-256 хэш. Хэш используется
    как стабильный идентификатор рецепта: research-gate сравнивает его с хэшом
    результата walk-forward, чтобы не пускать в LIVE устаревший бэктест.
    """

    id = models.CharField(max_length=80, primary_key=True, verbose_name='ID конфигурации')
    config = models.JSONField(default=dict, verbose_name='Конфигурация')
    config_hash = models.CharField(max_length=64, db_index=True, verbose_name='Хэш конфигурации')
    builtin = models.BooleanField(default=False, verbose_name='Встроенная')
    is_active = models.BooleanField(default=False, verbose_name='Активная')
    version = models.PositiveIntegerField(default=1, verbose_name='Версия')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Стратегия Studio'
        verbose_name_plural = 'Стратегии Studio'
        ordering = ('-is_active', 'created_at', 'id')

    def __str__(self):
        return f"{self.id} [{self.config_hash[:8]}] v{self.version}"


class ArbScan(models.Model):
    """Persisted result of a public cross-exchange arbitrage scan.

    The scanner itself stays a pure calculation; every completed scan is stored
    here so the UI can show a real timestamp and per-exchange errors instead of
    relying on an in-process cache that disappears on restart.
    """

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    quotes_count = models.PositiveIntegerField(default=0)
    payload_json = models.JSONField(default=dict, blank=True)
    exchange_errors = models.JSONField(default=dict, blank=True)

    class Meta:
        verbose_name = 'Скан арбитража'
        verbose_name_plural = 'Сканы арбитража'
        ordering = ('-created_at',)

    def __str__(self):
        return f"ArbScan {self.created_at:%Y-%m-%d %H:%M} ({self.quotes_count} котировок)"


class PairRanking(models.Model):
    """Последняя оценка качества пары для автоматической ротации."""
    account = models.ForeignKey(
        'exchanges.ExchangeAccount', on_delete=models.CASCADE,
        related_name='pair_rankings', null=True, blank=True,
    )
    pair = models.ForeignKey(
        'exchanges.TradingPair', on_delete=models.CASCADE,
        related_name='rankings',
    )
    score = models.FloatField(default=0.0)
    oos_pct = models.FloatField(default=0.0)
    dd_pct = models.FloatField(default=0.0)
    dsr = models.FloatField(default=0.0)
    selected = models.BooleanField(default=False, db_index=True)
    computed_at = models.DateTimeField(auto_now=True, db_index=True)

    class Meta:
        verbose_name = 'Рейтинг пары'
        verbose_name_plural = 'Рейтинги пар'
        ordering = ('-score',)

    def __str__(self):
        return f"{self.pair.symbol} score={self.score:.2f} selected={self.selected}"


class SignalPlanLink(models.Model):
    """Одна рабочая связка: пара + стратегия + таймфрейм.

    Рабочий набор — это список таких связок, которые прошли массовый
    walk-forward. Режим WATCHLIST оценивает только их, а не все стратегии
    на всех парах, иначе статистика размывается по рынку.
    """

    pair = models.ForeignKey(
        TradingPair, on_delete=models.CASCADE, related_name='signal_plan_links',
    )
    strategy = models.CharField(max_length=64)
    timeframe = models.CharField(max_length=8)
    priority = models.PositiveSmallIntegerField(
        default=0,
        help_text="Меньше — важнее. Решает, чья связка идёт первой по паре.",
    )
    is_enabled = models.BooleanField(default=True)
    note = models.CharField(max_length=200, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Рабочая связка'
        verbose_name_plural = 'Рабочие связки'
        ordering = ('priority', 'id')
        unique_together = ('pair', 'strategy', 'timeframe')

    def __str__(self):
        return f"{self.pair.symbol} {self.strategy} ({self.timeframe})"
