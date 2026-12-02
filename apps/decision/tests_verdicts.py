import json
import os
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth.models import User
from django.db import IntegrityError, transaction
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from apps.accounts.models import SystemGlobalSettings
from apps.decision.historical_stats import HistoricalStatsService
from apps.decision.models import LLMProviderProfile, SignalVerdict
from apps.decision.verdicts import (
    SYSTEM_PROMPT,
    SignalVerdictService,
    VerdictProviderError,
    _call_provider,
    _parse_payload,
    _pending_queryset,
)
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.execution.models import TradeProposal
from apps.market_data.models import Candle


class SignalVerdictModelTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('u_verdict', password='pw')
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='Bybit', exchange_id='bybit',
            balance_usdt=5000, is_testnet=False, is_active=True,
        )
        self.pair = TradingPair.objects.create(
            exchange=self.account, symbol='BTC/USDT:USDT', is_active=True,
        )
        self.proposal = TradeProposal.objects.create(
            account=self.account, pair=self.pair, mode='MANUAL', status='PENDING',
            side='LONG', entry_price=100, stop_loss_price=95,
            take_profit_price=110, size_usd=1000,
            expires_at=timezone.now() + timedelta(hours=4),
        )

    def test_defaults_and_reverse_relation(self):
        verdict = SignalVerdict.objects.create(
            proposal=self.proposal, account=self.account,
            decision='REJECT', confidence=0.8, risk_level='HIGH',
            reasoning='Вход против режима', provider='google',
            model_name='gemini-2.5-flash', prompt_version='v1',
            input_digest='abc', input_snapshot={'pair': 'BTC/USDT:USDT'},
            pair_symbol='BTC/USDT:USDT', strategy='triple_supertrend',
            timeframe='1d', side='LONG',
        )
        self.assertEqual(self.proposal.ai_verdict.decision, 'REJECT')
        self.assertEqual(verdict.attempts, 1)
        self.assertEqual(verdict.raw_response, '')

    def test_second_verdict_for_same_proposal_is_rejected(self):
        SignalVerdict.objects.create(
            proposal=self.proposal, account=self.account, decision='APPROVE',
            pair_symbol='BTC/USDT:USDT', strategy='triple_supertrend',
            timeframe='1d', side='LONG',
        )
        with self.assertRaises(IntegrityError), transaction.atomic():
            SignalVerdict.objects.create(
                proposal=self.proposal, account=self.account, decision='REJECT',
                pair_symbol='BTC/USDT:USDT', strategy='triple_supertrend',
                timeframe='1d', side='LONG',
            )

    def test_shadow_pass_is_off_by_default(self):
        self.assertFalse(SystemGlobalSettings.get_settings().ai_verdict_enabled)


class VerdictTestBase(TestCase):
    """Общие фикстуры теневого вердикта: счёт, пара, история свечей, карточка."""

    def setUp(self):
        self.user = User.objects.create_user('u_verdict_input', password='pw')
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='Bybit', exchange_id='bybit',
            balance_usdt=5000, is_testnet=False, is_active=True,
        )
        # Проход отказывается работать без готового провайдера (I-1в), а ключа
        # в тестах нет по определению. Подмена одна на весь базовый класс:
        # сами проверки is_configured живут в VerdictProviderConfigTests и
        # этой подмены не получают.
        configured = patch.object(
            SignalVerdictService, 'is_configured', return_value=True,
        )
        configured.start()
        self.addCleanup(configured.stop)
        self.pair = TradingPair.objects.create(
            exchange=self.account, symbol='BTC/USDT:USDT',
            base_asset='BTC', quote_asset='USDT', is_active=True,
        )

        # 240 закрытых часовых свечей до отсечки с постоянной ценой 150.
        # Якорь уведён на 340 часов в прошлое, чтобы «отравленные» свечи легли
        # между created_at и текущим моментом: иначе отсечка по текущему времени
        # отсекала бы их сама, и тест не различал бы подмену now на настенные часы.
        anchor = timezone.now().replace(minute=0, second=0, microsecond=0) - timedelta(hours=340)
        self.last_ts = anchor + timedelta(hours=239)
        for i in range(240):
            self._add_candle(150, anchor + timedelta(hours=i))

        # Карточка создана через час после последней свечи: её отсечка — ровно last_ts.
        self.cutoff = self.last_ts + timedelta(hours=1)
        self.proposal = self._proposal()

        # Свечи после отсечки не должны попасть в снимок.
        for i in range(20):
            self._add_candle(9999, self.cutoff + timedelta(hours=1 + i))

    def _proposal(self, pair=None, take_profit=110, strategy='triple_supertrend', timeframe='1h'):
        created_at = getattr(self, 'cutoff', timezone.now())
        proposal = TradeProposal.objects.create(
            account=self.account,
            pair=pair or self.pair,
            mode='MANUAL',
            status='PENDING',
            side='LONG',
            entry_price=100,
            stop_loss_price=95,
            take_profit_price=take_profit,
            size_usd=1000,
            signal={
                'strategy': strategy,
                'timeframe': timeframe,
                'signal_at': created_at.isoformat(),
            },
            expires_at=timezone.now() + timedelta(hours=4),
        )
        # auto_now_add перетирает переданное значение, поэтому ставим вручную.
        TradeProposal.objects.filter(pk=proposal.pk).update(created_at=created_at)
        proposal.refresh_from_db()
        return proposal

    def _add_candle(self, close, timestamp):
        return Candle.objects.create(
            pair=self.pair,
            timeframe='1h',
            timestamp=timestamp,
            open=close,
            high=close * 1.01,
            low=close * 0.99,
            close=close,
            volume=1,
        )


