"""Precomputed RadarSnapshot service for O(1) Radar/Terminal reads and Studio invalidation."""

from __future__ import annotations

import math
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.market_data.bootstrap_pool import get_pair_market_snapshot
from apps.market_data.indicators import compute_pifagor_snapshot
from apps.market_data.quality import evaluation_cache, fetch_latest_metrics_for_pairs
from apps.strategies.models import RadarSnapshot
from apps.strategies.resolver import evaluate_active_strategy_multitf, evaluate_plan_links

_DROP_SEQUENCE_KEYS = frozenset({
    'bars',
    'candles',
    'series',
    'closes',
    'highs',
    'lows',
    'volumes',
})


def _normalize_json_value(value):
    """Recursively convert Decimals/datetimes into JSON-safe primitives and drop raw series."""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return None if (math.isnan(value) or math.isinf(value)) else value
    if isinstance(value, Decimal):
        fval = float(value)
        return None if (math.isnan(fval) or math.isinf(fval)) else fval
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, dict):
        return {
            str(k): _normalize_json_value(v)
            for k, v in value.items()
            if k not in _DROP_SEQUENCE_KEYS
        }
    if isinstance(value, (list, tuple)):
        return [_normalize_json_value(item) for item in value]
    return str(value)


def _parse_dt(value) -> datetime | None:
    if value is None:
        return None
    dt = None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        text = value.strip()
        if text:
            dt = parse_datetime(text)
    if dt is None:
        return None
    if timezone.is_naive(dt):
        dt = timezone.make_aware(dt, timezone.get_current_timezone())
    return dt


def _opt_float(value) -> float | None:
    if value is None:
        return None
    try:
        fval = float(value)
    except (TypeError, ValueError):
        return None
    return None if (math.isnan(fval) or math.isinf(fval)) else fval


def _opt_decimal(value) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    try:
        dval = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return dval if dval.is_finite() else None


