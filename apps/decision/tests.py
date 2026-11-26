import tempfile
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from django.test import TestCase

from apps.accounts.models import SystemGlobalSettings
from apps.decision.influencer_context import InfluencerContextService
from apps.decision.telegram import TelegramNotifier


class InfluencerContextTests(TestCase):
    def test_missing_directory_returns_unavailable(self):
        ctx = InfluencerContextService.get_recent_context(
            limit=5, subtitles_dir=Path(tempfile.gettempdir()) / "nonexistent_frontman_dir_99999",
        )
        self.assertFalse(ctx['available'])
        self.assertEqual(ctx['video_count'], 0)
        self.assertEqual(ctx['bias'], 'UNKNOWN')

    def test_parses_newest_first_bias_levels_and_risk_flags(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            # Older bearish video
            (folder / "20260401_[vidold00001]_Старый разбор.txt").write_text(
                "шорт падение пролив слив 85000", encoding="utf-8",
            )
            # Newer bullish videos (higher weight)
            (folder / "20260410_[vidnew00002]_Биткоин прогноз.txt").write_text(
                "лонг бычий рост отскок покупать биткоин 92к 92000 95000 эфир 2500 ставка ФРС ликвидации",
                encoding="utf-8",
            )
            (folder / "20260412_[vidnew00003]_Срочно BTC.txt").write_text(
                "лонг быки рост пробой вверх 92 000 92к 95к Пауэлл геополитика доминация btc.d",
                encoding="utf-8",
            )

            ctx = InfluencerContextService.get_recent_context(limit=10, subtitles_dir=folder)
            self.assertTrue(ctx['available'])
            self.assertEqual(ctx['video_count'], 3)
            self.assertEqual(ctx['latest_date'], '2026-04-12')
            self.assertEqual(ctx['videos'][0]['video_id'], 'vidnew00003')
            self.assertEqual(ctx['bias'], 'BULLISH')
            self.assertIn(92000, ctx['key_levels']['BTC'])
            self.assertIn(2500, ctx['key_levels']['ETH'])
            self.assertIn('ФРС / ставка', ctx['risk_flags'])
            self.assertIn('Геополитика / макро', ctx['risk_flags'])
            self.assertIn('@crypto_frontman', ctx['summary_line'])


class TelegramNotifierTests(TestCase):
    def setUp(self):
        s = SystemGlobalSettings.get_settings()
        s.telegram_alerts_enabled = True
        s.telegram_bot_token = "12345:TESTTOKEN"
        s.telegram_chat_id = "999888"
        s.save()

    @patch("apps.decision.telegram.TelegramNotifier._send_html", return_value=True)
    def test_send_signal_alert_formats_sizing_ladder_and_context(self, mock_send):
        signal = {
            'pair': 'BTC/USDT:USDT',
            'strategy': 'triple_supertrend',
            'timeframe': '4h',
            'action': 'LONG',
            'entry_price': 90000.0,
            'stop_loss': 88200.0,
            'stop_pct': 2.0,
            'step_r': 1.0,
            'trailing_ladder': [
                {'step': 1, 'trigger_r': 1.0, 'lock_r': 0.0, 'label': 'БУ (0R)', 'trigger_price': 91800.0, 'new_stop': 90000.0},
                {'step': 2, 'trigger_r': 2.0, 'lock_r': 1.0, 'label': '+1R', 'trigger_price': 93600.0, 'new_stop': 91800.0},
            ],
            'reason': 'Triple SuperTrend 4h LONG',
        }
        ctx = {'available': True, 'summary_line': '@crypto_frontman: Бычий уклон'}

        ok = TelegramNotifier.send_signal_alert(
            signal, size_usd=Decimal('500.00'), qty=Decimal('0.005556'), influencer_ctx=ctx,
        )
        self.assertTrue(ok)
        mock_send.assert_called_once()
        sent_text = mock_send.call_args[0][0]
        self.assertIn('BTC/USDT:USDT', sent_text)
        self.assertIn('$500.00', sent_text)
        self.assertIn('БУ (0R)', sent_text)
        self.assertIn('@crypto_frontman', sent_text)
