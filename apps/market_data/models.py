import uuid

from django.db import models
from apps.exchanges.models import TradingPair

from .orderbook_execution import EXECUTION_STATUSES


class Candle(models.Model):
    TIMEFRAME_CHOICES = [
        ('5m', '5 минут'),
        ('15m', '15 минут'),
        ('1h', '1 час'),
        ('4h', '4 часа'),
        ('1d', '1 день'),
    ]

    pair = models.ForeignKey(TradingPair, on_delete=models.CASCADE, related_name='candles')
    timeframe = models.CharField(max_length=8, choices=TIMEFRAME_CHOICES, default='1h')
    timestamp = models.DateTimeField(db_index=True)
    open = models.DecimalField(max_digits=18, decimal_places=8)
    high = models.DecimalField(max_digits=18, decimal_places=8)
    low = models.DecimalField(max_digits=18, decimal_places=8)
    close = models.DecimalField(max_digits=18, decimal_places=8)
    volume = models.DecimalField(max_digits=24, decimal_places=8)

    class Meta:
        verbose_name = "Свеча (OHLCV)"
        verbose_name_plural = "Свечи (OHLCV)"
        unique_together = ('pair', 'timeframe', 'timestamp')
        indexes = [
            models.Index(fields=['pair', 'timeframe', '-timestamp']),
        ]

    def __str__(self):
        return f"{self.pair.symbol} [{self.timeframe}] {self.timestamp} Close={self.close}"


class DerivativesMetric(models.Model):
    """
    Метрики деривативов: Funding Rate и Open Interest (OI).
    Ядро альфы системы: отслеживание перегретости позиций и ликвидаций.
    """
    pair = models.ForeignKey(TradingPair, on_delete=models.CASCADE, related_name='metrics')
    timestamp = models.DateTimeField(db_index=True)
    funding_rate = models.DecimalField(max_digits=12, decimal_places=8, help_text="Текущая ставка финансирования (например: 0.0001 = 0.01%)")
    predicted_funding_rate = models.DecimalField(max_digits=12, decimal_places=8, null=True, blank=True)
    open_interest = models.DecimalField(max_digits=24, decimal_places=4, help_text="Открытый интерес в контрактах/монетах")
    open_interest_usd = models.DecimalField(max_digits=24, decimal_places=2, null=True, blank=True, help_text="OI в долларовом эквиваленте")
    mark_price = models.DecimalField(max_digits=18, decimal_places=8, null=True, blank=True)
    spot_price = models.DecimalField(
        max_digits=18, decimal_places=8, null=True, blank=True,
        help_text="Цена spot-ноги (BTC/USDT, ETH/USDT) для расчёта basis carry",
    )
    next_funding_time = models.DateTimeField(
        null=True, blank=True, db_index=True,
        help_text="Момент следующего funding-расчета на бирже (UTC)",
    )

    class Meta:
        verbose_name = "Метрика деривативов (Funding & OI)"
        verbose_name_plural = "Метрики деривативов (Funding & OI)"
        unique_together = ('pair', 'timestamp')
        indexes = [
            models.Index(fields=['pair', '-timestamp']),
        ]

    def __str__(self):
        return f"{self.pair.symbol} {self.timestamp} FR={self.funding_rate*100:.4f}% OI=${self.open_interest_usd or 0:,.0f}"


class FundingHistory(models.Model):
    """
    Исторические расчётные ставки funding (settled), а не 5-минутные снимки.

    Используется для честного бэктеста и carry-сканера: именно эти ставки
    биржа фактически начисляет/списывает на расчётных границах.
    """
    pair = models.ForeignKey(TradingPair, on_delete=models.CASCADE, related_name='funding_history')
    timestamp = models.DateTimeField(db_index=True, help_text="Момент расчёта funding (UTC)")
    rate = models.DecimalField(max_digits=14, decimal_places=10)
    interval_hours = models.PositiveSmallIntegerField(default=8)
    source = models.CharField(max_length=32, blank=True)

    class Meta:
        verbose_name = "История Funding"
        verbose_name_plural = "История Funding"
        unique_together = ('pair', 'timestamp')
        indexes = [models.Index(fields=['pair', '-timestamp'])]

    def __str__(self):
        return f"{self.pair.symbol} {self.timestamp} FR={self.rate*100:.4f}%"