class VerdictInputTests(VerdictTestBase):
    def test_input_uses_signal_moment_not_now(self):
        # свечи 1h: до отсечки закрытие ровно 150, после — 9999
        # карточка создана через час после последней «чистой» свечи,
        # а «отравленные» лежат между created_at и текущим моментом
        snapshot = SignalVerdictService.build_input(self.proposal)
        self.assertEqual(snapshot['indicators']['close'], 150.0)

    def test_digest_is_stable_for_same_snapshot(self):
        snap = SignalVerdictService.build_input(self.proposal)
        self.assertEqual(
            SignalVerdictService.input_digest(snap),
            SignalVerdictService.input_digest(json.loads(json.dumps(snap))),
        )

    def test_input_survives_missing_take_profit_and_no_candles(self):
        bare_pair = TradingPair.objects.create(
            exchange=self.account, symbol='NEW/USDT:USDT',
            base_asset='NEW', quote_asset='USDT', is_active=True,
        )
        proposal = self._proposal(pair=bare_pair, take_profit=None)
        snap = SignalVerdictService.build_input(proposal)  # свечей по паре нет вообще
        self.assertIsNone(snap['take_profit'])
        self.assertIsNone(snap['rr_ratio'])
        self.assertEqual(snap['indicators']['bars'], 0)

    def test_input_survives_base_rates_failure(self):
        # сбой вспомогательного сервиса не роняет вход: базовые ставки становятся заглушкой
        with patch.object(
            HistoricalStatsService, 'compute_setup_base_rates', side_effect=RuntimeError('нет истории'),
        ):
            snap = SignalVerdictService.build_input(self.proposal)
        self.assertEqual(
            snap['base_rates'],
            {'available': False, 'sample_size': 0, 'summary_line': ''},
        )
        self.assertEqual(snap['indicators']['close'], 150.0)

    def test_input_survives_indicator_failure(self):
        # то же для снимка индикаторов: пустой снимок вместо падения прохода
        with patch('apps.decision.verdicts.indicator_snapshot', side_effect=RuntimeError('битые свечи')):
            snap = SignalVerdictService.build_input(self.proposal)
        self.assertEqual(snap['indicators']['bars'], 0)
        self.assertIsNone(snap['indicators']['close'])
        self.assertEqual(snap['side'], 'LONG')

    def test_short_rr_ratio_flips_the_denominator(self):
        # SHORT: (entry - tp) / (stop - entry) = (100 - 90) / (105 - 100) = 2.0
        # Берём карточку из setUp: на пару допускается только одна PENDING-карточка.
        short = self.proposal
        short.side = 'SHORT'
        short.take_profit_price = 90
        short.stop_loss_price = 105
        short.save()
        snap = SignalVerdictService.build_input(short)
        self.assertAlmostEqual(snap['rr_ratio'], 2.0, places=6)


