from django.conf import settings
from django.db import models
from django.db.models import Q
from apps.exchanges.models import ExchangeAccount, TradingPair


class Position(models.Model):
    SIDE_CHOICES = [
        ('LONG', 'Long'),
        ('SHORT', 'Short'),
    ]
    STATUS_CHOICES = [
        ('OPEN', 'Открыта'),
        ('CLOSED', 'Закрыта'),
    ]
    MODE_CHOICES = [
        ('PAPER', 'Paper Trading'),
        ('LIVE', 'Реальная торговля'),
        ('MANUAL', 'Ручная (по сигналу)'),
    ]

    account = models.ForeignKey(ExchangeAccount, on_delete=models.CASCADE, related_name='positions')
    pair = models.ForeignKey(TradingPair, on_delete=models.CASCADE, related_name='positions')
    mode = models.CharField(max_length=8, choices=MODE_CHOICES, default='PAPER')
    side = models.CharField(max_length=8, choices=SIDE_CHOICES)
    status = models.CharField(max_length=8, choices=STATUS_CHOICES, default='OPEN')
    
    entry_price = models.DecimalField(max_digits=18, decimal_places=8)
    current_price = models.DecimalField(max_digits=18, decimal_places=8, null=True, blank=True)
    exit_price = models.DecimalField(max_digits=18, decimal_places=8, null=True, blank=True)
    
    size = models.DecimalField(max_digits=18, decimal_places=8, help_text="Объем в базовом активе")
    leverage = models.PositiveIntegerField(default=1)
    
    stop_loss_price = models.DecimalField(max_digits=18, decimal_places=8, null=True, blank=True)
    initial_stop_price = models.DecimalField(
        max_digits=18, decimal_places=8, null=True, blank=True,
        help_text="Начальный стоп-лосс для расчёта 1R и ступенчатого трейлинга",
    )
    trailing_step_r = models.DecimalField(
        max_digits=5, decimal_places=2, null=True, blank=True,
        help_text="Шаг ступенчатого трейлинга в R (например 1.00 или 0.75)",
    )
    strategy_name = models.CharField(max_length=32, blank=True, default='')
    take_profit_price = models.DecimalField(max_digits=18, decimal_places=8, null=True, blank=True)
    
    realized_pnl = models.DecimalField(max_digits=18, decimal_places=4, default=0.0)
    unrealized_pnl = models.DecimalField(max_digits=18, decimal_places=4, default=0.0)
    funding_paid = models.DecimalField(
        max_digits=18, decimal_places=6, default=0.0,
        help_text="Накопленные funding-выплаты: отрицательные — заплатили, положительные — получили",
    )
    last_funding_at = models.DateTimeField(null=True, blank=True, help_text="Последний учтённый funding-расчет")
    
    opened_at = models.DateTimeField(auto_now_add=True)
    closed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = "Торговая позиция"
        verbose_name_plural = "Торговые позиции"

    def __str__(self):
        return f"[{self.mode}] {self.side} {self.pair.symbol} x{self.leverage} ({self.status}) PnL: ${self.realized_pnl:.2f}"


class Order(models.Model):
    ORDER_TYPE_CHOICES = [
        ('LIMIT', 'Limit'),
        ('MARKET', 'Market'),
        ('STOP_MARKET', 'Stop Loss Market'),
        ('TAKE_PROFIT_MARKET', 'Take Profit Market'),
    ]
    STATUS_CHOICES = [
        ('NEW', 'Создан'),
        ('FILLED', 'Исполнен'),
        ('CANCELLED', 'Отменен'),
        ('REJECTED', 'Отклонен'),
    ]

    position = models.ForeignKey(Position, on_delete=models.CASCADE, null=True, blank=True, related_name='orders')
    account = models.ForeignKey(
        ExchangeAccount, on_delete=models.CASCADE, null=True, blank=True, related_name='orders',
    )
    symbol = models.CharField(max_length=64, blank=True)
    client_order_id = models.CharField(
        max_length=64, unique=True, null=True, blank=True,
        help_text="Идемпотентный ID ордера (orderLinkId/newClientOrderId)",
    )
    exchange_order_id = models.CharField(max_length=128, blank=True, null=True)
    order_type = models.CharField(max_length=24, choices=ORDER_TYPE_CHOICES, default='LIMIT')
    side = models.CharField(max_length=8, choices=Position.SIDE_CHOICES)
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default='NEW')
    
    price = models.DecimalField(max_digits=18, decimal_places=8, null=True, blank=True)
    amount = models.DecimalField(max_digits=18, decimal_places=8)
    filled_amount = models.DecimalField(max_digits=18, decimal_places=8, default=0.0)
    average_price = models.DecimalField(max_digits=18, decimal_places=8, null=True, blank=True)
    fee = models.DecimalField(max_digits=18, decimal_places=6, default=0.0)
    
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Ордер"
        verbose_name_plural = "Ордера"

    def __str__(self):
        return f"{self.order_type} {self.side} {self.amount} ({self.status})"


