from django.test import SimpleTestCase

from scripts.nautilus_mcp import TOOLS


class McpSchemaTests(SimpleTestCase):
    def test_open_trade_schema_matches_handler(self):
        tool = next(t for t in TOOLS if t['name'] == 'nautilus_open_trade')
        self.assertEqual(
            set(tool['inputSchema']['properties']['mode']['enum']),
            {'MANUAL', 'PAPER', 'LIVE'},
        )