class VerdictEvaluateTests(VerdictTestBase):
    @patch(
        'apps.decision.verdicts._call_provider',
        return_value='{"is_approved": false, "confidence": 0.8, "risk_level": "HIGH", "reasoning": "Против режима"}',
    )
    def test_reject_is_saved_with_provenance(self, _call):
        verdict = SignalVerdictService.evaluate(self.proposal)
        self.assertEqual(verdict.decision, 'REJECT')
        self.assertEqual(verdict.prompt_version, 'v1')
        self.assertEqual(verdict.attempts, 1)
        self.assertEqual(verdict.pair_symbol, 'BTC/USDT:USDT')
        self.assertEqual(len(verdict.input_digest), 64)

    @patch(
        'apps.decision.verdicts._call_provider',
        side_effect=VerdictProviderError('нет ключа'),
    )
    def test_failure_is_unavailable_not_reject(self, _call):
        verdict = SignalVerdictService.evaluate(self.proposal)
        self.assertEqual(verdict.decision, 'UNAVAILABLE')
        self.assertIn('нет ключа', verdict.error)

    @patch(
        'apps.decision.verdicts._call_provider',
        return_value='```json\n{"is_approved": true, "confidence": 0.7, "risk_level": "LOW", "reasoning": "Ок"}\n```',
    )
    def test_markdown_wrapped_json_is_parsed(self, _call):
        self.assertEqual(SignalVerdictService.evaluate(self.proposal).decision, 'APPROVE')

    @patch('apps.decision.verdicts._call_provider', return_value='не json вовсе')
    def test_garbage_answer_is_unavailable(self, _call):
        self.assertEqual(SignalVerdictService.evaluate(self.proposal).decision, 'UNAVAILABLE')

    @patch(
        'apps.decision.verdicts._call_provider',
        return_value='{"is_approved": true, "confidence": 0.7, "risk_level": "LOW", "reasoning": "Ок"}',
    )
    def test_second_call_without_force_keeps_first_verdict(self, call):
        first = SignalVerdictService.evaluate(self.proposal)
        second = SignalVerdictService.evaluate(self.proposal)
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(call.call_count, 1)

    @patch(
        'apps.decision.verdicts._call_provider',
        side_effect=VerdictProviderError('сбой'),
    )
    def test_retry_increments_attempts_on_same_row(self, _call):
        first = SignalVerdictService.evaluate(self.proposal)
        second = SignalVerdictService.evaluate(self.proposal)
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(second.attempts, 2)

    @patch(
        'apps.decision.verdicts._call_provider',
        side_effect=VerdictProviderError('сбой'),
    )
    def test_third_failure_stops_calling_provider(self, call):
        # потолок попыток: после третьей неудачи провайдер больше не дёргается
        SignalVerdictService.evaluate(self.proposal)
        SignalVerdictService.evaluate(self.proposal)
        third = SignalVerdictService.evaluate(self.proposal)
        fourth = SignalVerdictService.evaluate(self.proposal)
        self.assertEqual(third.attempts, 3)
        self.assertEqual(fourth.attempts, 3)
        self.assertEqual(call.call_count, 3)

    @patch(
        'apps.decision.verdicts._call_provider',
        side_effect=VerdictProviderError('сбой'),
    )
    def test_failure_writes_provenance(self, _call):
        verdict = SignalVerdictService.evaluate(self.proposal)
        self.assertEqual(verdict.decision, 'UNAVAILABLE')
        self.assertEqual(len(verdict.input_digest), 64)
        self.assertEqual(verdict.input_snapshot['pair'], 'BTC/USDT:USDT')
        self.assertEqual(verdict.input_snapshot['side'], 'LONG')

    def test_success_after_failures_keeps_attempts_monotonic(self):
        # два сбоя, потом успех: счётчик не сбрасывается в 1
        calls = {'n': 0}

        def flaky(*args, **kwargs):
            calls['n'] += 1
            if calls['n'] < 3:
                raise VerdictProviderError('сбой')
            return '{"is_approved": true, "confidence": 0.7, "risk_level": "LOW", "reasoning": "Ок"}'

        with patch('apps.decision.verdicts._call_provider', side_effect=flaky):
            SignalVerdictService.evaluate(self.proposal)
            SignalVerdictService.evaluate(self.proposal)
            third = SignalVerdictService.evaluate(self.proposal)
        self.assertEqual(third.decision, 'APPROVE')
        self.assertEqual(third.attempts, 3)