class ReconciliationEvent(models.Model):
    """
    Событие сверки локального состояния с биржей.

    ORPHAN_POSITION — на бирже есть позиция, которой нет в локальной БД;
    PHANTOM_CLOSE — локальная LIVE-позиция исчезла с биржи и закрытие
    подтверждено филлом или статусом биржевого стопа;
    RECONCILIATION_UNVERIFIED — позиция исчезла, но подтверждения нет;
    STOP_FAILURE — не удалось подтвердить/перенести защитный стоп;
    STOP_RESTORED — стоп отсутствовал на бирже и был выставлен заново.
    """
    SEVERITY_CHOICES = [
        ('INFO', 'Информация'),
        ('WARNING', 'Предупреждение'),
        ('CRITICAL', 'Критично'),
    ]
    KIND_CHOICES = [
        ('ORPHAN_POSITION', 'Позиция-сирота на бирже'),
        ('PHANTOM_CLOSE', 'Позиция закрыта на бирже'),
        ('STOP_FAILURE', 'Сбой защитного стопа'),
        ('STOP_RESTORED', 'Защитный стоп восстановлен'),
        ('RECONCILIATION_UNVERIFIED', 'Закрытие не подтверждено независимым источником'),
        ('RECONCILIATION_ERROR', 'Ошибка сверки'),
        ('STREAM_FILL', 'Филл из user data stream'),
    ]

    account = models.ForeignKey(ExchangeAccount, on_delete=models.CASCADE, related_name='reconciliation_events')
    kind = models.CharField(max_length=32, choices=KIND_CHOICES)
    severity = models.CharField(max_length=16, choices=SEVERITY_CHOICES, default='WARNING')
    symbol = models.CharField(max_length=64, blank=True)
    message = models.TextField()
    resolved = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Событие сверки"
        verbose_name_plural = "События сверки"
        ordering = ('-created_at',)
        indexes = [models.Index(fields=['account', '-created_at'])]

    def __str__(self):
        return f"[{self.severity}] {self.kind} {self.symbol}: {self.message[:80]}"

class SignalIdea(models.Model):
    """First sighting for manual review, independent of the proposal lifecycle."""
    account = models.ForeignKey(ExchangeAccount, on_delete=models.CASCADE)
    pair = models.ForeignKey(TradingPair, on_delete=models.CASCADE)
    strategy = models.CharField(max_length=128, blank=True)
    timeframe = models.CharField(max_length=8, blank=True)
    side = models.CharField(max_length=8, choices=Position.SIDE_CHOICES)
    signal_at = models.DateTimeField(null=True)
    source = models.CharField(max_length=16)
    source_id = models.PositiveBigIntegerField()
    signal = models.JSONField()
    expires_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)
    original_group = models.CharField(max_length=16)
    reason = models.TextField()
    comparable = models.BooleanField(default=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['account', 'pair', 'strategy', 'timeframe', 'side', 'signal_at'],
                name='unique_signal_idea',
            ),
            models.UniqueConstraint(
                fields=['account', 'pair', 'strategy', 'timeframe', 'side', 'source', 'source_id'],
                condition=Q(signal_at__isnull=True), name='unique_undated_signal_idea',
            ),
        ]

    @property
    def identity(self):
        stamp = self.signal_at or (self.source, self.source_id)
        return self.pair_id, self.strategy, self.timeframe, self.side, stamp


