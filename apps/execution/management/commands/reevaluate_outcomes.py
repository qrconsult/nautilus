"""Полный пересчёт симуляционных исходов с JSON-бэкапом до записи."""

import json
from datetime import datetime, timezone as dt_timezone
from decimal import Decimal
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from apps.exchanges.models import ExchangeAccount
from apps.execution.models import TradeProposal
from apps.execution.outcome_evaluator import SignalOutcomeEvaluator

BATCH_SIZE = 100
SIMULATED_MODES = ('SIMULATED', '')
SKIPPED_STATUSES = ('PENDING', 'CONFIRMED')

# Зеркало _OUTCOME_UPDATE_FIELDS из evaluator: бэкап должен покрывать ровно те
# поля, которые пересчёт перезаписывает.
OUTCOME_FIELDS = (
    'outcome_status',
    'outcome_mode',
    'outcome_is_final',
    'outcome_pnl_usd',
    'outcome_pnl_pct',
    'outcome_r',
    'outcome_exit_price',
    'outcome_mfe_r',
    'outcome_mae_r',
    'outcome_bars_checked',
    'outcome_evaluated_at',
    'outcome_entry_type',
    'outcome_failure_reason',
)


def _backup_row(proposal: TradeProposal) -> dict:
    """Сериализует outcome-поля Proposal; Decimal и datetime переводятся в строку."""
    row = {
        'id': proposal.pk,
        'account_id': proposal.account_id,
        'status': proposal.status,
    }
    for name in OUTCOME_FIELDS:
        value = getattr(proposal, name)
        if isinstance(value, Decimal):
            value = str(value)
        elif isinstance(value, datetime):
            value = value.isoformat()
        row[name] = value
    return row


class Command(BaseCommand):
    help = (
        "Пересчитывает все симуляционные исходы порциями по 100 с замороженным now. "
        "Перед записью сохраняет JSON-бэкап затронутых Proposal. "
        "ACTUAL/CONFIRMED-исходы не выбираются."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--account', type=int,
            help='ID ExchangeAccount; без флага обрабатываются все аккаунты',
        )
        parser.add_argument(
            '--all', action='store_true',
            help='Явно обработать все аккаунты (режим по умолчанию)',
        )
        parser.add_argument(
            '--dry-run', action='store_true',
            help='Показать объём работ без записи и без бэкапа',
        )
        parser.add_argument(
            '--backup', type=str,
            help='Папка для JSON-бэкапа (по умолчанию memory/outcome_backups/)',
        )

    def handle(self, *args, **options):
        account_id = options.get('account')
        if account_id is not None and not ExchangeAccount.objects.filter(pk=account_id).exists():
            raise CommandError(f"Аккаунт #{account_id} не найден.")

        # Один замороженный now на весь прогон: новые свечи в пересчёт не попадают.
        frozen = timezone.now()

        qs = TradeProposal.objects.filter(outcome_mode__in=SIMULATED_MODES)
        if account_id is not None:
            qs = qs.filter(account_id=account_id)
        qs = qs.exclude(status__in=SKIPPED_STATUSES).order_by('pk')

        rows = [_backup_row(prop) for prop in qs.iterator(chunk_size=BATCH_SIZE)]
        account_ids = sorted({row['account_id'] for row in rows})

        if options.get('dry_run'):
            self.stdout.write(
                f"DRY-RUN: выбрано {len(rows)} симуляционных Proposal "
                f"в {len(account_ids)} аккаунтах; запись и бэкап пропущены."
            )
            return

        backup_dir = (
            Path(options['backup'])
            if options.get('backup')
            else Path(settings.BASE_DIR) / 'memory' / 'outcome_backups'
        )
        backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = frozen.astimezone(dt_timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
        backup_path = backup_dir / f'{stamp}.json'
        suffix = 1
        while backup_path.exists():
            backup_path = backup_dir / f'{stamp}_{suffix}.json'
            suffix += 1

        payload = {
            'manifest': {
                'now': frozen.isoformat(),
                'generated_at': timezone.now().isoformat(),
                'batch_size': BATCH_SIZE,
                'account': account_id,
                'filters': {
                    'account': account_id,
                    'outcome_mode': list(SIMULATED_MODES),
                    'excluded_status': list(SKIPPED_STATUSES),
                },
                'fields': list(OUTCOME_FIELDS),
                'count': len(rows),
                'proposal_ids': [row['id'] for row in rows],
            },
            'proposals': rows,
        }
        backup_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8',
        )

        checked = 0
        finalized = 0
        for acc_id in account_ids:
            account = ExchangeAccount.objects.get(pk=acc_id)
            summary = SignalOutcomeEvaluator.evaluate_account(
                account,
                limit=BATCH_SIZE,
                force_all=True,
                include_no_data=True,
                now=frozen,
            )
            checked += summary['checked']
            finalized += summary['finalized']

        self.stdout.write(
            f"Выбрано симуляционных Proposal: {len(rows)}, аккаунтов: {len(account_ids)}. "
            f"Проверено: {checked}, финализировано: {finalized}."
        )
        self.stdout.write(f"Бэкап: {backup_path}")