class VerdictRunTests(VerdictTestBase):
    """Проход по очереди: флаг, лимит, бюджет настенных часов, терминальная просрочка."""

    def setUp(self):
        super().setUp()
        # Базовый setUp оставляет PENDING-карточку на self.pair: она заняла бы
        # единственный слот пары и попадала бы в счётчики прохода.
        self.proposal.delete()
        self.settings_row = SystemGlobalSettings.get_settings()
        self.settings_row.ai_verdict_enabled = True
        self.settings_row.ai_verdict_batch_size = 10
        self.settings_row.ai_verdict_budget_sec = 60
        self.settings_row.save()
        self._pair_seq = 0

    def _make_card(self, **kwargs):
        # По умолчанию карточка свежая: привязка к self.cutoff сделала бы срок
        # карточки зависимым от якоря свечей, и при сдвиге якоря тесты молча
        # начали бы проверять просроченные карточки.
        created_at = kwargs.pop('created_at', timezone.now())
        values = {
            'account': self.account,
            'pair': self.pair,
            'mode': 'MANUAL',
            'status': 'PENDING',
            'side': 'LONG',
            'entry_price': 100,
            'stop_loss_price': 95,
            'take_profit_price': 110,
            'size_usd': 1000,
            'expires_at': timezone.now() + timedelta(hours=4),
            'signal': {
                'strategy': 'triple_supertrend',
                'timeframe': '1h',
                'signal_at': created_at.isoformat(),
            },
        }
        values.update(kwargs)
        card = TradeProposal(**values)
        card.save()
        # created_at — auto_now_add: переданное значение молча игнорируется.
        TradeProposal.objects.filter(pk=card.pk).update(created_at=created_at)
        card.refresh_from_db()
        return card

    def _make_cards(self, n):
        # Отдельная пара на карточку: вторая PENDING-карточка по той же паре
        # падает с IntegrityError (uniq_pending_proposal_per_pair).
        cards = []
        base = timezone.now() - timedelta(minutes=n)
        for i in range(n):
            self._pair_seq += 1
            symbol = f'RUN{self._pair_seq}/USDT:USDT'
            pair = TradingPair.objects.create(
                exchange=self.account, symbol=symbol,
                base_asset=f'RUN{self._pair_seq}', quote_asset='USDT', is_active=True,
            )
            cards.append(
                self._make_card(pair=pair, created_at=base + timedelta(minutes=i)),
            )
        return cards

    def test_disabled_flag_writes_nothing(self):
        self.settings_row.ai_verdict_enabled = False
        self.settings_row.save()
        result = SignalVerdictService.run(account=self.account)
        self.assertFalse(result['enabled'])
        self.assertEqual(result['evaluated'], 0)
        self.assertFalse(SignalVerdict.objects.exists())

    @patch(
        'apps.decision.verdicts._call_provider',
        return_value='{"is_approved": true, "confidence": 0.7, "risk_level": "LOW", "reasoning": "Ок"}',
    )
    def test_limit_caps_cards_per_run(self, call):
        self._make_cards(5)
        result = SignalVerdictService.run(account=self.account, limit=2)
        self.assertEqual(result['evaluated'], 2)
        self.assertEqual(call.call_count, 2)

    @patch(
        'apps.decision.verdicts._call_provider',
        return_value='{"is_approved": true, "confidence": 0.7, "risk_level": "LOW", "reasoning": "Ок"}',
    )
    def test_budget_stops_midway_and_leaves_rest_pending(self, call):
        self._make_cards(5)
        # часы: каждый вызов провайдера съедает 30 секунд
        clock = {'t': 0.0}

        def slow_call(*args, **kwargs):
            clock['t'] += 30.0
            return '{"is_approved": true, "confidence": 0.7, "risk_level": "LOW", "reasoning": "Ок"}'

        call.side_effect = slow_call
        with patch('apps.decision.verdicts._monotonic', side_effect=lambda: clock['t']):
            result = SignalVerdictService.run(account=self.account, limit=5, budget_sec=60)
        self.assertTrue(result['skipped_budget'])
        self.assertEqual(result['evaluated'], 2)
        self.assertEqual(SignalVerdictService.pending_count(self.account), 3)

    def test_cards_older_than_week_get_terminal_too_old(self):
        old = self._make_card(created_at=timezone.now() - timedelta(days=8))
        result = SignalVerdictService.run(account=self.account)
        self.assertEqual(result['expired'], 1)
        # читаем из базы: обратная связь на объекте карточки может быть закэширована
        verdict = SignalVerdict.objects.get(proposal=old)
        self.assertEqual(verdict.error, 'TOO_OLD')
        # провайдер не вызывался ни разу — счётчик обязан это отражать
        self.assertEqual(verdict.attempts, 0)
        self.assertEqual(verdict.input_snapshot, {})
        self.assertEqual(verdict.input_digest, '')
        self.assertEqual(result['evaluated'], 0)

    @patch('apps.decision.verdicts._call_provider', side_effect=VerdictProviderError('сбой'))
    def test_unavailable_card_is_retried_until_three_attempts(self, call):
        self._make_card()
        first = SignalVerdictService.run(account=self.account, limit=1)
        second = SignalVerdictService.run(account=self.account, limit=1)
        third = SignalVerdictService.run(account=self.account, limit=1)
        self.assertEqual(call.call_count, 3)
        self.assertEqual(first['unavailable'], 1)
        self.assertEqual(second['unavailable'], 1)
        self.assertEqual(third['unavailable'], 1)
        self.assertEqual(SignalVerdictService.pending_count(self.account), 0)

    @patch(
        'apps.decision.verdicts._call_provider',
        return_value='{"is_approved": true, "confidence": 0.7, "risk_level": "LOW", "reasoning": "Ок"}',
    )
    def test_approved_counter_is_reported(self, _call):
        self._make_card()
        result = SignalVerdictService.run(account=self.account, limit=1)
        self.assertEqual(result['approved'], 1)
        self.assertEqual(result['rejected'], 0)

    @patch(
        'apps.decision.verdicts._call_provider',
        return_value='{"is_approved": false, "confidence": 0.8, "risk_level": "HIGH", "reasoning": "Против тренда"}',
    )
    def test_rejected_counter_is_reported(self, _call):
        self._make_card()
        result = SignalVerdictService.run(account=self.account, limit=1)
        self.assertEqual(result['rejected'], 1)
        self.assertEqual(result['approved'], 0)

    @patch(
        'apps.decision.verdicts._call_provider',
        return_value='{"is_approved": true, "confidence": 0.7, "risk_level": "LOW", "reasoning": "Ок"}',
    )
    def test_broken_card_does_not_stop_the_pass(self, call):
        # signal не словарь: карточка получает UNAVAILABLE, но проход идёт дальше
        cards = self._make_cards(2)
        TradeProposal.objects.filter(pk=cards[0].pk).update(signal=['не', 'словарь'])
        result = SignalVerdictService.run(account=self.account, limit=2)
        self.assertEqual(call.call_count, 1)
        self.assertEqual(result['evaluated'], 2)
        self.assertEqual(result['unavailable'], 1)
        self.assertEqual(result['approved'], 1)

    @patch(
        'apps.decision.verdicts._call_provider',
        return_value='{"is_approved": true, "confidence": 0.7, "risk_level": "LOW", "reasoning": "Ок"}',
    )
    def test_stale_cards_do_not_escape_the_budget(self, call):
        # бюджет покрывает и проход по просроченным: часы уже в конце бюджета
        self._make_card(created_at=timezone.now() - timedelta(days=8))
        # первый вызов задаёт deadline (0 + 60), дальше часы уже за пределами
        ticks = iter([0.0] + [999.0] * 10)
        with patch('apps.decision.verdicts._monotonic', side_effect=lambda: next(ticks)):
            result = SignalVerdictService.run(account=self.account, budget_sec=60)
        self.assertTrue(result['skipped_budget'])
        self.assertEqual(result['expired'], 0)
        self.assertEqual(call.call_count, 0)

    def test_only_manual_cards_are_selected(self):
        self._make_card(mode='PAPER')
        self.assertEqual(SignalVerdictService.pending_count(self.account), 0)

    def test_run_skips_call_when_budget_is_exhausted(self):
        """Бюджет исчерпан: вызов не начинаем, попытка не тратится."""
        self._make_card()
        # Первый вызов задаёт deadline (0 + 60), дальше часы уже за ним.
        ticks = iter([0.0] + [999.0] * 10)
        with patch('apps.decision.verdicts._monotonic', side_effect=lambda: next(ticks)), \
                patch.object(SignalVerdictService, 'evaluate') as evaluate:
            result = SignalVerdictService.run(account=self.account, budget_sec=60)
        self.assertTrue(result['skipped_budget'])
        evaluate.assert_not_called()
        self.assertEqual(result['evaluated'], 0)

    def test_run_skips_call_when_remaining_budget_is_too_short(self):
        """Остаток меньше MIN_CALL_SECONDS: таймаут съел бы попытку впустую."""
        self._make_card()
        # 57 < 60 — карточка ещё «в бюджете», но на вызов остаётся 3 с.
        ticks = iter([0.0, 57.0] + [57.0] * 10)
        with patch('apps.decision.verdicts._monotonic', side_effect=lambda: next(ticks)), \
                patch.object(SignalVerdictService, 'evaluate') as evaluate:
            result = SignalVerdictService.run(account=self.account, budget_sec=60)
        self.assertTrue(result['skipped_budget'])
        evaluate.assert_not_called()
        self.assertEqual(SignalVerdictService.pending_count(self.account), 1)

    def test_run_without_provider_is_skipped_and_writes_nothing(self):
        # Без ключа проход не должен трогать очередь: иначе каждая карточка
        # получила бы «нет ответа» и выгорела бы до появления ключа.
        self._make_card()
        with patch.object(SignalVerdictService, 'is_configured', return_value=False):
            result = SignalVerdictService.run(account=self.account)
        self.assertTrue(result['skipped_not_configured'])
        self.assertEqual(result['evaluated'], 0)
        self.assertEqual(result['expired'], 0)
        self.assertFalse(SignalVerdict.objects.exists())

    @patch(
        'apps.decision.verdicts._call_provider',
        return_value='{"is_approved": true, "confidence": 0.7, "risk_level": "LOW", "reasoning": "Ок"}',
    )
    def test_result_reports_skipped_not_configured_false_when_ready(self, _call):
        # Вызывающий код читает ключ без проверок: он обязан быть всегда.
        self._make_card()
        result = SignalVerdictService.run(account=self.account, limit=1)
        self.assertFalse(result['skipped_not_configured'])

    @patch('apps.decision.verdicts._call_provider', side_effect=VerdictProviderError('сбой'))
    def test_force_requeues_exhausted_card(self, call):
        card = self._make_card()
        for _ in range(3):
            SignalVerdictService.run(account=self.account, limit=1)
        self.assertEqual(SignalVerdictService.pending_count(self.account), 0)

        call.side_effect = None
        call.return_value = (
            '{"is_approved": false, "confidence": 0.8, "risk_level": "HIGH", '
            '"reasoning": "Против тренда"}'
        )
        result = SignalVerdictService.run(
            account=self.account, limit=1, force=True,
        )
        self.assertEqual(result['evaluated'], 1)
        verdict = SignalVerdict.objects.get(proposal=card)
        self.assertEqual(verdict.decision, 'REJECT')
        self.assertEqual(verdict.attempts, 4)
        self.assertEqual(SignalVerdictService.pending_count(self.account), 0)