class RadarSnapshotService:
    """Manages precomputed per-(account, pair, strategy_mode) Radar snapshots."""

    STALE_AFTER_MINUTES = 15

    @classmethod
    def effective_strategy_mode(cls, global_settings=None) -> str:
        """Resolve effective strategy mode, honoring active custom Studio strategies."""
        from apps.accounts.models import SystemGlobalSettings
        from apps.strategies.studio import StrategyStudioService

        gs = global_settings or SystemGlobalSettings.get_settings()
        active_studio = StrategyStudioService.get_active_strategy()
        if active_studio and not active_studio.get('builtin', False):
            return 'STUDIO_ACTIVE'
        mode = str(getattr(gs, 'strategy_mode', None) or 'AUTO').strip().upper()
        return mode or 'AUTO'

    @classmethod
    def build_scan_payload(cls, multi_scan: dict) -> dict:
        """Normalize multi-timeframe evaluation payload for JSONField persistence."""
        if not isinstance(multi_scan, dict):
            return {}
        return _normalize_json_value(multi_scan)

    @classmethod
    def _compute_snapshot_fields(
        cls,
        account: ExchangeAccount,
        pair: TradingPair,
        strategy_mode: str,
        global_settings,
        metric,
    ) -> dict:
        multi_scan = evaluate_active_strategy_multitf(
            pair, account, global_settings, strategy_mode=strategy_mode,
        )
        payload = cls.build_scan_payload(multi_scan)
        if str(strategy_mode or '').upper() == 'WATCHLIST':
            # У пары может быть несколько связок. Резолвер возвращает одну,
            # поэтому все решения считаются отдельно и кладутся в снимок:
            # иначе вторая связка не видна в радаре и в статусах.
            link_evals = evaluate_plan_links(pair, account, global_settings)
            payload['links'] = [cls.build_scan_payload(item) for item in link_evals]
        try:
            payload['pifagor'] = _normalize_json_value(
                compute_pifagor_snapshot(pair, timeframe='1d')
            )
        except Exception:
            payload['pifagor'] = {}
        snap = get_pair_market_snapshot(pair) or {}

        mark_price = None
        if metric is not None and getattr(metric, 'mark_price', None) is not None:
            mark_price = _opt_decimal(metric.mark_price)
        if mark_price is None:
            mark_price = _opt_decimal(snap.get('mark_price'))

        funding_rate = None
        if metric is not None and getattr(metric, 'funding_rate', None) is not None:
            funding_rate = _opt_float(metric.funding_rate)
        elif snap.get('funding_pct') is not None:
            pct = _opt_float(snap.get('funding_pct'))
            funding_rate = (pct / 100.0) if pct is not None else None
        elif snap.get('funding_rate') is not None:
            funding_rate = _opt_float(snap.get('funding_rate'))

        open_interest_usd = _opt_float(snap.get('open_interest_usd'))
        if open_interest_usd is None and metric is not None and getattr(metric, 'open_interest', None) is not None:
            open_interest_usd = _opt_float(metric.open_interest)

        return {
            'action': str(multi_scan.get('action') or 'HOLD').upper()[:8],
            'timeframe': str(multi_scan.get('timeframe') or '4h')[:8],
            'signal_at': _parse_dt(multi_scan.get('signal_at')),
            'last_closed_bar_ts': _parse_dt(multi_scan.get('last_closed_bar_ts')),
            'mark_price': mark_price,
            'funding_rate': funding_rate,
            'change_24h_pct': _opt_float(snap.get('change_24h_pct')),
            'volume_24h_usd': _opt_float(snap.get('volume_24h_usd')),
            'open_interest_usd': open_interest_usd,
            'has_candles': bool(snap.get('has_candles', False)),
            'scan_payload': payload,
        }

    @staticmethod
    def _dedupe_pairs(pairs) -> list[TradingPair]:
        deduped: list[TradingPair] = []
        seen_ids: set[int] = set()
        for pair in pairs:
            if pair is not None and pair.id not in seen_ids:
                seen_ids.add(pair.id)
                deduped.append(pair)
        return deduped

    @classmethod
    def refresh_for_account(
        cls,
        account: ExchangeAccount,
        *,
        pairs=None,
        strategy_modes=None,
        global_settings=None,
        metric_by_pair=None,
    ) -> list[RadarSnapshot]:
        """Compute and upsert RadarSnapshot rows for account pairs and strategy modes."""
        from apps.accounts.models import SystemGlobalSettings

        gs = global_settings or SystemGlobalSettings.get_settings()
        if pairs is None:
            pair_list = list(
                TradingPair.objects.filter(exchange=account, is_active=True).order_by('id')
            )
        else:
            pair_list = cls._dedupe_pairs(pairs)

        if not pair_list:
            return []

        if strategy_modes is None:
            modes = [cls.effective_strategy_mode(gs)]
        else:
            modes = sorted({
                str(m).strip().upper()
                for m in strategy_modes
                if str(m).strip()
            })
            if not modes:
                modes = [cls.effective_strategy_mode(gs)]

        if metric_by_pair is None:
            metric_by_pair = fetch_latest_metrics_for_pairs(pair_list)

        computed_rows: list[tuple[TradingPair, str, dict]] = []
        with evaluation_cache():
            for mode in modes:
                for pair in pair_list:
                    fields = cls._compute_snapshot_fields(
                        account,
                        pair,
                        mode,
                        gs,
                        metric_by_pair.get(pair.id),
                    )
                    computed_rows.append((pair, mode, fields))

        now = timezone.now()
        rows = [
            RadarSnapshot(
                account=account,
                pair=pair,
                strategy_mode=mode,
                computed_at=now,
                **fields,
            )
            for pair, mode, fields in computed_rows
        ]

        update_fields = [
            'action',
            'timeframe',
            'signal_at',
            'last_closed_bar_ts',
            'mark_price',
            'funding_rate',
            'change_24h_pct',
            'volume_24h_usd',
            'open_interest_usd',
            'has_candles',
            'scan_payload',
            'computed_at',
        ]
        with transaction.atomic():
            return list(
                RadarSnapshot.objects.bulk_create(
                    rows,
                    update_conflicts=True,
                    unique_fields=['account', 'pair', 'strategy_mode'],
                    update_fields=update_fields,
                )
            )

    @classmethod
    def get_or_compute_for_account(
        cls,
        account: ExchangeAccount,
        pairs,
        *,
        strategy_mode: str,
        global_settings=None,
        metric_by_pair=None,
        compute_missing: bool = True,
    ) -> tuple[dict[int, RadarSnapshot], dict]:
        """Return cached snapshots and optionally write through missing rows."""
        pair_list = cls._dedupe_pairs(pairs)
        mode = str(strategy_mode or 'AUTO').strip().upper() or 'AUTO'

        if not pair_list:
            return {}, {
                'strategy_mode': mode,
                'oldest_computed_at': None,
                'newest_computed_at': None,
                'age_minutes': 0.0,
                'is_stale': False,
                'recomputed_missing_count': 0,
                'total_count': 0,
            }

        by_pair: dict[int, RadarSnapshot] = {
            snap.pair_id: snap
            for snap in RadarSnapshot.objects.filter(
                account=account,
                pair__in=pair_list,
                strategy_mode=mode,
            ).select_related('pair')
        }

        def _needs_links(pair) -> bool:
            """Снимок без списка связок бесполезен в режиме набора.

            Снимки, посчитанные до появления `links`, иначе так и остались бы
            одной строкой на пару: write-through обновляет только отсутствующие
            записи.
            """
            if mode != 'WATCHLIST':
                return False
            snap = by_pair.get(pair.id)
            if snap is None:
                return False
            return 'links' not in (snap.scan_payload or {})

        missing_pairs = [
            p for p in pair_list if p.id not in by_pair or _needs_links(p)
        ]
        recomputed_missing_count = 0
        if missing_pairs and compute_missing:
            created = cls.refresh_for_account(
                account,
                pairs=missing_pairs,
                strategy_modes={mode},
                global_settings=global_settings,
                metric_by_pair=metric_by_pair,
            )
            for snap in created:
                by_pair[snap.pair_id] = snap
            recomputed_missing_count = len(created)

        timestamps = [
            snap.computed_at
            for snap in by_pair.values()
            if snap.computed_at is not None
        ]
        if timestamps:
            now = timezone.now()
            oldest = min(timestamps)
            newest = max(timestamps)
            # Свежесть меряется по последнему обновлению: цикл обновляет пары
            # порциями, поэтому самая старая пара законно старше интервала.
            # Иначе на счёте с сотнями пар бейдж «снимки устарели» горит всегда.
            age_minutes = round(max(0.0, (now - newest).total_seconds() / 60.0), 2)
            is_stale = age_minutes > cls.STALE_AFTER_MINUTES
        else:
            oldest = None
            newest = None
            age_minutes = 0.0
            is_stale = False

        meta = {
            'strategy_mode': mode,
            'oldest_computed_at': oldest,
            'newest_computed_at': newest,
            'age_minutes': age_minutes,
            'is_stale': is_stale,
            'recomputed_missing_count': recomputed_missing_count,
            'total_count': len(by_pair),
        }
        return by_pair, meta

    @classmethod
    def account_freshness(
        cls,
        account: ExchangeAccount | None,
        *,
        global_settings=None,
        strategy_mode: str | None = None,
    ) -> tuple[float | None, bool]:
        """Return (age_minutes, is_stale) from the newest active RadarSnapshot.

        Возраст считается от последнего обновления, а не от самой старой пары:
        цикл обновляет пары порциями, и на счёте с сотнями пар самая старая
        пара всегда старше интервала. Бейдж должен отвечать на вопрос «данные
        обновляются?», а не «есть ли пара, которую обновили давно».
        """
        if account is None:
            return None, False
        mode = (
            str(strategy_mode).strip().upper()
            if strategy_mode is not None
            else cls.effective_strategy_mode(global_settings)
        )
        newest_snap_at = (
            RadarSnapshot.objects.filter(
                account=account,
                strategy_mode=mode,
                pair__is_active=True,
            )
            .order_by('-computed_at')
            .values_list('computed_at', flat=True)
            .first()
        )
        if newest_snap_at is None:
            newest_snap_at = (
                RadarSnapshot.objects.filter(
                    account=account,
                    pair__is_active=True,
                )
                .order_by('-computed_at')
                .values_list('computed_at', flat=True)
                .first()
            )
        if newest_snap_at is None:
            return None, False
        age_minutes = max(0.0, (timezone.now() - newest_snap_at).total_seconds() / 60.0)
        return round(age_minutes, 1), age_minutes > cls.STALE_AFTER_MINUTES

    @classmethod
    def invalidate(cls, *, account=None, pair=None, strategy_mode=None) -> int:
        """Delete matching RadarSnapshot rows and return the deleted count."""
        filters = {}
        if account is not None:
            filters['account'] = account
        if pair is not None:
            filters['pair'] = pair
        if strategy_mode is not None:
            filters['strategy_mode'] = str(strategy_mode).strip().upper()
        deleted, _ = RadarSnapshot.objects.filter(**filters).delete()
        return int(deleted)
