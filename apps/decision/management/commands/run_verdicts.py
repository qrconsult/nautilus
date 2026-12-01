"""Ручной запуск теневого прохода ИИ по карточкам сигналов."""

from django.core.management.base import BaseCommand, CommandError

from apps.decision.verdicts import SignalVerdictService
from apps.exchanges.models import ExchangeAccount


class Command(BaseCommand):
    help = (
        "Один проход теневого ИИ-вердикта по карточкам сигналов, которым ещё "
        "не проставлено решение. Торговлю не затрагивает: вердикт записывается "
        "отдельной строкой SignalVerdict."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--limit', type=int, default=None,
            help='Сколько карточек оценить за проход (по умолчанию — из настроек)',
        )
        parser.add_argument(
            '--account', type=int, default=None,
            help='ID ExchangeAccount; без флага обрабатываются все аккаунты',
        )

    def handle(self, *args, **options):
        account_id = options.get('account')
        account = None
        if account_id is not None:
            # Молчаливый запуск по всем счетам после опечатки в id оценил бы
            # чужую очередь: оператор увидел бы счётчики и не заметил подмены.
            account = ExchangeAccount.objects.filter(id=account_id).first()
            if account is None:
                raise CommandError(f"Аккаунт #{account_id} не найден.")

        result = SignalVerdictService.run(
            account=account, limit=options.get('limit'),
        )

        if not result.get('enabled'):
            self.stdout.write("Теневой проход ИИ выключен в настройках.")
            return

        self.stdout.write(
            "Проход завершён. Оценено: {evaluated}, одобрено: {approved}, "
            "отклонено: {rejected}, недоступно: {unavailable}, "
            "просрочено: {expired}, бюджет исчерпан: {skipped_budget}.".format(
                evaluated=result.get('evaluated', 0),
                approved=result.get('approved', 0),
                rejected=result.get('rejected', 0),
                unavailable=result.get('unavailable', 0),
                expired=result.get('expired', 0),
                skipped_budget='да' if result.get('skipped_budget') else 'нет',
            )
        )