class VerdictErrorRedactionTests(VerdictTestBase):
    """Ключ шлюза не должен попадать в запись вердикта через текст ошибки."""

    def test_api_key_is_redacted_from_stored_error(self):
        profile = LLMProviderProfile.objects.create(
            name='Шлюз', kind='openai_compat',
            base_url='https://x.example/v1', api_key='nvapi-secret',
            default_model='m1',
        )
        settings = SystemGlobalSettings.get_settings()
        settings.active_llm_profile = profile
        settings.save()

        with patch(
            'apps.decision.verdicts._call_provider',
            side_effect=VerdictProviderError(
                'Ошибка запроса: неверный заголовок Authorization: Bearer nvapi-secret'
            ),
        ):
            verdict = SignalVerdictService.evaluate(self.proposal)

        self.assertIn('***', verdict.error)
        self.assertNotIn('nvapi-secret', verdict.error)
        # Диагностика не обрезается: остальной текст ошибки остаётся целиком.
        self.assertIn('неверный заголовок Authorization', verdict.error)

    def test_empty_api_key_leaves_error_text_intact(self):
        """Пустой ключ не заменяется: str.replace('') вставил бы маску везде."""
        settings = SystemGlobalSettings.get_settings()
        settings.default_llm_provider = 'google'
        settings.default_model_name = 'gemini-2.5-flash'
        settings.save()
        message = 'Провайдер вернул пустой ответ'

        with patch('apps.decision.verdicts.AdvisorCredential.get_key', return_value=''), \
                patch.dict(os.environ, {'GEMINI_API_KEY': ''}), \
                patch(
                    'apps.decision.verdicts._call_provider',
                    side_effect=VerdictProviderError(message),
                ):
            verdict = SignalVerdictService.evaluate(self.proposal)

        self.assertEqual(verdict.error, message)
        self.assertNotIn('***', verdict.error)


