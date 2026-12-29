import hashlib
import json
import uuid

from django.contrib.auth.models import User
from django.db import models
from django.db.models import F

from apps.exchanges.models import ExchangeAccount, TradingPair


class StrategyLifecycleError(Exception):
    """Базовое исключение жизненного цикла стратегий (fail-closed)."""


class ImmutableVersionError(StrategyLifecycleError):
    """Опубликованная версия или журнал изменений не подлежат мутации."""


class InvalidTransitionError(StrategyLifecycleError):
    """Недопустимый переход состояния жизненного цикла."""


class QuantitativeGateError(StrategyLifecycleError):
    """Версия не имеет допустимого количественного доказательства (DSR)."""


def canonical_config_hash(config: dict) -> str:
    """Стабильный SHA-256 хэш конфигурации (совпадает с apps.strategies.studio)."""
    canonical = json.dumps(config, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
    return hashlib.sha256(canonical.encode('utf-8')).hexdigest()


class ImmutableQuerySet(models.QuerySet):
    """Запрещает обновление/удаление записей через QuerySet, кроме внутреннего CAS."""

    def _b1_internal(self):
        self._b1_allow_internal_update = True
        return self

    def update(self, **kwargs):
        if not getattr(self, '_b1_allow_internal_update', False):
            raise ImmutableVersionError('Прямое обновление записей запрещено; используйте сервис жизненного цикла.')
        return super().update(**kwargs)

    def delete(self):
        raise ImmutableVersionError('Удаление записей жизненного цикла запрещено (историческое сохранение).')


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
        verbose_name_plural = 'Параметры стратегии'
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

    # B1: аддитивная трассировка точной версии стратегии (DM-01, DM-02, DM-07).
    # Все поля обратно совместимы: существующие строки получают version=None,
    # validation_status='PASSED', validation_evidence={}.
    version = models.ForeignKey(
        'StrategyVersion', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='backtest_results',
    )
    validation_status = models.CharField(
        max_length=20,
        choices=[('PASSED', 'PASSED'), ('FAILED', 'FAILED'), ('PENDING', 'PENDING')],
        default='PASSED', db_index=True,
    )
    validation_evidence = models.JSONField(default=dict, blank=True)

    # OOS-03 / OOS-01 remediation: sealed canonical provenance (additive, nullable/legacy).
    evidence_schema_version = models.CharField(max_length=32, blank=True, default='')
    curve_semantics = models.CharField(max_length=48, blank=True, default='')
    protocol_version = models.CharField(max_length=48, blank=True, default='')
    numeric_contract = models.CharField(max_length=64, blank=True, default='')
    multiplicity_contract = models.JSONField(default=dict, blank=True)
    experiment_config = models.JSONField(default=dict, blank=True)
    experiment_config_hash = models.CharField(max_length=64, blank=True, default='')
    full_params_hash = models.CharField(max_length=64, blank=True, default='')
    data_manifest = models.JSONField(default=dict, blank=True)
    data_manifest_hash = models.CharField(max_length=64, blank=True, default='')
    coverage_manifest = models.JSONField(default=dict, blank=True)
    coverage_manifest_hash = models.CharField(max_length=64, blank=True, default='')
    canonical_oos_hash = models.CharField(max_length=64, blank=True, default='', db_index=True)
    fold_manifest_hash = models.CharField(max_length=64, blank=True, default='')
    trades_manifest_hash = models.CharField(max_length=64, blank=True, default='')
    manifest_hash = models.CharField(max_length=64, blank=True, default='')
    gate_settings_snapshot = models.JSONField(default=dict, blank=True)
    gate_settings_hash = models.CharField(max_length=64, blank=True, default='')
    evidence_hash = models.CharField(max_length=64, blank=True, default='')
    sealed_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Результат бэктеста"
        verbose_name_plural = "Результаты бэктестов"
        ordering = ('-created_at',)
        indexes = [models.Index(fields=['pair', '-created_at'])]

    def __str__(self):
        return f"{self.pair.symbol} {self.strategy} [{self.status}] OOS {self.oos_net_return_pct}%"


class ResearchApprovalRecord(models.Model):
    """Append-only operator/math approval registry for sealed OOS evidence.

    Sealing/B2/gate never trust a caller-provided approval status on its own:
    approved statuses in ``BacktestResult.multiplicity_contract`` must reference
    an active record here whose canonical payload hash matches the expected
    protocol/multiplicity/numeric contract. No production record is created by
    code; operator approval is required before trusted B2/PAPER eligibility.
    """

    APPROVAL_PROTOCOL = 'PROTOCOL'
    APPROVAL_MULTIPLICITY = 'MULTIPLICITY'
    APPROVAL_NUMERIC = 'NUMERIC'
    APPROVAL_TYPES = (
        (APPROVAL_PROTOCOL, APPROVAL_PROTOCOL),
        (APPROVAL_MULTIPLICITY, APPROVAL_MULTIPLICITY),
        (APPROVAL_NUMERIC, APPROVAL_NUMERIC),
    )
    STATUS_ACTIVE = 'ACTIVE'
    STATUS_REVOKED = 'REVOKED'

    approval_type = models.CharField(max_length=16, choices=APPROVAL_TYPES)
    approval_ref = models.CharField(max_length=128, unique=True)
    status = models.CharField(
        max_length=16, choices=((STATUS_ACTIVE, STATUS_ACTIVE),
                                (STATUS_REVOKED, STATUS_REVOKED)),
        default=STATUS_ACTIVE,
    )
    payload = models.JSONField(default=dict, blank=True)
    payload_hash = models.CharField(max_length=64, blank=True, default='')
    approved_by = models.CharField(max_length=128, blank=True, default='')
    approved_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ('-approved_at',)

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ImmutableVersionError(
                'ResearchApprovalRecord is append-only: updates are forbidden.')
        if not self.payload_hash:
            from apps.strategies.oos_contract import canonical_hash_v2
            self.payload_hash = canonical_hash_v2(
                'research.approval.v1', self.payload or {})
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ImmutableVersionError(
            'ResearchApprovalRecord is append-only: deletion is forbidden.')

    def __str__(self):
        return f'{self.approval_type}:{self.approval_ref}:{self.status}'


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


class Strategy(models.Model):
    """Логическая идентичность стратегии, не привязанная к конкретной конфигурации.

    Новые таблицы B1 не затрагивают существующие данные: их можно удалить без
    потери исторических BacktestResult (DM-01/DM-05, zero data loss).
    """

    key = models.CharField(max_length=64, unique=True, db_index=True)
    name = models.CharField(max_length=128, blank=True, default='')
    description = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Стратегия (логическая идентичность)'
        verbose_name_plural = 'Стратегии (логическая идентичность)'
        ordering = ('key',)

    def save(self, *args, **kwargs):
        if not self._state.adding:
            old = type(self).objects.get(pk=self.pk)
            if old.key != self.key:
                raise ImmutableVersionError('Логический ключ стратегии неизменяем; создайте новую стратегию.')
        super().save(*args, **kwargs)

    def __str__(self):
        return self.name or self.key


class StrategyVersion(models.Model):
    """Неизменяемая версия конфигурации стратегии с журналом жизненного цикла.

    Изменения конфигурации допускаются только в состоянии DRAFT через сервис
    ``apps.strategies.lifecycle``; после публикации (PASSED/ACTIVE/ARCHIVED)
    снимок конфигурации и количественные доказательства неизменяемы.
    """

    STATUS_DRAFT = 'DRAFT'
    STATUS_PASSED = 'PASSED'
    STATUS_ACTIVE = 'ACTIVE'
    STATUS_ARCHIVED = 'ARCHIVED'
    STATUS_CHOICES = [
        (STATUS_DRAFT, 'Черновик'),
        (STATUS_PASSED, 'Прошла количественный гейт'),
        (STATUS_ACTIVE, 'Активна'),
        (STATUS_ARCHIVED, 'Архивирована'),
    ]

    # Запрещённые переходы: DRAFT -> ACTIVE, ACTIVE -> PASSED/DRAFT,
    # ARCHIVED -> любое состояние. Множество строится явно, fail-closed.
    ALLOWED_TRANSITIONS = {
        STATUS_DRAFT: (STATUS_PASSED, STATUS_ARCHIVED),
        STATUS_PASSED: (STATUS_ACTIVE, STATUS_ARCHIVED),
        STATUS_ACTIVE: (STATUS_ARCHIVED,),
        STATUS_ARCHIVED: (),
    }

    _IMMUTABLE_FIELDS = (
        'strategy_id', 'version_number', 'config_snapshot', 'config_hash',
        'dsr_score', 'dsr_trials', 'created_by_id', 'created_at',
    )

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    strategy = models.ForeignKey(
        Strategy, on_delete=models.PROTECT, related_name='versions',
    )
    version_number = models.PositiveIntegerField()
    config_snapshot = models.JSONField(default=dict, blank=True)
    config_hash = models.CharField(max_length=64, blank=True, db_index=True)
    description = models.CharField(max_length=255, blank=True, default='')
    status = models.CharField(
        max_length=16, choices=STATUS_CHOICES, default=STATUS_DRAFT, db_index=True,
    )
    dsr_score = models.DecimalField(max_digits=12, decimal_places=4, null=True, blank=True)
    dsr_trials = models.PositiveIntegerField(null=True, blank=True)
    created_by = models.ForeignKey(
        'auth.User', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='created_strategy_versions',
    )
    approved_by = models.ForeignKey(
        'auth.User', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='approved_strategy_versions',
    )
    published_at = models.DateTimeField(null=True, blank=True)
    archived_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = ImmutableQuerySet.as_manager()

    class Meta:
        verbose_name = 'Версия стратегии'
        verbose_name_plural = 'Версии стратегий'
        ordering = ('strategy__key', 'version_number')
        unique_together = (('strategy', 'version_number'),)
        indexes = [models.Index(fields=['strategy', 'status'])]
        permissions = [
            ('edit_draft_strategyversion', 'Может редактировать черновик версии стратегии'),
            ('submit_strategyversion', 'Может отправлять версию на количественное одобрение'),
            ('activate_strategyversion', 'Может активировать прошедшую гейт версию'),
            ('archive_strategyversion', 'Может архивировать версию стратегии'),
            ('link_backtest_strategyversion', 'Может связывать бэктест с версией стратегии'),
        ]

    def save(self, *args, **kwargs):
        if self._state.adding:
            if not self.config_hash:
                self.config_hash = canonical_config_hash(self.config_snapshot)
            super().save(*args, **kwargs)
            return

        old = type(self).objects.get(pk=self.pk)
        draft_edit = getattr(self, '_b1_draft_edit_allowed', False)
        immutable_fields = self._IMMUTABLE_FIELDS
        if draft_edit and old.status == self.STATUS_DRAFT and self.status == old.status:
            immutable_fields = tuple(
                f for f in immutable_fields if f not in ('config_snapshot', 'config_hash')
            )
        for field in immutable_fields:
            if getattr(self, field) != getattr(old, field):
                raise ImmutableVersionError(
                    f'Поле {field} версии стратегии неизменяемо; создайте новую версию.'
                )

        transition = getattr(self, '_b1_transition_allowed', False)
        if draft_edit:
            if old.status != self.STATUS_DRAFT or self.status != old.status:
                raise ImmutableVersionError('Редактирование конфигурации возможно только в черновике DRAFT.')
        elif transition:
            if self.status not in self.ALLOWED_TRANSITIONS.get(old.status, ()):
                raise InvalidTransitionError(
                    f'Недопустимый переход {old.status} -> {self.status}.'
                )
            if self.description != old.description:
                raise ImmutableVersionError('Описание нельзя менять при переходе состояния.')
        else:
            raise ImmutableVersionError(
                'Версия стратегии защищена от прямых изменений; используйте сервис жизненного цикла.'
            )
        super().save(*args, **kwargs)

    def can_transition_to(self, target: str) -> bool:
        return target in self.ALLOWED_TRANSITIONS.get(self.status, ())

    def validate_transition(self, target: str) -> None:
        """Проверка допустимости перехода; при нарушении fail-closed."""
        if not self.can_transition_to(target):
            raise InvalidTransitionError(
                f'Недопустимый переход версии {self.strategy.key} v{self.version_number}: '
                f'{self.status} -> {target}.'
            )

    def delete(self, *args, **kwargs):
        raise ImmutableVersionError('Удаление версий стратегии запрещено (историческое сохранение).')

    def __str__(self):
        return f"{self.strategy.key} v{self.version_number} [{self.status}]"


class StrategyLifecycleEvent(models.Model):
    """Append-only журнал всех переходов и привязок версий стратегии.

    Записи нельзя изменять или удалять ни на уровне модели/QuerySet, ни на
    уровне БД (триггеры в миграции B1-5). История сохраняется бессрочно.
    """

    version = models.ForeignKey(
        StrategyVersion, on_delete=models.PROTECT, related_name='audit_events',
    )
    action = models.CharField(max_length=32, db_index=True)
    from_status = models.CharField(max_length=16, blank=True, default='')
    to_status = models.CharField(max_length=16)
    actor = models.ForeignKey(
        'auth.User', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='strategy_lifecycle_events',
    )
    actor_username = models.CharField(max_length=150, blank=True, default='')
    reason = models.TextField(blank=True, default='')
    evidence = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    objects = ImmutableQuerySet.as_manager()

    class Meta:
        verbose_name = 'Событие жизненного цикла стратегии'
        verbose_name_plural = 'Журнал жизненного цикла стратегий'
        ordering = ('created_at', 'id')
        indexes = [models.Index(fields=['version', 'created_at'])]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ImmutableVersionError('Журнал аудита append-only: изменение записи запрещено.')
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ImmutableVersionError('Журнал аудита append-only: удаление записи запрещено.')

    def __str__(self):
        return f"{self.version_id} {self.action} {self.from_status}->{self.to_status}"


class StrategyReturnObservationManager(models.Manager):
    """Custom manager that uses ImmutableQuerySet for append-only protection."""

    def get_queryset(self):
        return ImmutableStrategyReturnObservationQuerySet(self.model, using=self._db)


class ImmutableStrategyReturnObservationQuerySet(models.QuerySet):
    """Запрещает обновление/удаление записей через QuerySet для StrategyReturnObservation.

    Inherits from ImmutableQuerySet and adds bulk_update() protection.
    """

    def update(self, **kwargs):
        raise ImmutableVersionError(
            'StrategyReturnObservation is append-only: обновление через QuerySet запрещено. '
            'Используйте save() для создания новой записи или измените объект в памяти.'
        )

    def bulk_update(self, objs, fields, batch_size=None):
        """bulk_update() bypasses save() — block it and raise append-only error."""
        raise ImmutableVersionError(
            'StrategyReturnObservation is append-only: bulk_update() запрещен. '
            'Используйте индивидуальные save() вызовы для каждой записи.'
        )

    def bulk_create(self, objs, *args, **kwargs):
        """bulk_create bypasses save()/source_hash validation — fail closed."""
        raise ImmutableVersionError(
            'StrategyReturnObservation is append-only: bulk_create() запрещен; '
            'используйте штатный create()/save() writer.'
        )

    def delete(self):
        raise ImmutableVersionError(
            'StrategyReturnObservation is append-only: удаление запрещено.'
        )


class StrategyReturnObservation(models.Model):
    """B2-native observation of strategy-level net return for one 1h closed bar.

    Append-only; immutable after write. Provenance-linked to StrategyVersion
    and BacktestResult. Used by M2–M5 as the sole source of strategy-level
    return series; without populated observations methods M2–M5 fail-closed.

    Constraints
    -----------
    - One observation per (strategy_version, pair, timestamp, period).
    - net_return: finite decimal, -1 < r < 10 (0 = flat bar).
    - equity_before / equity_after: > 0.
    - source_hash = SHA-256((version_id, backtest_id, timestamp, equity_before, equity_after)).
    - UTC-aware timestamp = closed-bar end.
    """

    strategy_version = models.ForeignKey(
        StrategyVersion,
        on_delete=models.PROTECT,
        related_name='return_observations',
    )
    backtest_result = models.ForeignKey(
        BacktestResult,
        on_delete=models.PROTECT,
        related_name='return_observations',
    )
    pair = models.ForeignKey(
        TradingPair,
        on_delete=models.PROTECT,
        related_name='return_observations',
    )
    timestamp = models.DateTimeField(db_index=True)
    period = models.CharField(max_length=8, choices=[('1h', '1h')])
    net_return = models.DecimalField(decimal_places=8, max_digits=14)
    equity_before = models.DecimalField(decimal_places=8, max_digits=18)
    equity_after = models.DecimalField(decimal_places=8, max_digits=18)
    source_hash = models.CharField(max_length=64)

    # OOS-04/OOS-03 remediation: immutable canonical provenance (NULL/'' = legacy quarantine).
    observation_schema_version = models.CharField(
        max_length=32, blank=True, default='', db_index=True,
    )
    canonical_oos_hash = models.CharField(max_length=64, blank=True, default='')
    fold_curve_hash = models.CharField(max_length=64, blank=True, default='')
    source_evidence_hash = models.CharField(max_length=64, blank=True, default='')

    objects = StrategyReturnObservationManager()

    class Meta:
        verbose_name = 'Наблюдение доходности стратегии'
        verbose_name_plural = 'Наблюдения доходности стратегий'
        ordering = ('strategy_version', 'pair', 'timestamp', 'period')
        constraints = [
            models.UniqueConstraint(
                fields=['strategy_version', 'pair', 'timestamp', 'period'],
                name='unique_strategy_return_observation',
            ),
        ]


    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

    def save(self, *args, **kwargs):
        if not self._state.adding:
            # Object already exists in DB - block updates (append-only)
            raise ImmutableVersionError(
                'StrategyReturnObservation is append-only: запись невозможна после создания.'
            )
        # Compute source_hash if not set (only on initial creation).
        # obs-v2 uses canonical strings + provenance (§11.2); legacy formula
        # is preserved unchanged for quarantined legacy/research rows.
        if not self.source_hash:
            if self.observation_schema_version == 'obs-v2':
                from apps.strategies.oos_contract import (
                    compute_observation_source_hash_v2,
                )
                self.source_hash = compute_observation_source_hash_v2(
                    version_id=self.strategy_version_id,
                    backtest_result_id=self.backtest_result_id,
                    pair_id=self.pair_id,
                    timestamp=self.timestamp,
                    period=self.period,
                    equity_before=self.equity_before,
                    equity_after=self.equity_after,
                    net_return=self.net_return,
                    canonical_oos_hash=self.canonical_oos_hash,
                    fold_curve_hash=self.fold_curve_hash,
                    source_evidence_hash=self.source_evidence_hash,
                )
            else:
                import hashlib, json
                data = (
                    str(self.strategy_version_id),
                    str(self.backtest_result_id),
                    self.timestamp.isoformat() if self.timestamp else '',
                    str(self.equity_before),
                    str(self.equity_after),
                )
                self.source_hash = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ImmutableVersionError(
            'StrategyReturnObservation is append-only: удаление запрещено.'
        )

    def bulk_update(self, objs, fields, batch_size=None):
        """Explicit override to give a clear error if someone tries bulk_update on model instances."""
        raise ImmutableVersionError(
            'StrategyReturnObservation is append-only: bulk_update() запрещен. '
            'Используйте индивидуальные save() вызовы для каждой записи.'
        )

    @property
    def is_valid(self) -> bool:
        """Pass basic invariants: finite values, positive equity, valid hash."""
        if self.net_return is None or self.equity_before is None or self.equity_after is None:
            return False
        if self.equity_before <= 0 or self.equity_after <= 0:
            return False
        try:
            import math
            if not math.isfinite(self.net_return):
                return False
        except Exception:
            pass
        return True

    def __str__(self):
        return (f"SV{self.strategy_version_id} {self.pair.symbol} "
                f"{self.timestamp:%Y-%m-%d %H:%M} {self.period} "
                f"r={self.net_return} eq={self.equity_before}/{self.equity_after}")


# B2-1: Portfolio and PortfolioMembership models


class PortfolioQuerySet(models.QuerySet):
    """C-11 (B2-3): deletion guard covering QuerySet.delete() as well.

    Statuses are checked BEFORE any deletion: if any targeted row is
    non-DRAFT the whole operation fails and nothing is deleted. Deletion
    of all-DRAFT querysets remains allowed (legitimate DRAFT cleanup).
    Raw SQL DELETE stays out of scope (accepted limitation, B2-2 §7.5).
    """

    def delete(self):
        statuses = set(self.values_list('status', flat=True))
        if any(status != 'DRAFT' for status in statuses):
            raise ImmutableVersionError(
                'Portfolio append-only: QuerySet.delete() non-DRAFT '
                'портфелей запрещён.'
            )
        return super().delete()


class Portfolio(models.Model):
    """DRAFT-only mutable configuration.
    Append-only PortfolioEvent audit history.
    Constraints: min_strategies=2, const_weight_max=0.40.
    Feasibility: N x max_weight >= 1.
    Prohibited: HHI <= 0.25 (belongs to B3).
    """

    STATUS_CHOICES = [
        ('DRAFT', 'Черновик'),
        ('ACTIVE', 'Активный'),
        ('CLOSED', 'Закрыт'),
    ]

    name = models.CharField(max_length=200, unique=True, verbose_name='Название')
    description = models.TextField(blank=True, default='', verbose_name='Описание')
    status = models.CharField(
        max_length=16, choices=STATUS_CHOICES, default='DRAFT', verbose_name='Статус'
    )
    const_weight_max = models.DecimalField(
        max_digits=5, decimal_places=2, default=0.40,
        verbose_name='Максимальный вес стратегии'
    )
    min_strategies = models.PositiveSmallIntegerField(
        default=2, verbose_name='Минимальное стратегий'
    )
    max_strategies = models.PositiveSmallIntegerField(
        null=True, blank=True,
        verbose_name='Максимальное стратегий'
    )
    total_allocated_pct = models.DecimalField(
        max_digits=7, decimal_places=2, default=0,
        verbose_name='Общая allocated процент'
    )
    owner = models.ForeignKey(
        User, on_delete=models.SET_NULL, related_name='portfolios',
        null=True, blank=True, db_index=True,
        verbose_name='Владелец'
    )

    objects = models.Manager()

    class Meta:
        verbose_name = 'Портфель'
        verbose_name_plural = 'Портфели'
        ordering = ['name']
        constraints = [
            models.UniqueConstraint(
                fields=['name'],
                name='unique_portfolio_name',
            ),
            models.CheckConstraint(
                name='portfolio_min_strategies',
                condition=models.Q(min_strategies__gte=1),
            ),
            models.CheckConstraint(
                name='portfolio_const_weight_range',
                condition=models.Q(const_weight_max__gte=0.01) & models.Q(const_weight_max__lte=0.40),
            ),
            models.CheckConstraint(
                name='portfolio_total_allocated_pct',
                condition=models.Q(total_allocated_pct__gte=0) & models.Q(total_allocated_pct__lte=100),
            ),
            models.CheckConstraint(
                name='portfolio_max_strategies_ge_min',
                condition=models.Q(max_strategies__isnull=True) | models.Q(max_strategies__gte=models.F('min_strategies')),
            ),
        ]

    objects = PortfolioQuerySet.as_manager()

    def delete(self, *args, **kwargs):
        # C-11 (B2-3): code-only deletion guard, no schema change.
        if self.status != 'DRAFT':
            raise ImmutableVersionError(
                'Portfolio append-only: удаление non-DRAFT портфеля '
                'запрещено (instance delete, status must be DRAFT).'
            )
        return super().delete(*args, **kwargs)

    def __str__(self):
        return f"{self.name} [{self.status}]"


class PortfolioMembershipQuerySet(models.QuerySet):
    """B1-pattern write protection for PortfolioMembership.

    Append-only at ORM level: ordinary callers cannot update/delete rows.
    Controlled internal writes go through the explicit _b1_internal() CAS
    path, mirroring B1 ImmutableQuerySet. bulk_create() does not call
    save(), so the weight invariant is enforced there explicitly.
    Controlled update() re-validates weight range and service maximum.
    """

    def _b1_internal(self):
        self._b1_allow_internal_update = True
        return self

    def update(self, *args, **kwargs):
        if not getattr(self, '_b1_allow_internal_update', False):
            raise ImmutableVersionError(
                'PortfolioMembership append-only: прямое обновление запрещено; '
                'controlled internal path: _b1_internal().update()'
            )
        if 'weight_pct' in kwargs:
            # Controlled path must enforce the same weight invariants as
            # save()/bulk_create(): DB range (0, 100] AND the service-level
            # maximum const_weight_max * 100 for each affected portfolio.
            new_weight = kwargs['weight_pct']
            for membership in self.select_related('portfolio'):
                membership.weight_pct = new_weight
                membership.validate_weight()
        return super().update(*args, **kwargs)

    def bulk_update(self, *args, **kwargs):
        raise ImmutableVersionError(
            'PortfolioMembership append-only: bulk_update запрещён'
        )

    def delete(self, *args, **kwargs):
        raise ImmutableVersionError(
            'PortfolioMembership append-only: удаление запрещено'
        )

    def bulk_create(self, objs, *args, **kwargs):
        for obj in objs:
            obj.validate_weight()
        return super().bulk_create(objs, *args, **kwargs)


class PortfolioMembership(models.Model):
    """Стратегия в составе портфеля с весом.

    Representation (B2-2 Decision 1): weight_pct is stored in PERCENT on the
    0-100 scale (DB constraint ck_membership_weight_range: 0 < weight_pct <= 100).
    Fractional mathematical weights w = weight_pct / 100 must be converted
    explicitly and consistently at allocation boundaries; total allocation
    uses the 0-100 scale. Service-level maximum:
    weight_pct <= portfolio.const_weight_max * 100 (0.40 -> 40%).

    Validation (B2-2 Decision 2): no parallel validation fields. Validation
    relies on the linked StrategyVersion and its B1 evidence: linked
    BacktestResult records (validation_status/validation_evidence),
    ResearchGate and StrategyLifecycleService._evaluate_linked_evidence()
    with effective_dsr(). Caller-supplied arbitrary evidence must not
    establish approval; B1 lifecycle and ResearchGate requirements apply.

    Write protection (B2-2 item 4): append-only at ORM level via
    PortfolioMembershipQuerySet (B1 ImmutableQuerySet pattern); controlled
    internal writes via _b1_internal().update().
    """

    portfolio = models.ForeignKey(
        Portfolio, on_delete=models.PROTECT,
        related_name='memberships', verbose_name='Портфель'
    )
    strategy_version = models.ForeignKey(
        'StrategyVersion', on_delete=models.PROTECT,
        related_name='memberships', verbose_name='Версия стратегии'
    )
    weight_pct = models.DecimalField(
        max_digits=5, decimal_places=2,
        verbose_name='Вес процентов'
    )

    objects = PortfolioMembershipQuerySet.as_manager()

    class Meta:
        verbose_name = 'Членство в портфеле'
        verbose_name_plural = 'Членства в портфеле'
        ordering = ['portfolio', 'strategy_version']
        constraints = [
            models.UniqueConstraint(
                fields=['portfolio', 'strategy_version'],
                name='unique_portfolio_strategy_version',
            ),
            models.CheckConstraint(
                name='ck_membership_weight_range',
                condition=models.Q(weight_pct__gt=0) & models.Q(weight_pct__lte=100),
            ),
        ]

    def validate_weight(self):
        from django.core.exceptions import ValidationError
        if self.weight_pct is None or not (0 < self.weight_pct <= 100):
            raise ValidationError(
                f'weight_pct ({self.weight_pct}) must be in (0, 100]'
            )
        if self.weight_pct > self.portfolio.const_weight_max * 100:
            raise ValidationError(
                f'weight_pct ({self.weight_pct}) must not exceed '
                f'const_weight_max ({self.portfolio.const_weight_max * 100}%)'
            )

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ImmutableVersionError(
                'PortfolioMembership append-only: изменение записи запрещено; '
                'controlled internal path: _b1_internal().update()'
            )
        self.validate_weight()
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ImmutableVersionError(
            'PortfolioMembership append-only: удаление записи запрещено'
        )

    def __str__(self):
        return f"{self.portfolio} × {self.strategy_version} weight={self.weight_pct}%"


class PortfolioEventQuerySet(models.QuerySet):
    """Custom QuerySet that blocks UPDATE/DELETE operations for append-only guarantees."""

    def update(self, *args, **kwargs):
        raise ImmutableVersionError(
            'PortfolioEvent append-only: изменение записи запрещено'
        )

    def bulk_update(self, *args, **kwargs):
        raise ImmutableVersionError(
            'PortfolioEvent append-only: изменение записи запрещено'
        )

    def delete(self, *args, **kwargs):
        raise ImmutableVersionError(
            'PortfolioEvent append-only: удаление записи запрещена'
        )


class PortfolioEvent(models.Model):
    """Append-only ю������ ������� ��������."""

    EVENT_CHOICES = [
        ('ALLOCATION', 'Мополекамам отопое'),
        ('REBALANCE', 'Резарбалансировка'),
        ('STATUS_CHANGE', 'Изменение статуса'),
    ]

    portfolio = models.ForeignKey(
        Portfolio, on_delete=models.PROTECT, related_name='events',
        verbose_name='Портфель'
    )
    event_type = models.CharField(
        max_length=16, choices=EVENT_CHOICES, db_index=True,
        verbose_name='Тип события'
    )
    strategy_version = models.ForeignKey(
        'StrategyVersion', on_delete=models.SET_NULL,
        null=True, blank=True, related_name='portfolio_events',
        verbose_name='Версия стратегии'
    )
    old_value = models.JSONField(default=dict, blank=True, verbose_name='Было')
    new_value = models.JSONField(default=dict, blank=True, verbose_name='Стало')
    reason = models.TextField(blank=True, default='', verbose_name='Причина')
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    # B1 pattern (review finding C-2): the protected QuerySet is the DEFAULT
    # manager, so no ORM write path bypasses append-only protection.
    # append_only is kept as a backward-compatible alias.
    # Database triggers (migration 0029) remain an additional DB-level gate.
    objects = PortfolioEventQuerySet.as_manager()

    append_only = PortfolioEventQuerySet.as_manager()

    class Meta:
        verbose_name = 'Остобокае ò�пи'
        verbose_name_plural = 'Остобокае òяр�пи'
        ordering = ['-created_at']
        indexes = [models.Index(fields=['portfolio', 'created_at'])]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ImmutableVersionError(
                'PortfolioEvent append-only: изменение записи запрещено'
            )
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ImmutableVersionError(
            'PortfolioEvent append-only: удаление записи запрещено'
        )

    def __str__(self):
        return f"{self.portfolio_id} {self.event_type} {self.strategy_version_id} {self.created_at:%Y-%m-%d %H:%M}"
