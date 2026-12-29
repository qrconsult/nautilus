"""Security tests for M-09: browser MCP read-only enforcement in api_agents_mcp_test.

M-09: the /api/agents/mcp-test/ browser endpoint must enforce a read-only
allowlist for non-staff users. nautilus_open_trade is blocked for everyone
(including staff). Non-staff calling any tool outside the allowlist (including
unknown tool names) receives HTTP 403 and call_tool is never invoked.

Follow-up: strict JSON-object validation for `arguments` (explicit falsy
non-object values like [], "", 0, False, null are rejected with 400), and a
read-only guard preventing ExchangeAccount/TradingPair auto-creation for
allowlisted tools that route through _resolve_user_account/_ensure_default_pairs.
"""

import json
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase

from apps.exchanges.models import ExchangeAccount, TradingPair


class McpBrowserReadOnlyTests(TestCase):
    def setUp(self):
        self.nonstaff = User.objects.create_user(
            username='m09_nonstaff', password='pw', is_staff=False,
        )
        self.staff = User.objects.create_user(
            username='m09_staff', password='pw', is_staff=True,
        )
        self.url = '/api/agents/mcp-test/'

    def _ensure_account_with_pairs(self, user):
        """Create an ExchangeAccount and default TradingPairs for a user.

        The read-only guard in api_agents_mcp_test requires existing
        account+pair state before allowing nautilus_get_chart_indicators and
        nautilus_get_positions_signals to reach call_tool.
        """
        account = ExchangeAccount.objects.create(
            user=user,
            name='Test Account',
            exchange_id='bybit',
            balance_usdt=1000.0,
            is_testnet=False,
        )
        TradingPair.objects.create(
            exchange=account,
            symbol='BTC/USDT:USDT',
            base_asset='BTC',
            quote_asset='USDT',
            is_active=True,
        )
        return account

    def _post(self, tool, arguments=None):
        payload = {'tool': tool}
        if arguments is not None:
            payload['arguments'] = arguments
        return self.client.post(
            self.url,
            data=json.dumps(payload),
            content_type='application/json',
        )

    @patch('scripts.nautilus_mcp.call_tool')
    def test_nonstaff_allowlisted_tool_reaches_call_tool(self, mock_call_tool):
        """Non-staff + allowlisted read-only tool → 200, call_tool called once with username."""
        self._ensure_account_with_pairs(self.nonstaff)
        mock_call_tool.return_value = {'indicators': {'rsi': 55.0}}
        self.client.force_login(self.nonstaff)
        resp = self._post('nautilus_get_chart_indicators', {'symbol': 'BTC/USDT'})
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()['ok'])
        mock_call_tool.assert_called_once()
        args, kwargs = mock_call_tool.call_args
        self.assertEqual(args[0], 'nautilus_get_chart_indicators')
        self.assertEqual(args[1], {'symbol': 'BTC/USDT'})
        self.assertEqual(kwargs.get('username'), 'm09_nonstaff')

    @patch('scripts.nautilus_mcp.call_tool')
    def test_nonstaff_all_allowlisted_tools_reach_call_tool(self, mock_call_tool):
        """All three allowlisted tools work for non-staff (with account state)."""
        self._ensure_account_with_pairs(self.nonstaff)
        mock_call_tool.return_value = {'ok': True}
        self.client.force_login(self.nonstaff)
        for tool in (
            'nautilus_get_chart_indicators',
            'nautilus_get_positions_signals',
            'nautilus_get_geopolitical_events',
        ):
            resp = self._post(tool, {})
            self.assertEqual(resp.status_code, 200, f'{tool} should return 200')
        self.assertEqual(mock_call_tool.call_count, 3)

    @patch('scripts.nautilus_mcp.call_tool')
    def test_nonstaff_non_allowlisted_tools_rejected_403(self, mock_call_tool):
        """Non-staff calling non-allowlisted tools → 403, call_tool never called."""
        self.client.force_login(self.nonstaff)
        for tool in (
            'nautilus_ask_advisor',
            'nautilus_scan_arbitrage',
            'nautilus_get_watchlist',
            'nautilus_search_knowledge',
            'nautilus_get_macro_context',
            'nautilus_get_market_strategies',
            'nautilus_oil_shock_analysis',
            'nautilus_similar_historical_regimes',
            'totally_unknown_tool',
        ):
            resp = self._post(tool, {})
            self.assertEqual(resp.status_code, 403, f'{tool} should return 403, got {resp.status_code}')
            self.assertFalse(resp.json()['ok'])
        mock_call_tool.assert_not_called()

    @patch('scripts.nautilus_mcp.call_tool')
    def test_open_trade_blocked_for_nonstaff(self, mock_call_tool):
        """nautilus_open_trade is rejected for non-staff."""
        self.client.force_login(self.nonstaff)
        resp = self._post('nautilus_open_trade', {'symbol': 'BTC/USDT', 'side': 'long'})
        self.assertIn(resp.status_code, (400, 403))
        self.assertFalse(resp.json()['ok'])
        mock_call_tool.assert_not_called()

    @patch('scripts.nautilus_mcp.call_tool')
    def test_open_trade_blocked_for_staff(self, mock_call_tool):
        """nautilus_open_trade is rejected for staff too (browser endpoint is read-only)."""
        self.client.force_login(self.staff)
        resp = self._post('nautilus_open_trade', {'symbol': 'BTC/USDT', 'side': 'long'})
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(resp.json()['ok'])
        mock_call_tool.assert_not_called()

    @patch('scripts.nautilus_mcp.call_tool')
    def test_staff_ask_advisor_allowed(self, mock_call_tool):
        """Staff can invoke non-allowlisted tools like ask_advisor."""
        mock_call_tool.return_value = {'answer': 'Test answer'}
        self.client.force_login(self.staff)
        resp = self._post('nautilus_ask_advisor', {'question': 'What is the trend?'})
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()['ok'])
        mock_call_tool.assert_called_once()
        args, kwargs = mock_call_tool.call_args
        self.assertEqual(args[0], 'nautilus_ask_advisor')
        self.assertEqual(kwargs.get('username'), 'm09_staff')

    @patch('scripts.nautilus_mcp.call_tool')
    def test_staff_scan_arbitrage_allowed(self, mock_call_tool):
        """Staff can invoke arbitrage scan (non-allowlisted but staff-permitted)."""
        mock_call_tool.return_value = {'opportunities': []}
        self.client.force_login(self.staff)
        resp = self._post('nautilus_scan_arbitrage', {})
        self.assertEqual(resp.status_code, 200)
        mock_call_tool.assert_called_once()

    @patch('scripts.nautilus_mcp.call_tool')
    def test_arguments_must_be_json_object(self, mock_call_tool):
        """Non-dict arguments (string that parses to a list) are rejected with 400."""
        self.client.force_login(self.nonstaff)
        # arguments as a JSON string that parses to a list
        resp = self.client.post(
            self.url,
            data=json.dumps({'tool': 'nautilus_get_geopolitical_events', 'arguments': '[1,2,3]'}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 400)
        mock_call_tool.assert_not_called()

    @patch('scripts.nautilus_mcp.call_tool')
    def test_arguments_as_json_string_dict_accepted(self, mock_call_tool):
        """Arguments provided as a JSON string that parses to a dict are accepted."""
        mock_call_tool.return_value = {'events': []}
        self.client.force_login(self.nonstaff)
        resp = self.client.post(
            self.url,
            data=json.dumps({
                'tool': 'nautilus_get_geopolitical_events',
                'arguments': json.dumps({'region': 'global'}),
            }),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200)
        mock_call_tool.assert_called_once()
        args, _ = mock_call_tool.call_args
        self.assertEqual(args[1], {'region': 'global'})

    @patch('scripts.nautilus_mcp.call_tool')
    def test_invalid_json_arguments_string_rejected(self, mock_call_tool):
        """Malformed JSON string arguments are rejected with 400."""
        self.client.force_login(self.nonstaff)
        resp = self.client.post(
            self.url,
            data=json.dumps({'tool': 'nautilus_get_geopolitical_events', 'arguments': '{invalid'}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 400)
        mock_call_tool.assert_not_called()

    # ------------------------------------------------------------------
    # Follow-up: strict JSON-object validation — explicit falsy non-object
    # values must be rejected with 400, not silently coerced to {}.
    # ------------------------------------------------------------------

    @patch('scripts.nautilus_mcp.call_tool')
    def test_explicit_falsy_non_object_arguments_rejected(self, mock_call_tool):
        """Explicit [], "", 0, False, null in arguments → 400, call_tool never called."""
        self.client.force_login(self.nonstaff)
        falsy_values = [
            [],       # empty list
            '',       # empty string
            0,        # zero
            False,    # boolean false
            None,     # JSON null
        ]
        for val in falsy_values:
            resp = self.client.post(
                self.url,
                data=json.dumps({
                    'tool': 'nautilus_get_geopolitical_events',
                    'arguments': val,
                }),
                content_type='application/json',
            )
            self.assertEqual(
                resp.status_code, 400,
                f'arguments={val!r} should return 400, got {resp.status_code}',
            )
            self.assertFalse(resp.json()['ok'])
        mock_call_tool.assert_not_called()

    @patch('scripts.nautilus_mcp.call_tool')
    def test_missing_arguments_defaults_to_empty_dict(self, mock_call_tool):
        """Missing 'arguments' key is intentionally allowed and defaults to {}."""
        mock_call_tool.return_value = {'count': 0, 'events': []}
        self.client.force_login(self.nonstaff)
        resp = self.client.post(
            self.url,
            data=json.dumps({'tool': 'nautilus_get_geopolitical_events'}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200)
        mock_call_tool.assert_called_once()
        args, _ = mock_call_tool.call_args
        self.assertEqual(args[1], {})

    # ------------------------------------------------------------------
    # Follow-up: read-only guard — no ExchangeAccount/TradingPair writes
    # for allowlisted tools that route through _resolve_user_account and
    # _ensure_default_pairs inside call_tool.
    # ------------------------------------------------------------------

    @patch('scripts.nautilus_mcp.call_tool')
    def test_no_account_created_for_chart_indicators(self, mock_call_tool):
        """Non-staff without an ExchangeAccount calling nautilus_get_chart_indicators
        gets 404 and no ExchangeAccount row is created (call_tool not reached)."""
        self.client.force_login(self.nonstaff)
        self.assertEqual(ExchangeAccount.objects.filter(user=self.nonstaff).count(), 0)
        resp = self._post('nautilus_get_chart_indicators', {'symbol': 'BTC/USDT'})
        self.assertEqual(resp.status_code, 404)
        self.assertFalse(resp.json()['ok'])
        self.assertEqual(ExchangeAccount.objects.filter(user=self.nonstaff).count(), 0)
        mock_call_tool.assert_not_called()

    @patch('scripts.nautilus_mcp.call_tool')
    def test_no_account_created_for_positions_signals(self, mock_call_tool):
        """Non-staff without an ExchangeAccount calling nautilus_get_positions_signals
        gets 404 and no ExchangeAccount row is created (call_tool not reached)."""
        self.client.force_login(self.nonstaff)
        self.assertEqual(ExchangeAccount.objects.filter(user=self.nonstaff).count(), 0)
        resp = self._post('nautilus_get_positions_signals', {})
        self.assertEqual(resp.status_code, 404)
        self.assertFalse(resp.json()['ok'])
        self.assertEqual(ExchangeAccount.objects.filter(user=self.nonstaff).count(), 0)
        mock_call_tool.assert_not_called()

    @patch('scripts.nautilus_mcp.call_tool')
    def test_no_pairs_created_for_chart_indicators(self, mock_call_tool):
        """Non-staff with an account but no TradingPair calling
        nautilus_get_chart_indicators gets 404 and no TradingPair row is created."""
        account = ExchangeAccount.objects.create(
            user=self.nonstaff,
            name='Test Account',
            exchange_id='bybit',
            balance_usdt=1000.0,
            is_testnet=False,
        )
        self.assertEqual(TradingPair.objects.filter(exchange=account).count(), 0)
        self.client.force_login(self.nonstaff)
        resp = self._post('nautilus_get_chart_indicators', {'symbol': 'BTC/USDT'})
        self.assertEqual(resp.status_code, 404)
        self.assertFalse(resp.json()['ok'])
        self.assertEqual(TradingPair.objects.filter(exchange=account).count(), 0)
        mock_call_tool.assert_not_called()

    @patch('scripts.nautilus_mcp.call_tool')
    def test_no_pairs_created_for_positions_signals(self, mock_call_tool):
        """Non-staff with an account but no TradingPair calling
        nautilus_get_positions_signals gets 404 and no TradingPair row is created."""
        account = ExchangeAccount.objects.create(
            user=self.nonstaff,
            name='Test Account',
            exchange_id='bybit',
            balance_usdt=1000.0,
            is_testnet=False,
        )
        self.assertEqual(TradingPair.objects.filter(exchange=account).count(), 0)
        self.client.force_login(self.nonstaff)
        resp = self._post('nautilus_get_positions_signals', {})
        self.assertEqual(resp.status_code, 404)
        self.assertFalse(resp.json()['ok'])
        self.assertEqual(TradingPair.objects.filter(exchange=account).count(), 0)
        mock_call_tool.assert_not_called()

    @patch('scripts.nautilus_mcp.call_tool')
    def test_existing_state_allows_call_tool_without_writes(self, mock_call_tool):
        """When account+pair state already exists, allowlisted tools reach call_tool
        and no additional ExchangeAccount/TradingPair rows are created."""
        account = self._ensure_account_with_pairs(self.nonstaff)
        acct_count_before = ExchangeAccount.objects.filter(user=self.nonstaff).count()
        pair_count_before = TradingPair.objects.filter(exchange=account).count()
        mock_call_tool.return_value = {'indicators': {}}
        self.client.force_login(self.nonstaff)
        resp = self._post('nautilus_get_chart_indicators', {'symbol': 'BTC/USDT'})
        self.assertEqual(resp.status_code, 200)
        mock_call_tool.assert_called_once()
        self.assertEqual(
            ExchangeAccount.objects.filter(user=self.nonstaff).count(),
            acct_count_before,
        )
        self.assertEqual(
            TradingPair.objects.filter(exchange=account).count(),
            pair_count_before,
        )

    @patch('scripts.nautilus_mcp.call_tool')
    def test_geopolitical_events_no_guard_needed(self, mock_call_tool):
        """nautilus_get_geopolitical_events returns before account resolution in
        call_tool, so it works without any account state and creates nothing."""
        mock_call_tool.return_value = {'count': 0, 'events': []}
        self.client.force_login(self.nonstaff)
        self.assertEqual(ExchangeAccount.objects.filter(user=self.nonstaff).count(), 0)
        resp = self._post('nautilus_get_geopolitical_events', {})
        self.assertEqual(resp.status_code, 200)
        mock_call_tool.assert_called_once()
        self.assertEqual(ExchangeAccount.objects.filter(user=self.nonstaff).count(), 0)