class VerdictTimeCapTests(VerdictTestBase):
    """Один вызов не переживает бюджет прохода."""

    @patch('openai.OpenAI')
    def test_evaluate_caps_timeout_by_budget(self, mock_openai):
        profile = LLMProviderProfile.objects.create(
            name='Шлюз', kind='openai_compat',
            base_url='https://x.example/v1', api_key='nvapi-secret',
            default_model='m1', timeout_sec=180,
        )
        settings = SystemGlobalSettings.get_settings()
        settings.active_llm_profile = profile
        settings.save()
        mock_openai.return_value.chat.completions.create.return_value.choices = [
            SimpleNamespace(message=SimpleNamespace(
                content=(
                    '{"is_approved": true, "confidence": 0.7, '
                    '"risk_level": "LOW", "reasoning": "Ок"}'
                ),
            )),
        ]

        verdict = SignalVerdictService.evaluate(self.proposal, time_cap=7)

        self.assertEqual(verdict.decision, 'APPROVE')
        client_timeout = mock_openai.call_args[1]['timeout']
        self.assertLessEqual(client_timeout, 7)
        self.assertGreaterEqual(client_timeout, 1)

    @patch('openai.OpenAI')
    def test_evaluate_without_time_cap_keeps_profile_timeout(self, mock_openai):
        profile = LLMProviderProfile.objects.create(
            name='Шлюз', kind='openai_compat',
            base_url='https://x.example/v1', api_key='nvapi-secret',
            default_model='m1', timeout_sec=180,
        )
        settings = SystemGlobalSettings.get_settings()
        settings.active_llm_profile = profile
        settings.save()
        mock_openai.return_value.chat.completions.create.return_value.choices = [
            SimpleNamespace(message=SimpleNamespace(
                content=(
                    '{"is_approved": true, "confidence": 0.7, '
                    '"risk_level": "LOW", "reasoning": "Ок"}'
                ),
            )),
        ]

        SignalVerdictService.evaluate(self.proposal)

        self.assertEqual(mock_openai.call_args[1]['timeout'], 180)


