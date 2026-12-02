from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from apps.decision.models import SignalVerdict
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.execution.models import TradeProposal
from apps.execution.verdict_stats import (
    count_outcomes,
    empty_shadow_summary,
    shadow_summary,
)


class VerdictStatsTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="verdict_stats_tester", password="secret")
        self.account = ExchangeAccount.objects.create(
            user=self.user,
            name="Bybit Verdict Stats",
            exchange_id="bybit",
            balance_usdt=Decimal("5000.00"),
            is_testnet=False,
            is_active=True,
        )
        self.pair = TradingPair.objects.create(
            exchange=self.account,
            symbol="BTC/USDT:USDT",
            base_asset="BTC",
            quote_asset="USDT",
            min_notional=Decimal("5.0"),
            is_active=True,
        )
        self.key = (self.pair.symbol, "triple_supertrend", "1d")

    def _finalized(
        self,
        *,
        r,
        pnl,
        decision=None,
        failure_reason="",
        strategy="triple_supertrend",
        final=True,
    ):
        proposal = TradeProposal.objects.create(
            account=self.account,
            pair=self.pair,
            mode="MANUAL",
            status="EXPIRED",
            side="LONG",
            entry_price=100,
            stop_loss_price=95,
            take_profit_price=110,
            size_usd=1000,
            expires_at=timezone.now(),
            signal={"strategy": strategy, "timeframe": "1d"},
            outcome_is_final=final,
            outcome_status=("TP_HIT" if pnl > 0 else "SL_HIT") if final else "",
            outcome_pnl_usd=pnl if final else None,
            outcome_r=r if final else None,
            outcome_failure_reason=failure_reason,
        )
        if decision:
            SignalVerdict.objects.create(
                proposal=proposal,
                account=self.account,
                decision=decision,
                pair_symbol=self.pair.symbol,
                strategy=strategy,
                timeframe="1d",
            )
        return proposal

    def test_reject_is_excluded_from_live_and_counted_in_shadow(self):
        self._finalized(r=1.0, pnl=10, decision="REJECT")
        self._finalized(r=-1.0, pnl=-10, decision="APPROVE")
        live = count_outcomes(self.account)
        shadow = count_outcomes(self.account, verdict_filter="only_reject")
        self.assertEqual(live[self.key]["count"], 1)
        self.assertEqual(shadow[self.key]["count"], 1)

    def test_unavailable_and_missing_verdict_count_as_live(self):
        self._finalized(r=1.0, pnl=10, decision="UNAVAILABLE")
        self._finalized(r=1.0, pnl=10, decision=None)
        self.assertEqual(count_outcomes(self.account)[self.key]["count"], 2)

    def test_unavailable_is_not_counted_as_approved_in_shadow(self):
        # теневое сравнение — только по карточкам, которые ИИ решил
        self._finalized(r=1.0, pnl=10, decision="UNAVAILABLE")
        self._finalized(r=1.0, pnl=10, decision=None)
        self._finalized(r=1.0, pnl=10, decision="APPROVE")
        self.assertEqual(
            count_outcomes(self.account, verdict_filter="only_approve")[self.key]["count"], 1,
        )

    def test_shadow_summary_not_ready_below_thirty(self):
        for _ in range(12):
            self._finalized(r=-1.0, pnl=-10, decision="REJECT")
        summary = shadow_summary(self.account)
        self.assertFalse(summary["total"]["ready"])
        self.assertIn("12 из 30", summary["total"]["verdict_text"])

    def test_shadow_summary_ready_and_reports_rejects_losing(self):
        # отклонённые: 30 минусов; одобренные: 30 плюсов и 5 мелких минусов
        for _ in range(30):
            self._finalized(r=-1.0, pnl=-10, decision="REJECT")
        for _ in range(30):
            self._finalized(r=1.0, pnl=10, decision="APPROVE")
        for _ in range(5):
            self._finalized(r=-1.0, pnl=-1, decision="APPROVE")
        summary = shadow_summary(self.account)
        self.assertTrue(summary["total"]["ready"])
        self.assertEqual(summary["total"]["verdict_tone"], "good")

    def test_shadow_summary_flags_filter_cutting_profit(self):
        # отклонённые прибыльны: 30 плюсов против 5 мелких минусов
        for _ in range(30):
            self._finalized(r=1.0, pnl=10, decision="REJECT")
        for _ in range(5):
            self._finalized(r=-1.0, pnl=-1, decision="REJECT")
        summary = shadow_summary(self.account)
        self.assertTrue(summary["total"]["ready"])
        self.assertEqual(summary["total"]["verdict_tone"], "bad")

    def test_duplicates_and_invalid_risk_still_excluded(self):
        self._finalized(r=1.0, pnl=10, decision="REJECT", failure_reason="DUPLICATE")
        self._finalized(r=1.0, pnl=10, decision="REJECT", failure_reason="INVALID_RISK")
        self._finalized(r=1.0, pnl=10, decision="REJECT", failure_reason="EXEC_ERROR")
        self.assertEqual(count_outcomes(self.account, verdict_filter="only_reject"), {})

    def test_alarm_when_rejects_exceed_half_of_verdicts(self):
        for _ in range(8):
            self._finalized(r=-1.0, pnl=-10, decision="REJECT")
        for _ in range(2):
            self._finalized(r=1.0, pnl=10, decision="APPROVE")
        summary = shadow_summary(self.account)
        self.assertTrue(summary["total"]["alarm"])
        self.assertEqual(summary["total"]["reject_share"], 0.8)

    def test_no_alarm_when_rejects_are_minority(self):
        for _ in range(3):
            self._finalized(r=-1.0, pnl=-10, decision="REJECT")
        for _ in range(7):
            self._finalized(r=1.0, pnl=10, decision="APPROVE")
        self.assertFalse(shadow_summary(self.account)["total"]["alarm"])

    def test_all_wins_rejects_are_worst_case_not_unknown(self):
        # У отклонённых нет ни одного убытка: profit_factor вернёт None.
        # Это не «сравнение невозможно», а худший случай фильтра.
        for _ in range(30):
            self._finalized(r=1.0, pnl=10, decision="REJECT")
        summary = shadow_summary(self.account)
        self.assertTrue(summary["total"]["ready"])
        self.assertIsNone(summary["total"]["rejected_pf"])
        self.assertEqual(summary["total"]["verdict_tone"], "bad")
        self.assertIn("только прибыльные", summary["total"]["verdict_text"])

    def test_total_profit_factor_sums_buckets_not_averages_links(self):
        # Связка А: 30 плюсов по 10, убытков нет — своего PF не даёт.
        # Связка Б: один плюс на 1 и один минус на 50 — PF 0,02.
        # Среднее по связкам дало бы 0,02 и «сравнение невозможно»;
        # сумма бакетов даёт 301 / 50 = 6,02 и вердикт «режет заработок».
        for _ in range(30):
            self._finalized(r=1.0, pnl=10, decision="REJECT")
        self._finalized(r=1.0, pnl=1, decision="REJECT", strategy="trend_breakout")
        self._finalized(r=-1.0, pnl=-50, decision="REJECT", strategy="trend_breakout")
        summary = shadow_summary(self.account)
        self.assertEqual(summary["total"]["rejected_finished"], 32)
        self.assertEqual(summary["total"]["rejected_pf"], 6.02)
        self.assertEqual(summary["total"]["verdict_tone"], "bad")

    def test_approved_only_link_appears_with_zero_rejected(self):
        # Связка есть только среди одобренных: она обязана быть в per_link,
        # иначе задача 8 не сможет единообразно смотреть словарь.
        self._finalized(r=1.0, pnl=10, decision="APPROVE")
        summary = shadow_summary(self.account)
        self.assertIn(self.key, summary["per_link"])
        self.assertEqual(summary["per_link"][self.key]["rejected"], 0)
        self.assertIsNone(summary["per_link"][self.key]["pf"])

    def test_link_with_rejects_but_no_finished_trades_is_still_listed(self):
        # Ради этого случая и вводился rejected_total: ИИ отклонил карточки,
        # ни одна ещё не закрылась. Ключи из одних только групп сделок его
        # потеряли бы, и на экране не было бы «отклонено 3 · завершено 0».
        for _ in range(3):
            self._finalized(r=0.0, pnl=0, decision="REJECT", final=False)
        summary = shadow_summary(self.account)
        self.assertIn(self.key, summary["per_link"])
        self.assertEqual(summary["per_link"][self.key]["rejected"], 0)
        self.assertEqual(summary["per_link"][self.key]["rejected_total"], 3)

    def test_broken_signal_does_not_crash_live_stats(self):
        # Карточка с signal=[] не должна ронять страницу: она открывается
        # каждым запросом, и одна битая строка в архиве её обрушит.
        proposal = self._finalized(r=1.0, pnl=10, decision="REJECT")
        TradeProposal.objects.filter(pk=proposal.pk).update(signal=[])
        stats = count_outcomes(self.account, verdict_filter="only_reject")
        self.assertEqual(stats[("BTC/USDT:USDT", "unknown", "")]["count"], 1)

    def test_unknown_verdict_filter_raises(self):
        # Опечатка в фильтре не должна молча возвращать нефильтрованную
        # статистику: «only_rejects» вместо «only_reject» вернул бы всё.
        with self.assertRaises(ValueError):
            count_outcomes(self.account, verdict_filter="only_rejects")

    def test_rejected_total_matches_broken_signal_key(self):
        # Ключ отклонённых обязан совпадать с ключом сделки, иначе счётчик
        # «отклонено N» читается нулём именно у битых карточек.
        for _ in range(2):
            proposal = self._finalized(r=1.0, pnl=10, decision="REJECT", final=False)
            TradeProposal.objects.filter(pk=proposal.pk).update(signal=[])
        summary = shadow_summary(self.account)
        self.assertIn(("BTC/USDT:USDT", "unknown", ""), summary["per_link"])
        self.assertEqual(
            summary["per_link"][("BTC/USDT:USDT", "unknown", "")]["rejected_total"], 2,
        )

    def test_rejected_total_merges_signal_groups_of_one_link(self):
        # values('proposal__signal') группирует по всему JSON: карточки одной
        # связки с разными прочими ключами сигнала приходят разными строками.
        # Счётчик обязан сложить их, а не перезаписать последней группой.
        first = self._finalized(r=1.0, pnl=10, decision="REJECT", final=False)
        second = self._finalized(r=1.0, pnl=10, decision="REJECT", final=False)
        TradeProposal.objects.filter(pk=first.pk).update(
            signal={"strategy": "triple_supertrend", "timeframe": "1d", "entry_price": 100},
        )
        TradeProposal.objects.filter(pk=second.pk).update(
            signal={"strategy": "triple_supertrend", "timeframe": "1d", "entry_price": 101},
        )
        summary = shadow_summary(self.account)
        self.assertEqual(summary["per_link"][self.key]["rejected_total"], 2)

    def test_rejected_total_excludes_junk_cards(self):
        # Дубли, отказы риска и ошибки исполнения не станут сделками никогда.
        # Если считать их в rejected_total, разница «отклонено − завершено»
        # перестанет означать «ещё в работе» и смешается с мусором.
        for reason in ("DUPLICATE", "INVALID_RISK", "EXEC_ERROR"):
            self._finalized(r=0.0, pnl=0, decision="REJECT", final=False,
                            failure_reason=reason)
        self._finalized(r=0.0, pnl=0, decision="REJECT", final=False)
        summary = shadow_summary(self.account)
        self.assertEqual(summary["per_link"][self.key]["rejected_total"], 1)


class EmptyShadowSummaryTests(TestCase):
    """Заглушка на случай падения сводки: форма обязана совпадать с пустой.

    Иначе шаблон, завязанный на ключи `total`, отрисует прочерки или упадёт
    второй раз — уже на рендере, и страница /signals/ отдаст 500.
    """

    def setUp(self):
        self.user = User.objects.create_user(username="empty_shadow_tester", password="secret")
        self.account = ExchangeAccount.objects.create(
            user=self.user,
            name="Bybit Empty Shadow",
            exchange_id="bybit",
            balance_usdt=Decimal("1000.00"),
            is_testnet=False,
            is_active=True,
        )

    def test_empty_summary_matches_shadow_summary_without_data(self):
        self.assertEqual(empty_shadow_summary(), shadow_summary(self.account))

    def test_empty_summary_is_not_shared_between_calls(self):
        first = empty_shadow_summary()
        first["total"]["alarm"] = True
        first["per_link"]["x"] = {}
        self.assertFalse(empty_shadow_summary()["total"]["alarm"])
        self.assertEqual(empty_shadow_summary()["per_link"], {})
