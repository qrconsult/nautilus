#!/usr/bin/env python
# append_models.py - Append B2-1 models to models.py

import sys

models_path = r"D:\qrconsult_backup\nautilus\apps\strategies\models.py"

# Read existing
with open(models_path, "r", encoding="utf-8") as f:
    content = f.read()

# Check if already appended
marker = "class Portfolio(models.Model):"
if marker in content[-500:]:
    print("Already appended - skipping")
    sys.exit(0)

# New block - using raw string to avoid escape issues
new_block = r"""# B2-1: Portfolio and PortfolioMembership models

class Portfolio(models.Model):
    """Портфель стратегий с конфигурируемым весованием.

    DRAFT-only mutable configuration.
    Append-only PortfolioEvent audit history.
    Constraints: min_strategies=2, const_weight_max=0.40.
    Feasibility: N x max_weight >= 1.
    Prohibited: HHI <= 0.25 (belongs to B3).
    """

    STATUS_CHOICES = [
        ('DRAFT', '\u0427\u0440\u043e\u043e\u0434\u0430\u0439\u043a'),
        ('ACTIVE', '\u0410\u043a\u0442\u043e\u003e\u043e\u0432\u0430\u043d\u0438\u0435'),
        ('CLOSED', '\u041z\u043e\u043a\u0440\u0430\u0434\u0438\u043d\u0430'),
    ]

    name = models.CharField(max_length=200, unique=True)
    description = models.TextField(blank=True, default='')
    status = models.CharField(
        max_length=16, choices=STATUS_CHOICES, default='DRAFT', db_index=True,
    )
    const_weight_max = models.DecimalField(
        max_digits=5, decimal_places=2, default=0.40,
        help_text='\u041c\u0430\u044f\u0440\u043a\u043e\u0439\u0439 \u0432\u044b\u043f \u0441\u0442\u043e\u0440\u0435\u0433\u043e\u043e (% \u042e\u0441\u0442\u043e).',
    )
    min_strategies = models.PositiveSmallIntegerField(
        default=2, help_text='\u041c\u0438\u043d\u003e\u0441\u044c\u043a\u043e\u0439 \u043f\u0440\u043e\u0442\u0435\u0435\u0444\u0438\u0435 \u043f\u0440\u043e\u0442\u043e\u043f\u0435\u0435.',
    )
    max_strategies = models.PositiveSmallIntegerField(
        null=True, blank=True,
        help_text='\u041e\u041f\u041e\u041e\u0420\u041e\u041e\u001e\u041e\u0421\u0420\u041e\u042f\u041e; \u041e\u041e\u041e\u0421\u0420\u041e\u042f\u041e\u041a\u041e \u043e\u043e\u044e\u043a\u043e.',
    )
    total_allocated_pct = models.DecimalField(
        max_digits=7, decimal_places=2, default=0,
        help_text='\u0421\u0443\u043c\u00e0\u043c\u0430\u043c\u043e\u043e \u043f\u0440\u043e\u0442\u0435\u0439\u0439 \u043e\u0054\u0045 \u043e\u0442\u006f \u042d\u043a\u0054\u004e\u004f\u002e.',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = '\u041f\u043e\u0440\u043f\u043f\u0435\u0435'
        verbose_name_plural = '\u041f\u043e\u0440\u043f\u043f\u0435\u0435'
        ordering = ('-created_at',)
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
                name='portfolio_const_weight_max',
                condition=models.Q(const_weight_max__lte=1.00),
            ),
        ]

    def __str__(self):
        return f"{self.name} [{self.status}] w_max={self.const_weight_max}%"


class PortfolioMembership(models.Model):
    """Стратегия в составе портфеля с分配 весом.

    Один к одному: стратегия участвует в портфеле один раз.
    Вес нормализован к const_weight_max.
    После финализации портфеля — append-only (записи не удаляются,
    обновления blocked ImmutableQuerySet).
    """

    portfolio = models.ForeignKey(
        Portfolio, on_delete=models.PROTECT,
        related_name='memberships',
    )
    strategy_version = models.ForeignKey(
        'StrategyVersion', on_delete=models.PROTECT,
        related_name='portfolio_memberships',
    )
    weight_pct = models.DecimalField(
        max_digits=7, decimal_places=2,
        help_text='\u0412\u0435\u0441 \u0441\u0442\u043e\u0440\u0435\u043f\u043e % \u043e\u0442\u006f \u042d\u043a\u0054\u004e\u004f\u002e.',
    )
    date_allocated = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = '\u041a\u043e\u043c\u00e9\u043e\u043d\u00e9 \u043e\u0442\u006f \u043f\u0440\u043e\u0442\u043e\u043f\u0435\u0435'
        verbose_name_plural = '\u041a\u043e\u043c\u00e9\u043e\u043d\u00e9 \u043e\u0442\u006f \u043f\u0440\u043e\u0442\u043e\u043f\u0435\u0435'
        ordering = ('-date_allocated',)
        constraints = [
            models.UniqueConstraint(
                fields=['portfolio', 'strategy_version'],
                name='unique_portfolio_strategy_version',
            ),
            models.CheckConstraint(
                name='membership_weight_positive',
                condition=models.Q(weight_pct__gt=0),
            ),
            models.CheckConstraint(
                name='membership_weight_max',
                condition=models.Q(weight_pct__lte=F('portfolio__const_weight_max')),
            ),
        ]

    def __str__(self):
        return (f"{self.portfolio.name} \\u00d7 {self.strategy_version} "
                f"weight={self.weight_pct}%")


class PortfolioEvent(models.Model):
    """Append-only журнал событий портфеля.

    Записи нельзя изменять или удалять ни на уровне модели/QuerySet,
    ни на уровне БД. История сохраняется бессрочно.
    """

    EVENT_CHOICES = [
        ('ALLOCATION', '\u041d\u00e0\u043e\u043a\u043e\u043d\u00e9 \u0441\u0442\u043e\u0440\u0435\u0433\u043e'),
        ('REBALANCE', '\u0420\u0435\u0431\u043e\u0431\u0430\u043d\u00e9'),
        ('STATUS_CHANGE', '\u0418\u043z\u0435\u0440\u0438\u043d\u00e9 \u0441\u0442\u043e\u0440\u043e\u043e'),
    ]

    portfolio = models.ForeignKey(
        Portfolio, on_delete=models.PROTECT, related_name='events',
    )
    event_type = models.CharField(max_length=16, choices=EVENT_CHOICES, db_index=True)
    strategy_version = models.ForeignKey(
        'StrategyVersion', on_delete=models.SET_NULL,
        null=True, blank=True, related_name='portfolio_events',
    )
    old_value = models.JSONField(default=dict, blank=True)
    new_value = models.JSONField(default=dict, blank=True)
    reason = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        verbose_name = '\u041e\u0441\u0442\u043e\u0431\u0065\u043a\u00e0\u006f \u043f\u0440\u043e\u0442\u043e\u043f\u0435\u0435'
        verbose_name_plural = '\u041e\u0441\u0442\u043e\u0431\u0065\u043a\u00e0\u006f \u043f\u0440\u043e\u0442\u043e\u043f\u0435\u0435'
        ordering = ('-created_at',)
        indexes = [models.Index(fields=['portfolio', 'created_at'])]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ImmutableVersionError(
                'PortfolioEvent append-only: изменение записи запрещено.'
            )
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ImmutableVersionError(
            'PortfolioEvent append-only: удаление записи запрещено.'
        )

    def __str__(self):
        return (f"{self.portfolio_id} {self.event_type} "
                f"{self.strategy_version_id} {self.created_at:%Y-%m-%d %H:%M}")
"""

with open(models_path, "a", encoding="utf-8") as f:
    f.write(new_block)

print("Successfully appended B2-1 models to models.py")