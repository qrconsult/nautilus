from django.test import TestCase

from apps.decision.influencer_context import extract_contextual_levels


class ContextualLevelsTests(TestCase):
    def test_extracts_price_with_role_and_quote_and_ignores_years(self):
        text = "В 2026 году ключевая поддержка по BTC находится на $55,000, а цель роста — $74,500."
        levels = extract_contextual_levels(text, asset='BTC', source='@crypto_frontman', date='2026-11-21')
        prices = [l['price'] for l in levels]
        self.assertIn(55000, prices)
        self.assertIn(74500, prices)
        self.assertNotIn(2026, prices)
        sup = next(l for l in levels if l['price'] == 55000)
        self.assertEqual(sup['role'], 'support')
        self.assertEqual(sup['source'], '@crypto_frontman')
        self.assertTrue(len(sup['quote']) > 10)