class VerdictPayloadTests(SimpleTestCase):
    """Контракт разбора ответа: мусор не должен превращаться в вердикт."""

    def test_confidence_is_clamped_and_risk_normalised(self):
        payload = _parse_payload(
            '{"is_approved": true, "confidence": 1.7, "risk_level": " high ", "reasoning": "Ок"}',
        )
        self.assertTrue(payload.is_approved)
        self.assertEqual(payload.confidence, 1.0)
        self.assertEqual(payload.risk_level, 'HIGH')

    def test_unknown_risk_level_and_negative_confidence_fall_back(self):
        payload = _parse_payload(
            '{"is_approved": false, "confidence": -3, "risk_level": "КРИТИЧНЫЙ", "reasoning": "Нет"}',
        )
        self.assertEqual(payload.confidence, 0.0)
        self.assertEqual(payload.risk_level, 'MEDIUM')

    def test_missing_key_is_provider_error(self):
        with self.assertRaises(VerdictProviderError):
            _parse_payload('{"is_approved": true, "confidence": 0.5}')


class VerdictProviderConfigTests(TestCase):
    """Локальный провайдер и пустой ключ: сбой до сети, без реальных вызовов."""

    def setUp(self):
        self.settings_row = SystemGlobalSettings.get_settings()

    def test_local_provider_is_not_configured(self):
        self.settings_row.default_llm_provider = 'local'
        self.settings_row.default_model_name = 'llama3'
        self.settings_row.save()
        self.assertFalse(SignalVerdictService.is_configured())
        with self.assertRaises(VerdictProviderError) as ctx:
            _call_provider('local', 'llama3', '', SYSTEM_PROMPT, 'сетап', 5)
        self.assertIn('local', str(ctx.exception))

    def test_missing_key_is_not_configured_and_raises(self):
        self.settings_row.default_llm_provider = 'google'
        self.settings_row.save()
        with patch('apps.decision.verdicts.AdvisorCredential.get_key', return_value=''), \
                patch.dict(os.environ, {'GEMINI_API_KEY': '', 'OPENAI_API_KEY': '', 'ANTHROPIC_API_KEY': ''}):
            self.assertFalse(SignalVerdictService.is_configured())
            with self.assertRaises(VerdictProviderError) as ctx:
                _call_provider('google', 'gemini-2.5-flash', '', SYSTEM_PROMPT, 'сетап', 5)
        self.assertIn('Ключ провайдера не задан', str(ctx.exception))

    def test_stored_key_makes_provider_configured(self):
        self.settings_row.default_llm_provider = 'openai'
        self.settings_row.default_model_name = 'gpt-4o-mini'
        self.settings_row.save()
        with patch('apps.decision.verdicts.AdvisorCredential.get_key', return_value='sk-test'):
            self.assertTrue(SignalVerdictService.is_configured())
            self.assertEqual(
                SignalVerdictService.resolve_provider(),
                ('openai', 'gpt-4o-mini', 'sk-test'),
            )

    def test_deepseek_with_stored_key_is_not_configured(self):
        # ключ есть, но ветки вызова у deepseek нет: экран не должен обещать вызов
        self.settings_row.default_llm_provider = 'deepseek'
        self.settings_row.default_model_name = 'deepseek-chat'
        self.settings_row.save()
        with patch('apps.decision.verdicts.AdvisorCredential.get_key', return_value='sk-deepseek'):
            self.assertFalse(SignalVerdictService.is_configured())


