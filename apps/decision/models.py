import uuid

from django.db import models

from apps.core.fields import EncryptedCharField


class AdvisorCredential(models.Model):
    """Глобальный API-ключ провайдера Советника, зашифрованный в БД."""

    api_key = EncryptedCharField(max_length=512, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Ключ ИИ-провайдера'
        verbose_name_plural = 'Ключи ИИ-провайдера'

    @classmethod
    def get_key(cls) -> str:
        row = cls.objects.order_by('-updated_at').first()
        return row.api_key if row else ''

    @classmethod
    def set_key(cls, value: str) -> None:
        row = cls.objects.order_by('-updated_at').first()
        if row is None:
            row = cls()
        row.api_key = value
        row.save()


class LLMProviderProfile(models.Model):
    """Сохранённый провайдер: адрес, ключ, модель и лимиты вызова."""

    KIND_CHOICES = [
        ('openai_compat', 'OpenAI-совместимый'),
        ('google', 'Google Gemini'),
        ('anthropic', 'Anthropic'),
        ('opencode_cli', 'OpenCode CLI'),
        ('hermes_cli', 'Hermes CLI'),
        ('agy_cli', 'Antigravity CLI (agy)'),
    ]

    name = models.CharField(max_length=64)
    kind = models.CharField(max_length=24, choices=KIND_CHOICES, default='openai_compat')
    base_url = models.CharField(max_length=240, blank=True)
    api_key = EncryptedCharField(max_length=512, blank=True)
    default_model = models.CharField(max_length=120, blank=True)
    max_tokens = models.PositiveIntegerField(default=4000)
    timeout_sec = models.PositiveSmallIntegerField(default=180)
    extra_headers = models.JSONField(default=dict, blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']
        verbose_name = 'Профиль LLM-провайдера'
        verbose_name_plural = 'Профили LLM-провайдеров'

    def __str__(self):
        return self.name

    @property
    def has_key(self) -> bool:
        return bool(self.api_key)


class KnowledgeChunk(models.Model):
    """Индексированный фрагмент базы знаний для гибридного RAG с защитой от look-ahead."""

    doc_id = models.CharField(max_length=255, db_index=True)
    chunk_index = models.PositiveSmallIntegerField(default=0)
    source = models.CharField(max_length=128, db_index=True)
    category = models.CharField(max_length=32, db_index=True)
    title = models.CharField(max_length=300, blank=True)
    text = models.TextField()
    url = models.CharField(max_length=500, blank=True)
    published_at = models.DateTimeField(null=True, blank=True, db_index=True)
    user_id = models.IntegerField(null=True, blank=True, db_index=True)
    content_hash = models.CharField(max_length=64, db_index=True)
    embedding_model = models.CharField(max_length=80, blank=True)
    embedding_dim = models.PositiveSmallIntegerField(default=0)
    embedding_blob = models.BinaryField(null=True, blank=True)

    class Meta:
        verbose_name = 'Фрагмент базы знаний'
        verbose_name_plural = 'Фрагменты базы знаний'
        unique_together = ('doc_id', 'chunk_index')
        indexes = [
            models.Index(fields=['category', 'published_at']),
        ]

    def __str__(self):
        return f"{self.doc_id}#{self.chunk_index} [{self.category}]"


class KnowledgeSyncJob(models.Model):
    """Асинхронная задача загрузки/обработки источников знаний и LLM-экстракции."""

    KIND_CHOICES = [
        ('rss', 'RSS новости'),
        ('youtube', 'YouTube инкрементально'),
        ('youtube_backfill', 'YouTube глубокий архив'),
        ('extract_llm', 'LLM переразбор'),
        ('fundamentals', 'Макро и геополитика'),
        ('all', 'Все источники'),
    ]
    STATUS_CHOICES = [
        ('QUEUED', 'В очереди'),
        ('RUNNING', 'Выполняется'),
        ('DONE', 'Завершено'),
        ('FAILED', 'Ошибка'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    kind = models.CharField(max_length=24, choices=KIND_CHOICES, db_index=True)
    source_id = models.CharField(max_length=64, blank=True, default='')
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default='QUEUED', db_index=True)
    stage = models.CharField(max_length=64, blank=True, default='queued')
    progress_pct = models.PositiveSmallIntegerField(default=0)
    processed_items = models.PositiveIntegerField(default=0)
    total_items = models.PositiveIntegerField(default=0)
    summary_json = models.JSONField(default=dict, blank=True)
    error_text = models.TextField(blank=True, default='')
    created_by_id = models.IntegerField(null=True, blank=True)
    started_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = 'Задача синхронизации знаний'
        verbose_name_plural = 'Задачи синхронизации знаний'
        ordering = ('-started_at',)
        indexes = [
            models.Index(fields=['status', '-started_at']),
            models.Index(fields=['kind', 'source_id', 'status']),
        ]

    def __str__(self):
        return f"[{self.status}] {self.kind} ({self.progress_pct}%)"


class NarrativeCluster(models.Model):
    """Дедуплицированный сюжет/нарратив, объединяющий перепечатки и пересказы в окне."""

    TOPIC_CHOICES = [
        ('macro_rates', 'Макро и ставки'),
        ('geopolitics', 'Геополитика'),
        ('etf_regulation', 'ETF и регулирование'),
        ('exchange_flow', 'Потоки бирж'),
        ('hack_exploit', 'Взломы и эксплойты'),
        ('narrative_hype', 'Нарративный хайп'),
        ('technical_call', 'Технический обзор'),
        ('other', 'Прочее'),
    ]
    DIRECTION_CHOICES = [
        ('BULLISH', 'Бычий'),
        ('BEARISH', 'Медвежий'),
        ('MIXED', 'Смешанный'),
        ('NEUTRAL', 'Нейтральный'),
    ]

    cluster_key = models.CharField(max_length=80, unique=True)
    canonical_title = models.CharField(max_length=300)
    topic = models.CharField(max_length=32, choices=TOPIC_CHOICES, default='other', db_index=True)
    primary_asset = models.CharField(max_length=16, default='GLOBAL', db_index=True)
    direction = models.CharField(max_length=16, choices=DIRECTION_CHOICES, default='NEUTRAL')
    importance = models.PositiveSmallIntegerField(default=2)
    event_count = models.PositiveIntegerField(default=1)
    source_count = models.PositiveIntegerField(default=1)
    first_seen_at = models.DateTimeField(db_index=True)
    last_seen_at = models.DateTimeField(db_index=True)
    summary = models.TextField(blank=True, default='')

    class Meta:
        verbose_name = 'Нарративный кластер'
        verbose_name_plural = 'Нарративные кластеры'
        ordering = ('-last_seen_at',)
        indexes = [
            models.Index(fields=['topic', 'last_seen_at']),
            models.Index(fields=['primary_asset', 'last_seen_at']),
        ]

    def __str__(self):
        return f"[{self.primary_asset}/{self.topic}] {self.canonical_title[:70]}"


class TimelineEvent(models.Model):
    """Нормализованное битемпоральное событие из глобальных источников (youtube, rss, geo, macro)."""

    SOURCE_KIND_CHOICES = [
        ('youtube', 'YouTube'),
        ('rss', 'RSS'),
        ('geo', 'Геополитика'),
        ('macro', 'Макро'),
    ]
    SENTIMENT_CHOICES = [
        ('BULLISH', 'Бычий'),
        ('BEARISH', 'Медвежий'),
        ('NEUTRAL', 'Нейтральный'),
    ]
    DATE_PRECISION_CHOICES = [
        ('exact', 'Точная'),
        ('day', 'День'),
        ('approx', 'Приблизительная'),
    ]
    HORIZON_TAG_CHOICES = [
        ('intraday', 'Внутри дня'),
        ('swing', 'Свинг'),
        ('macro', 'Макро'),
    ]
    EXTRACTOR_MODE_CHOICES = [
        ('rules', 'Правила'),
        ('llm', 'LLM'),
    ]

    external_key = models.CharField(max_length=128, unique=True)
    cluster = models.ForeignKey(
        NarrativeCluster,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='events',
    )
    source_id = models.CharField(max_length=64, db_index=True)
    source_kind = models.CharField(max_length=16, choices=SOURCE_KIND_CHOICES, db_index=True)
    source_label = models.CharField(max_length=120)
    doc_id = models.CharField(max_length=255, blank=True, default='', db_index=True)
    url = models.CharField(max_length=500, blank=True, default='')
    title = models.CharField(max_length=320)
    summary = models.TextField(blank=True, default='')
    event_time = models.DateTimeField(null=True, blank=True)
    published_at = models.DateTimeField(db_index=True)
    date_precision = models.CharField(max_length=12, choices=DATE_PRECISION_CHOICES, default='day')
    ingested_at = models.DateTimeField(auto_now_add=True)
    content_hash = models.CharField(max_length=64, db_index=True)
    topic = models.CharField(max_length=32, default='other', db_index=True)
    sentiment = models.CharField(max_length=16, choices=SENTIMENT_CHOICES, default='NEUTRAL', db_index=True)
    sentiment_score = models.FloatField(default=0.0)
    novelty_score = models.FloatField(default=1.0)
    importance = models.PositiveSmallIntegerField(default=2)
    horizon_tag = models.CharField(max_length=16, choices=HORIZON_TAG_CHOICES, default='swing')
    assets_json = models.JSONField(default=list, blank=True)
    extractor_mode = models.CharField(max_length=16, choices=EXTRACTOR_MODE_CHOICES, default='rules', db_index=True)
    extractor_model = models.CharField(max_length=80, blank=True, default='')
    extracted_json = models.JSONField(default=dict, blank=True)

    class Meta:
        verbose_name = 'Событие хронологии'
        verbose_name_plural = 'События хронологии'
        ordering = ('-published_at',)
        indexes = [
            models.Index(fields=['published_at']),
            models.Index(fields=['source_kind', 'published_at']),
            models.Index(fields=['topic', 'published_at']),
            models.Index(fields=['cluster', 'published_at']),
        ]

    def __str__(self):
        return f"[{self.source_kind}:{self.sentiment}] {self.title[:70]}"


class AssetClaim(models.Model):
    """Конкретное утверждение источника по активу внутри TimelineEvent."""

    CLAIM_TYPE_CHOICES = [
        ('direction_call', 'Направленный тезис'),
        ('target_level', 'Целевой уровень'),
        ('risk_warning', 'Предупреждение о риске'),
        ('macro_driver', 'Макро-драйвер'),
        ('onchain_flow', 'Потоки / деривативы'),
    ]

    event = models.ForeignKey(TimelineEvent, on_delete=models.CASCADE, related_name='claims')
    source_id = models.CharField(max_length=64, db_index=True)
    asset = models.CharField(max_length=16, db_index=True)
    stance = models.CharField(max_length=16, db_index=True)
    claim_type = models.CharField(max_length=24, choices=CLAIM_TYPE_CHOICES, default='direction_call')
    confidence = models.FloatField(default=0.5)
    entry_zone_usd = models.FloatField(null=True, blank=True)
    target_price_usd = models.FloatField(null=True, blank=True)
    invalidation_price_usd = models.FloatField(null=True, blank=True)
    horizon_hours = models.PositiveIntegerField(default=72)
    quote = models.CharField(max_length=400, blank=True, default='')
    published_at = models.DateTimeField(db_index=True)

    class Meta:
        verbose_name = 'Тезис по активу'
        verbose_name_plural = 'Тезисы по активам'
        ordering = ('-published_at',)
        indexes = [
            models.Index(fields=['asset', 'published_at']),
            models.Index(fields=['source_id', 'asset', 'published_at']),
        ]

    def __str__(self):
        return f"{self.source_id} -> {self.asset} {self.stance}"


class EventImpact(models.Model):
    """Предвычисленная реакция рынка по закрытым свечам строго после published_at."""

    event = models.ForeignKey(TimelineEvent, on_delete=models.CASCADE, related_name='impacts')
    asset = models.CharField(max_length=16, db_index=True)
    is_global_proxy = models.BooleanField(default=False)
    candle_timeframe = models.CharField(max_length=8, default='1h')
    entry_price = models.FloatField(null=True, blank=True)
    ret_4h_pct = models.FloatField(null=True, blank=True)
    ret_24h_pct = models.FloatField(null=True, blank=True)
    ret_72h_pct = models.FloatField(null=True, blank=True)
    ret_7d_pct = models.FloatField(null=True, blank=True)
    mfe_72h_pct = models.FloatField(null=True, blank=True)
    mae_72h_pct = models.FloatField(null=True, blank=True)
    regime_at_event = models.CharField(max_length=16, blank=True, default='')
    settled_mask = models.PositiveSmallIntegerField(default=0)
    computed_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Реакция рынка на событие'
        verbose_name_plural = 'Реакции рынка на события'
        unique_together = ('event', 'asset')
        indexes = [
            models.Index(fields=['asset', 'settled_mask']),
        ]

    def __str__(self):
        return f"{self.asset} @ {self.event_id}: 24h={self.ret_24h_pct} 7d={self.ret_7d_pct}"


class SourceCredibility(models.Model):
    """Байесовская (сжатая к базовой ставке) оценка точности источника."""

    source_id = models.CharField(max_length=64, db_index=True)
    source_label = models.CharField(max_length=120)
    asset_scope = models.CharField(max_length=16, default='ALL')
    regime = models.CharField(max_length=16, default='ALL')
    horizon_hours = models.PositiveSmallIntegerField(default=72)
    sample_size = models.PositiveIntegerField(default=0)
    win_rate_pct = models.FloatField(default=50.0)
    base_rate_pct = models.FloatField(default=50.0)
    skill_lift_pp = models.FloatField(default=0.0)
    avg_call_return_pct = models.FloatField(default=0.0)
    effective_weight = models.FloatField(default=1.0)
    contrarian_flag = models.BooleanField(default=False)
    as_of_cutoff = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Точность источника'
        verbose_name_plural = 'Точность источников'
        unique_together = ('source_id', 'asset_scope', 'regime', 'horizon_hours')
        indexes = [
            models.Index(fields=['source_id', 'asset_scope', 'regime']),
        ]

    def __str__(self):
        return f"{self.source_id} [{self.asset_scope}/{self.regime}/{self.horizon_hours}h] w={self.effective_weight:.2f}"


class DivergenceSnapshot(models.Model):
    """Предвычисленное состояние 3-слойного конфликта (Нарратив ↔ Деривативы ↔ Макро)."""

    asset = models.CharField(max_length=16, db_index=True)
    computed_at = models.DateTimeField(db_index=True)
    narrative_score = models.FloatField(default=0.0)
    derivatives_score = models.FloatField(default=0.0)
    macro_score = models.FloatField(default=0.0)
    divergence_index = models.FloatField(default=0.0)
    pattern_code = models.CharField(max_length=40, default='NEUTRAL')
    details_json = models.JSONField(default=dict, blank=True)

    class Meta:
        verbose_name = 'Снимок дивергенции'
        verbose_name_plural = 'Снимки дивергенций'
        ordering = ('-computed_at',)
        indexes = [
            models.Index(fields=['asset', '-computed_at']),
        ]

    def __str__(self):
        return f"{self.asset} {self.pattern_code} (div={self.divergence_index:.1f})"


class CascadeEdge(models.Model):
    """Эмпирическая матрица перетока импульса Lead-Lag."""

    leader_key = models.CharField(max_length=32, db_index=True)
    follower_asset = models.CharField(max_length=16, db_index=True)
    lag_hours = models.PositiveSmallIntegerField()
    sample_size = models.PositiveIntegerField(default=0)
    beta_coef = models.FloatField(default=0.0)
    hit_rate_pct = models.FloatField(default=50.0)
    median_follower_move_pct = models.FloatField(default=0.0)
    window_days = models.PositiveSmallIntegerField(default=365)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Каскадная связь Lead-Lag'
        verbose_name_plural = 'Каскадные связи Lead-Lag'
        unique_together = ('leader_key', 'follower_asset', 'lag_hours')
        indexes = [
            models.Index(fields=['leader_key', 'lag_hours']),
            models.Index(fields=['follower_asset', 'lag_hours']),
        ]

    def __str__(self):
        return f"{self.leader_key} -> {self.follower_asset} (+{self.lag_hours}h) hit={self.hit_rate_pct:.1f}%"


class SignalVerdict(models.Model):
    """Теневой вердикт ИИ по карточке сигнала (торговлю не блокирует)."""

    DECISION_CHOICES = [
        ('APPROVE', 'Одобрить'),
        ('REJECT', 'Отклонить'),
        ('UNAVAILABLE', 'Недоступно'),
    ]

    proposal = models.OneToOneField(
        'execution.TradeProposal',
        on_delete=models.CASCADE,
        related_name='ai_verdict',
    )
    account = models.ForeignKey(
        'exchanges.ExchangeAccount',
        on_delete=models.CASCADE,
        related_name='ai_verdicts',
    )
    decision = models.CharField(max_length=16, choices=DECISION_CHOICES, db_index=True)
    confidence = models.FloatField(null=True, blank=True)
    risk_level = models.CharField(max_length=8, blank=True, default='')
    reasoning = models.TextField(blank=True)
    provider = models.CharField(max_length=32, blank=True, default='')
    model_name = models.CharField(max_length=64, blank=True, default='')
    prompt_version = models.CharField(max_length=16, blank=True, default='')
    latency_ms = models.PositiveIntegerField(null=True, blank=True)
    attempts = models.PositiveSmallIntegerField(default=1)
    error = models.TextField(blank=True, default='')
    input_digest = models.CharField(max_length=64, blank=True, default='', db_index=True)
    input_snapshot = models.JSONField(default=dict, blank=True)
    raw_response = models.TextField(blank=True, default='')
    pair_symbol = models.CharField(max_length=64, blank=True, default='')
    strategy = models.CharField(max_length=64, blank=True, default='')
    timeframe = models.CharField(max_length=8, blank=True, default='')
    side = models.CharField(max_length=8, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Вердикт ИИ по сигналу'
        verbose_name_plural = 'Вердикты ИИ по сигналам'
        indexes = [
            models.Index(fields=['account', 'decision']),
            models.Index(fields=['pair_symbol', 'strategy', 'timeframe']),
        ]

    def __str__(self):
        return f"{self.pair_symbol or '?'} {self.strategy or '?'} -> {self.decision}"