class OpenInterestHistory(models.Model):
    """Исторические снимки открытого интереса с привязкой к паре и бирже."""
    pair = models.ForeignKey(TradingPair, on_delete=models.CASCADE, related_name='oi_history')
    timestamp = models.DateTimeField(db_index=True)
    open_interest = models.DecimalField(max_digits=24, decimal_places=4, default=0)
    open_interest_usd = models.DecimalField(max_digits=24, decimal_places=2, null=True, blank=True)
    mark_price = models.DecimalField(max_digits=18, decimal_places=8, null=True, blank=True)
    source = models.CharField(max_length=32, blank=True)

    class Meta:
        verbose_name = "История Open Interest"
        verbose_name_plural = "История Open Interest"
        unique_together = ('pair', 'timestamp')
        indexes = [models.Index(fields=['pair', '-timestamp'])]

    def __str__(self):
        return f"{self.pair.symbol} {self.timestamp} OI=${self.open_interest_usd or 0:,.0f}"


class CarrySnapshot(models.Model):
    """
    Результат carry-сканера: сколько платит funding после комиссий,
    slippage и деления капитала между spot и perp.
    """
    pair = models.ForeignKey(TradingPair, on_delete=models.CASCADE, related_name='carry_snapshots')
    timestamp = models.DateTimeField(db_index=True)
    funding_rate = models.DecimalField(max_digits=14, decimal_places=10)
    interval_hours = models.PositiveSmallIntegerField(default=8)
    gross_apr_pct = models.DecimalField(max_digits=12, decimal_places=4)
    net_apr_pct = models.DecimalField(max_digits=12, decimal_places=4)
    fee_drag_pct = models.DecimalField(max_digits=12, decimal_places=4, default=0)
    funding_30d_apr_pct = models.DecimalField(max_digits=12, decimal_places=4, null=True, blank=True)
    negative_funding_share_pct = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True)
    capital_split_pct = models.DecimalField(max_digits=5, decimal_places=2, default=50.0)
    sample_days = models.DecimalField(max_digits=8, decimal_places=2, default=0)
    is_actionable = models.BooleanField(default=False)
    note = models.CharField(max_length=255, blank=True)

    class Meta:
        verbose_name = "Carry-снимок"
        verbose_name_plural = "Carry-снимки"
        unique_together = ('pair', 'timestamp')
        indexes = [models.Index(fields=['pair', '-timestamp'])]

    def __str__(self):
        return f"{self.pair.symbol} net APR={self.net_apr_pct}%"


class MacroSeriesPoint(models.Model):
    """Точка макроэкономического или фундаментального временного ряда с временем публикации."""

    series_code = models.CharField(max_length=64, db_index=True)
    source = models.CharField(max_length=32)
    observation_date = models.DateField(db_index=True)
    published_at = models.DateTimeField(db_index=True)
    value = models.DecimalField(max_digits=20, decimal_places=6)

    class Meta:
        verbose_name = "Макро-точка"
        verbose_name_plural = "Макро-ряды"
        unique_together = ('series_code', 'observation_date')
        indexes = [
            models.Index(fields=['series_code', 'published_at']),
        ]

    def __str__(self):
        return f"{self.series_code} [{self.observation_date}] = {self.value}"


class GeopoliticalEvent(models.Model):
    """Геополитическое или макроэкономическое событие из внешних лент."""

    external_id = models.CharField(max_length=128, unique=True)
    source = models.CharField(max_length=32)
    event_date = models.DateField(db_index=True)
    published_at = models.DateTimeField(db_index=True)
    region = models.CharField(max_length=32, default='global')
    topic = models.CharField(max_length=32, default='other')
    title = models.CharField(max_length=300)
    summary = models.TextField(blank=True)
    severity = models.PositiveSmallIntegerField(default=1)
    tone = models.FloatField(null=True, blank=True)
    fatalities = models.PositiveIntegerField(null=True, blank=True)
    url = models.URLField(max_length=500, blank=True)

    class Meta:
        verbose_name = "Геополитическое событие"
        verbose_name_plural = "Геополитические события"
        indexes = [
            models.Index(fields=['published_at', 'region']),
        ]

    def __str__(self):
        return f"[{self.event_date}] {self.region}/{self.topic}: {self.title[:60]}"


class MoveScan(models.Model):
    account = models.OneToOneField('exchanges.ExchangeAccount', on_delete=models.CASCADE)
    seen_at = models.DateTimeField()
    snapshot = models.JSONField(default=dict)


class MoveEvent(models.Model):
    event_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False, db_index=True)
    account = models.ForeignKey('exchanges.ExchangeAccount', on_delete=models.CASCADE)
    symbol = models.CharField(max_length=100)
    alerted_at = models.DateTimeField()
    stage = models.CharField(max_length=16)
    evidence = models.JSONField(default=dict)
    observation = models.JSONField(default=dict)
    control_symbol = models.CharField(max_length=100, blank=True)
    control = models.JSONField(default=dict)
    finished = models.BooleanField(default=False)
    algorithm = models.CharField(max_length=32, default='PRICE_MOMENTUM_V1', db_index=True)
    model_version = models.CharField(max_length=32, default='v1')

    class Meta:
        indexes = [
            models.Index(fields=['account', '-alerted_at']),
            models.Index(fields=['algorithm', 'account', '-alerted_at'],
                         name='move_alg_acct_alert_idx'),
        ]