class VerdictConfigFailureTests(VerdictTestBase):
    """Конфигурационный сбой не расходует попытки: очередь не выгорает.

    До правки три «ключа нет» превращали карточку в терминальный UNAVAILABLE,
    и к моменту появления ключа оценивать было нечего.
    """

    NO_KEY_ENV = {'GEMINI_API_KEY': '', 'OPENAI_API_KEY': '', 'ANTHROPIC_API_KEY': ''}

    def setUp(self):
        super().setUp()
        self.settings_row = SystemGlobalSettings.get_settings()
        self.settings_row.default_llm_provider = 'google'
        self.settings_row.default_model_name = 'gemini-2.5-flash'
        self.settings_row.save()

    def test_missing_key_does_not_burn_attempts(self):
        with patch.dict(os.environ, self.NO_KEY_ENV), \
                patch('apps.decision.verdicts.AdvisorCredential.get_key', return_value=''):
            for _ in range(3):
                verdict = SignalVerdictService.evaluate(self.proposal)
                self.assertEqual(verdict.decision, 'UNAVAILABLE')
                self.assertEqual(verdict.attempts, 0)
                self.assertIn('Ключ провайдера не задан', verdict.error)
            self.assertEqual(SignalVerdictService.pending_count(self.account), 1)

    def test_unsupported_provider_does_not_burn_attempts(self):
        # deepseek есть в PROVIDER_CHOICES, но ветки вызова у него нет:
        # это дефект настройки, а не сбой вызова.
        self.settings_row.default_llm_provider = 'deepseek'
        self.settings_row.default_model_name = 'deepseek-chat'
        self.settings_row.save()
        with patch('apps.decision.verdicts.AdvisorCredential.get_key', return_value='sk-deepseek'):
            for _ in range(3):
                verdict = SignalVerdictService.evaluate(self.proposal)
                self.assertEqual(verdict.decision, 'UNAVAILABLE')
                self.assertEqual(verdict.attempts, 0)
                self.assertIn('не поддерживается', verdict.error)
            self.assertEqual(SignalVerdictService.pending_count(self.account), 1)

    @patch('apps.decision.verdicts._call_provider', side_effect=VerdictProviderError('сбой'))
    def test_real_provider_failure_still_burns_attempts(self, _call):
        # Защита от отмены штатного предела: настоящий сбой вызова по-прежнему
        # считается попыткой и выводит карточку из очереди после третьей.
        for _ in range(3):
            verdict = SignalVerdictService.evaluate(self.proposal)
        self.assertEqual(verdict.attempts, 3)
        self.assertEqual(verdict.decision, 'UNAVAILABLE')
        self.assertEqual(SignalVerdictService.pending_count(self.account), 0)


class VerdictPendingQuerysetTests(VerdictTestBase):
    """Очередь по умолчанию не отдаёт выгоревшие карточки, --force отдаёт."""

    def _exhausted(self, error='сбой'):
        SignalVerdict.objects.create(
            proposal=self.proposal, account=self.account, decision='UNAVAILABLE',
            attempts=3, error=error, pair_symbol='BTC/USDT:USDT',
        )

    def test_exhausted_card_is_hidden_without_force(self):
        self._exhausted()
        self.assertEqual(list(_pending_queryset(self.account)), [])
        self.assertEqual(
            list(_pending_queryset(self.account, include_exhausted=True)),
            [self.proposal],
        )

    def test_too_old_card_stays_terminal_even_with_force(self):
        # Возраст есть возраст: force не воскрешает карточку, у которой
        # свечей для честного входа уже не собрать.
        self._exhausted(error='TOO_OLD')
        self.assertEqual(
            list(_pending_queryset(self.account, include_exhausted=True)), [],
        )