class SignalReview(models.Model):
    VERDICTS = [('CONFIRM', 'Подтверждает'), ('WAIT', 'Ждать'), ('REJECT', 'Отклоняет'), ('NONE', 'Нет заключения')]
    idea = models.ForeignKey(SignalIdea, related_name='reviews', on_delete=models.CASCADE)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    requested_at = models.DateTimeField()
    answered_at = models.DateTimeField()
    price = models.DecimalField(max_digits=20, decimal_places=8, null=True)
    price_at = models.DateTimeField(null=True)
    radar_snapshot_at = models.DateTimeField(null=True)
    price_source = models.CharField(max_length=8, blank=True)
    answer = models.TextField()
    verdict = models.CharField(max_length=8, choices=VERDICTS)


class TradeProposal(models.Model):
    """Hybrid-mode trade proposal awaiting explicit user confirmation."""
    STATUS_CHOICES = [
        ('PENDING', 'Pending'),
        ('CONFIRMED', 'Confirmed'),
        ('REJECTED', 'Rejected'),
        ('EXPIRED', 'Expired'),
        ('FAILED', 'Failed'),
    ]
    MODE_CHOICES = [
        ('PAPER', 'Paper'),
        ('LIVE', 'Live'),
        ('MANUAL', 'Manual Signal'),
    ]

    account = models.ForeignKey(
        ExchangeAccount, on_delete=models.CASCADE, related_name='trade_proposals',
    )
    pair = models.ForeignKey(
        TradingPair, on_delete=models.CASCADE, related_name='trade_proposals',
    )
    mode = models.CharField(max_length=8, choices=MODE_CHOICES, default='PAPER')
    side = models.CharField(max_length=8, choices=Position.SIDE_CHOICES)
    size_usd = models.DecimalField(max_digits=18, decimal_places=8)
    entry_price = models.DecimalField(max_digits=18, decimal_places=8)
    stop_loss_price = models.DecimalField(max_digits=18, decimal_places=8)
    take_profit_price = models.DecimalField(
        max_digits=18, decimal_places=8, null=True, blank=True,
    )
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default='PENDING')
    reason = models.TextField(blank=True)
    signal = models.JSONField(default=dict, blank=True)
    execution_error = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(db_index=True)
    decided_at = models.DateTimeField(null=True, blank=True)

    position = models.ForeignKey(
        Position,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='source_proposals',
    )
    outcome_status = models.CharField(max_length=24, blank=True, default='', db_index=True)
    outcome_mode = models.CharField(max_length=16, blank=True, default='')
    outcome_is_final = models.BooleanField(default=False, db_index=True)
    outcome_pnl_usd = models.DecimalField(max_digits=18, decimal_places=4, null=True, blank=True)
    outcome_pnl_pct = models.FloatField(null=True, blank=True)
    outcome_r = models.FloatField(null=True, blank=True)
    outcome_exit_price = models.DecimalField(max_digits=18, decimal_places=8, null=True, blank=True)
    outcome_mfe_r = models.FloatField(null=True, blank=True)
    outcome_mae_r = models.FloatField(null=True, blank=True)
    outcome_bars_checked = models.PositiveIntegerField(default=0)
    outcome_evaluated_at = models.DateTimeField(null=True, blank=True)
    outcome_entry_type = models.CharField(max_length=12, blank=True, default='')
    outcome_failure_reason = models.CharField(max_length=24, blank=True, default='')
    macro_regime = models.CharField(max_length=16, blank=True, default='', db_index=True)

    class Meta:
        ordering = ('-created_at',)
        indexes = [
            models.Index(fields=['account', 'status', '-created_at']),
            models.Index(fields=['status', 'expires_at']),
            models.Index(fields=['account', 'status', 'outcome_is_final']),
        ]
        constraints = [
            # У пары может быть только одна активная карточка: два процесса,
            # одновременно прошедшие проверку «уже есть?», иначе создавали
            # дубль и удваивали статистику.
            models.UniqueConstraint(
                fields=['account', 'pair'],
                condition=Q(status='PENDING'),
                name='uniq_pending_proposal_per_pair',
            ),
        ]

    def __str__(self):
        return (
            f"[{self.status}] {self.side} {self.pair.symbol} "
            f"${self.size_usd} ({self.mode})"
        )

    @property
    def is_expired(self):
        from django.utils import timezone
        return self.expires_at <= timezone.now()