class MoveFeatureSnapshot(models.Model):
    WINDOW_CHOICES = [
        ('1s', '1 секунда'),
        ('10s', '10 секунд'),
        ('30s', '30 секунд'),
        ('1m', '1 минута'),
        ('5m', '5 минут'),
    ]

    event = models.ForeignKey(
        MoveEvent, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='feature_snapshots',
    )
    account = models.ForeignKey('exchanges.ExchangeAccount', on_delete=models.CASCADE)
    symbol = models.CharField(max_length=100)
    algorithm = models.CharField(max_length=32)
    model_version = models.CharField(max_length=32)
    captured_at = models.DateTimeField(db_index=True)
    window = models.CharField(max_length=16, choices=WINDOW_CHOICES)
    features = models.JSONField(default=dict)
    quality = models.JSONField(default=dict)
    sequence = models.BigIntegerField(null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=['account', 'symbol', 'algorithm', 'captured_at']),
            models.Index(fields=['event', 'captured_at']),
            models.Index(fields=['algorithm', 'model_version', 'captured_at']),
        ]


class MoveBookSnapshot(models.Model):
    SNAPSHOT_TYPES = [
        ('REST_SNAPSHOT', 'REST snapshot'),
        ('WS_SNAPSHOT', 'WebSocket snapshot'),
        ('RECONSTRUCTED', 'Reconstructed snapshot'),
    ]

    event = models.ForeignKey(
        MoveEvent, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='book_snapshots',
    )
    account = models.ForeignKey('exchanges.ExchangeAccount', on_delete=models.CASCADE)
    symbol = models.CharField(max_length=100)
    algorithm = models.CharField(max_length=32)
    model_version = models.CharField(max_length=32)
    exchange_timestamp = models.DateTimeField(null=True, blank=True)
    received_at = models.DateTimeField(db_index=True)
    sequence = models.BigIntegerField(null=True, blank=True)
    update_id = models.BigIntegerField(null=True, blank=True)
    snapshot_type = models.CharField(max_length=24, choices=SNAPSHOT_TYPES, default='REST_SNAPSHOT')
    is_valid = models.BooleanField(default=False)
    invalid_reason = models.CharField(max_length=255, blank=True)
    bids = models.JSONField(default=list)
    asks = models.JSONField(default=list)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=['account', 'symbol', 'received_at']),
            models.Index(fields=['event', 'received_at']),
            models.Index(fields=['is_valid', 'received_at']),
        ]


class MoveExecution(models.Model):
    STATUS_CHOICES = [(status, status) for status in EXECUTION_STATUSES]

    event = models.ForeignKey(MoveEvent, on_delete=models.PROTECT, related_name='executions')
    execution_status = models.CharField(max_length=24, choices=STATUS_CHOICES, default='PENDING')
    notional_usd = models.DecimalField(max_digits=18, decimal_places=2, default=100)
    quantity = models.DecimalField(max_digits=24, decimal_places=10, null=True, blank=True)
    entry_vwap = models.DecimalField(max_digits=24, decimal_places=10, null=True, blank=True)
    exit_vwap = models.DecimalField(max_digits=24, decimal_places=10, null=True, blank=True)
    entry_available_usd = models.DecimalField(max_digits=24, decimal_places=4, null=True, blank=True)
    exit_available_usd = models.DecimalField(max_digits=24, decimal_places=4, null=True, blank=True)
    entry_slippage_bps = models.DecimalField(max_digits=20, decimal_places=6, null=True, blank=True)
    exit_slippage_bps = models.DecimalField(max_digits=20, decimal_places=6, null=True, blank=True)
    fees_usd = models.DecimalField(max_digits=18, decimal_places=8, default=0)
    funding_usd = models.DecimalField(max_digits=18, decimal_places=8, default=0)
    net_pnl_usd = models.DecimalField(max_digits=18, decimal_places=8, null=True, blank=True)
    invalid_reason = models.CharField(max_length=255, blank=True)
    entry_book = models.ForeignKey(
        MoveBookSnapshot, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='entry_executions',
    )
    exit_book = models.ForeignKey(
        MoveBookSnapshot, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='exit_executions',
    )
    diagnostics = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            models.Index(fields=['event', '-created_at']),
            models.Index(fields=['execution_status', 'created_at']),
        ]

from .liquidity_hunter import models as _liquidity_hunter_models  # noqa: F401
