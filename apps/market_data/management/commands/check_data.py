from datetime import datetime, timedelta
import sys

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.market_data.quality import DataQualityChecker

_DEFAULT_EVALUATION_TIME = object()
_DEFAULT_LOOKBACK = 300


def _parse_utc_evaluation_time(raw):
    """Validate an explicit timezone-aware UTC evaluation time (fail-closed)."""
    if raw is None:
        raise CommandError(
            "evaluation_time is required and must be timezone-aware UTC"
        )
    if isinstance(raw, datetime):
        value = raw
    elif isinstance(raw, str):
        text_value = raw.strip()
        if not text_value:
            raise CommandError(
                "evaluation_time is required and must be timezone-aware UTC"
            )
        try:
            value = datetime.fromisoformat(text_value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise CommandError(
                "evaluation_time must be a valid ISO-8601 "
                "timezone-aware UTC datetime"
            ) from exc
    else:
        raise CommandError(
            "evaluation_time must be a timezone-aware UTC datetime"
        )
    if (
        value.tzinfo is None
        or value.utcoffset() is None
        or value.utcoffset() != timedelta(0)
    ):
        raise CommandError(
            "evaluation_time must be timezone-aware UTC (offset +00:00)"
        )
    return value


class Command(BaseCommand):
    help = "Проверить качество биржевых данных перед торговлей (fail-closed)"

    def add_arguments(self, parser):
        parser.add_argument('--account-id', type=int)
        parser.add_argument('--symbol', action='append', dest='symbols')
        parser.add_argument(
            '--timeframe', default='1h',
            choices=['5m', '15m', '1h', '4h', '12h', '1d'],
        )
        parser.add_argument(
            '--evaluation-time', dest='evaluation_time',
            default=_DEFAULT_EVALUATION_TIME,
            help=(
                "Явное timezone-aware UTC время оценки (ISO-8601, "
                "например 2026-01-02T12:00:00Z); по умолчанию текущее UTC."
            ),
        )

    def handle(self, *args, **options):
        raw_evaluation_time = options.get(
            'evaluation_time', _DEFAULT_EVALUATION_TIME,
        )
        if raw_evaluation_time is _DEFAULT_EVALUATION_TIME:
            raw_evaluation_time = timezone.now()
        evaluation_time = _parse_utc_evaluation_time(raw_evaluation_time)
        timeframe = options['timeframe']

        qs = ExchangeAccount.objects.filter(is_active=True)
        if options.get('account_id'):
            account = qs.filter(id=options['account_id']).first()
            if not account:
                raise CommandError("Аккаунт не найден")
            qs = qs.filter(id=account.id)

        errors = 0
        for account in qs.order_by('id'):
            pairs = TradingPair.objects.filter(exchange=account, is_active=True)
            if options.get('symbols'):
                pairs = pairs.filter(symbol__in=options['symbols'])
            for pair in pairs.order_by('symbol'):
                result = DataQualityChecker.check_pair_admitted(
                    pair,
                    timeframe=timeframe,
                    lookback=_DEFAULT_LOOKBACK,
                    evaluation_time=evaluation_time,
                )
                style = self.style.SUCCESS if result['ok'] else self.style.ERROR
                self.stdout.write(style(
                    f"[{account.exchange_id.upper()}] {pair.symbol}: "
                    f"{'OK' if result['ok'] else 'BLOCK'} score={result['score']} "
                    f"bars={result['metrics']['bars']} age={result['metrics']['age_minutes']}m"
                ))
                for issue in result['issues']:
                    line = f"  {issue['severity']}: {issue['message']}"
                    if issue['severity'] == 'ERROR':
                        errors += 1
                        self.stderr.write(self.style.ERROR(line))
                    else:
                        self.stderr.write(self.style.WARNING(line))
        if errors:
            sys.exit(1)
