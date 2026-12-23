"""Модели хранения LIQUIDITY_HUNTER (app_label=market_data)."""
from __future__ import annotations

import uuid

from django.db import models

from ..orderbook_execution import EXECUTION_STATUSES


class LiquidityHunterEvent(models.Model):
    STATE_CHOICES = [
        ('OBSERVED', 'OBSERVED'), ('CONFIRMED', 'CONFIRMED'),
        ('ACTIVE', 'ACTIVE'), ('RESOLVED', 'RESOLVED'),
        ('INVALID_DATA', 'INVALID_DATA'), ('STALE_BOOK', 'STALE_BOOK'),
        ('INSUFFICIENT_LIQUIDITY', 'INSUFFICIENT_LIQUIDITY'),
        ('EXPIRED', 'EXPIRED'), ('CONFLICTING_FLOW', 'CONFLICTING_FLOW'),
    ]
    event_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False, db_index=True)
    account = models.ForeignKey('exchanges.ExchangeAccount', on_delete=models.CASCADE)
    symbol = models.CharField(max_length=100, db_index=True)
    side = models.CharField(max_length=8, choices=[('LONG', 'LONG'), ('SHORT', 'SHORT')])
    event_type = models.CharField(max_length=32)
    algorithm = models.CharField(max_length=32, default='LIQUIDITY_HUNTER_V1', db_index=True)
    model_version = models.CharField(max_length=32, default='v1')
    state = models.CharField(max_length=24, choices=STATE_CHOICES, default='OBSERVED', db_index=True)
    detected_at = models.DateTimeField(db_index=True)
    activated_at = models.DateTimeField(null=True, blank=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    long_score = models.FloatField(null=True, blank=True)
    short_score = models.FloatField(null=True, blank=True)
    score_diff = models.FloatField(null=True, blank=True)
    confirming_factors = models.JSONField(default=list)
    features = models.JSONField(default=dict)
    episode_id = models.UUIDField(null=True, blank=True, db_index=True)
    cooldown_until = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        app_label = 'market_data'
        indexes = [
            models.Index(fields=['account', 'symbol', '-detected_at']),
            models.Index(fields=['algorithm', 'state', '-detected_at']),
            models.Index(fields=['episode_id']),
        ]


class LiquidityHunterBookSnapshot(models.Model):
    SNAPSHOT_TYPES = [
        ('REST_SNAPSHOT', 'REST snapshot'),
        ('WS_SNAPSHOT', 'WebSocket snapshot'),
        ('RECONSTRUCTED', 'Reconstructed snapshot'),
    ]
    event = models.ForeignKey(
        LiquidityHunterEvent, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='book_snapshots',
    )
    account = models.ForeignKey('exchanges.ExchangeAccount', on_delete=models.CASCADE)
    symbol = models.CharField(max_length=100)
    exchange_timestamp = models.DateTimeField(null=True, blank=True)
    received_at = models.DateTimeField(db_index=True)
    sequence = models.BigIntegerField(null=True, blank=True)
    update_id = models.BigIntegerField(null=True, blank=True)
    snapshot_type = models.CharField(max_length=24, choices=SNAPSHOT_TYPES, default='REST_SNAPSHOT')
    is_valid = models.BooleanField(default=False)
    invalid_reason = models.CharField(max_length=255, blank=True)
    best_bid = models.DecimalField(max_digits=24, decimal_places=10, null=True, blank=True)
    best_ask = models.DecimalField(max_digits=24, decimal_places=10, null=True, blank=True)
    spread_bps = models.DecimalField(max_digits=20, decimal_places=6, null=True, blank=True)
    bids = models.JSONField(default=list)
    asks = models.JSONField(default=list)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        app_label = 'market_data'
        indexes = [
            models.Index(fields=['account', 'symbol', 'received_at']),
            models.Index(fields=['event', 'received_at']),
            models.Index(fields=['is_valid', 'received_at']),
        ]


class LiquidityHunterFeatureSnapshot(models.Model):
    event = models.ForeignKey(
        LiquidityHunterEvent, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='feature_snapshots',
    )
    account = models.ForeignKey('exchanges.ExchangeAccount', on_delete=models.CASCADE)
    symbol = models.CharField(max_length=100)
    algorithm = models.CharField(max_length=32, default='LIQUIDITY_HUNTER_V1')
    model_version = models.CharField(max_length=32, default='v1')
    captured_at = models.DateTimeField(db_index=True)
    features = models.JSONField(default=dict)
    quality = models.JSONField(default=dict)
    sequence = models.BigIntegerField(null=True, blank=True)

    class Meta:
        app_label = 'market_data'
        indexes = [
            models.Index(fields=['account', 'symbol', 'captured_at']),
            models.Index(fields=['event', 'captured_at']),
            models.Index(fields=['algorithm', 'model_version', 'captured_at']),
        ]


class LiquidityHunterTrade(models.Model):
    symbol = models.CharField(max_length=100, db_index=True)
    trade_id = models.CharField(max_length=128)
    exchange_timestamp = models.DateTimeField(db_index=True)
    received_at = models.DateTimeField(db_index=True)
    price = models.DecimalField(max_digits=24, decimal_places=10)
    quantity = models.DecimalField(max_digits=24, decimal_places=10)
    quote_value = models.DecimalField(max_digits=24, decimal_places=10)
    taker_side = models.CharField(max_length=8, choices=[('Buy', 'Buy'), ('Sell', 'Sell')])
    metadata = models.JSONField(default=dict)

    class Meta:
        app_label = 'market_data'
        constraints = [
            models.UniqueConstraint(fields=['symbol', 'trade_id'], name='lh_trade_symbol_id_uniq'),
        ]
        indexes = [
            models.Index(fields=['symbol', '-exchange_timestamp']),
        ]


class LiquidityHunterOutcome(models.Model):
    event = models.ForeignKey(
        LiquidityHunterEvent, on_delete=models.CASCADE, related_name='outcomes',
    )
    horizon_seconds = models.PositiveIntegerField()
    return_long = models.FloatField(null=True, blank=True)
    return_short = models.FloatField(null=True, blank=True)
    mfe_long = models.FloatField(null=True, blank=True)
    mae_long = models.FloatField(null=True, blank=True)
    mfe_short = models.FloatField(null=True, blank=True)
    mae_short = models.FloatField(null=True, blank=True)
    time_to_mfe_seconds = models.FloatField(null=True, blank=True)
    time_to_mae_seconds = models.FloatField(null=True, blank=True)
    realized = models.FloatField(null=True, blank=True)
    extra = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        app_label = 'market_data'
        constraints = [
            models.UniqueConstraint(fields=['event', 'horizon_seconds'], name='lh_outcome_event_horizon_uniq'),
        ]
        indexes = [models.Index(fields=['event', 'horizon_seconds'])]


class LiquidityHunterExecution(models.Model):
    STATUS_CHOICES = [(status, status) for status in EXECUTION_STATUSES]
    event = models.ForeignKey(
        LiquidityHunterEvent, on_delete=models.PROTECT, related_name='executions',
    )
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
        LiquidityHunterBookSnapshot, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='entry_executions',
    )
    exit_book = models.ForeignKey(
        LiquidityHunterBookSnapshot, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='exit_executions',
    )
    diagnostics = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = 'market_data'
        indexes = [
            models.Index(fields=['event', '-created_at']),
            models.Index(fields=['execution_status', 'created_at']),
        ]
