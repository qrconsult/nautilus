"""SSRF fail-closed validation tests for ssrf_guard, sources, and provider_probe.

All tests use mocks only — no real DNS queries or HTTP/network calls are made.
"""

import socket
import urllib.error
import urllib.request
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase

from apps.decision.ssrf_guard import (
    _is_global_ip_str,
    _normalize_host,
    build_no_redirect_opener,
    is_safe_public_http_url,
)


def _make_getaddrinfo_result(*addresses):
    """Build a fake socket.getaddrinfo return value from IP strings."""
    import ipaddress as _ip

    result = []
    for addr in addresses:
        ip = _ip.ip_address(addr)
        family = socket.AF_INET if ip.version == 4 else socket.AF_INET6
        result.append((family, socket.SOCK_STREAM, 6, '', (addr, 0)))
    return result


class NormalizeHostTests(SimpleTestCase):
    def test_lowercase(self):
        self.assertEqual(_normalize_host('EXAMPLE.COM'), 'example.com')

    def test_strip_trailing_dot(self):
        self.assertEqual(_normalize_host('example.com.'), 'example.com')

    def test_strip_whitespace(self):
        self.assertEqual(_normalize_host('  example.com  '), 'example.com')

    def test_localhost_trailing_dot(self):
        self.assertEqual(_normalize_host('localhost.'), 'localhost')


class IsGlobalIpStrTests(SimpleTestCase):
    def test_public_ipv4_accepted(self):
        self.assertTrue(_is_global_ip_str('8.8.8.8'))
        self.assertTrue(_is_global_ip_str('1.1.1.1'))

    def test_public_ipv6_accepted(self):
        self.assertTrue(_is_global_ip_str('2001:4860:4860::8888'))
        self.assertTrue(_is_global_ip_str('2606:4700:4700::1111'))

    def test_private_ipv4_rejected(self):
        for ip in ('10.0.0.1', '172.16.0.1', '192.168.1.1', '127.0.0.1'):
            with self.subTest(ip=ip):
                self.assertFalse(_is_global_ip_str(ip))

    def test_link_local_ipv4_rejected(self):
        for ip in ('169.254.169.254', '169.254.1.1'):
            with self.subTest(ip=ip):
                self.assertFalse(_is_global_ip_str(ip))

    def test_unspecified_ipv4_rejected(self):
        self.assertFalse(_is_global_ip_str('0.0.0.0'))

    def test_multicast_ipv4_rejected(self):
        self.assertFalse(_is_global_ip_str('224.0.0.1'))

    def test_reserved_ipv4_rejected(self):
        self.assertFalse(_is_global_ip_str('240.0.0.1'))

    def test_loopback_ipv6_rejected(self):
        self.assertFalse(_is_global_ip_str('::1'))

    def test_unspecified_ipv6_rejected(self):
        self.assertFalse(_is_global_ip_str('::'))

    def test_link_local_ipv6_rejected(self):
        self.assertFalse(_is_global_ip_str('fe80::1'))

    def test_unique_local_ipv6_rejected(self):
        self.assertFalse(_is_global_ip_str('fc00::1'))
        self.assertFalse(_is_global_ip_str('fd00::1'))

    def test_multicast_ipv6_rejected(self):
        self.assertFalse(_is_global_ip_str('ff02::1'))

    def test_ipv4_mapped_ipv6_private_rejected(self):
        self.assertFalse(_is_global_ip_str('::ffff:127.0.0.1'))
        self.assertFalse(_is_global_ip_str('::ffff:10.0.0.1'))

    def test_ipv4_mapped_ipv6_public_accepted(self):
        self.assertTrue(_is_global_ip_str('::ffff:8.8.8.8'))

    def test_6to4_rejected(self):
        self.assertFalse(_is_global_ip_str('2002::1'))

    def test_teredo_rejected(self):
        self.assertFalse(_is_global_ip_str('2001::1'))

    def test_invalid_string_rejected(self):
        self.assertFalse(_is_global_ip_str('not-an-ip'))
        self.assertFalse(_is_global_ip_str(''))

    def test_scope_id_stripped(self):
        # fe80::1%eth0 should be rejected (link-local)
        self.assertFalse(_is_global_ip_str('fe80::1%eth0'))

    def test_cgnat_shared_range_rejected(self):
        # 100.64.0.0/10 (RFC 6598 shared address space) is non-global:
        # is_global=False while every individual flag is False, so the
        # explicit flag checks alone used to let it through.
        for ip in ('100.64.0.0', '100.64.0.1', '100.127.255.254', '100.127.255.255'):
            with self.subTest(ip=ip):
                self.assertFalse(_is_global_ip_str(ip))

    def test_cgnat_boundaries_global_outside(self):
        # Immediately outside 100.64.0.0/10 the addresses are global and
        # must stay accepted (guard against over-broad rejection).
        self.assertTrue(_is_global_ip_str('100.63.255.255'))
        self.assertTrue(_is_global_ip_str('100.128.0.0'))

    def test_non_global_special_purpose_rejected(self):
        # Documentation and benchmarking ranges are non-global special-purpose.
        for ip in ('192.0.2.1', '198.51.100.1', '203.0.113.1', '198.18.0.1', '2001:db8::1'):
            with self.subTest(ip=ip):
                self.assertFalse(_is_global_ip_str(ip))

    def test_ipv4_mapped_ipv6_cgnat_rejected(self):
        self.assertFalse(_is_global_ip_str('::ffff:100.64.0.1'))
        self.assertFalse(_is_global_ip_str('::ffff:100.127.255.255'))


class IsSafePublicHttpUrlLiteralTests(SimpleTestCase):
    """Literal IP addresses in URLs — no DNS needed."""

    def test_public_ipv4_literal_accepted(self):
        self.assertTrue(is_safe_public_http_url('http://8.8.8.8/feed'))
        self.assertTrue(is_safe_public_http_url('https://1.1.1.1/api'))

    def test_public_ipv6_literal_accepted(self):
        self.assertTrue(is_safe_public_http_url('http://[2001:4860:4860::8888]/feed'))

    def test_localhost_rejected(self):
        for url in (
            'http://localhost/feed',
            'http://localhost./feed',
            'http://LOCALHOST/feed',
            'http://127.0.0.1/feed',
            'http://127.0.0.2/feed',
            'http://0.0.0.0/feed',
            'http://[::1]/feed',
            'http://[::]/feed',
        ):
            with self.subTest(url=url):
                self.assertFalse(is_safe_public_http_url(url))

    def test_private_ipv4_literal_rejected(self):
        for url in (
            'http://10.0.0.1/feed',
            'http://172.16.0.1/feed',
            'http://192.168.1.1/feed',
        ):
            with self.subTest(url=url):
                self.assertFalse(is_safe_public_http_url(url))

    def test_link_local_metadata_rejected(self):
        self.assertFalse(is_safe_public_http_url('http://169.254.169.254/latest/meta-data'))

    def test_cgnat_literal_rejected(self):
        # Shared/CGNAT 100.64.0.0/10 literals, including IPv4-mapped IPv6.
        for url in (
            'http://100.64.0.1/feed',
            'http://100.127.255.255/feed',
            'http://[::ffff:100.64.0.1]/feed',
        ):
            with self.subTest(url=url):
                self.assertFalse(is_safe_public_http_url(url))

    def test_private_ipv6_literal_rejected(self):
        for url in (
            'http://[fc00::1]/feed',
            'http://[fd00::1]/feed',
            'http://[fe80::1]/feed',
        ):
            with self.subTest(url=url):
                self.assertFalse(is_safe_public_http_url(url))

    def test_multicast_literal_rejected(self):
        self.assertFalse(is_safe_public_http_url('http://224.0.0.1/feed'))
        self.assertFalse(is_safe_public_http_url('http://[ff02::1]/feed'))

    def test_non_http_scheme_rejected(self):
        for url in (
            'ftp://example.com/feed',
            'file:///etc/passwd',
            'gopher://example.com/',
            'javascript:alert(1)',
        ):
            with self.subTest(url=url):
                self.assertFalse(is_safe_public_http_url(url))

    def test_no_hostname_rejected(self):
        self.assertFalse(is_safe_public_http_url('http:///path'))
        self.assertFalse(is_safe_public_http_url(''))
        self.assertFalse(is_safe_public_http_url(None))


class IsSafePublicHttpUrlDomainTests(SimpleTestCase):
    """Domain names — DNS resolution is mocked."""

    @patch('apps.decision.ssrf_guard.socket.getaddrinfo')
    def test_dns_error_rejects_url(self, mock_getaddrinfo):
        """DNS resolution failure must reject (fail closed), not pass."""
        mock_getaddrinfo.side_effect = socket.gaierror('Name or service not known')
        self.assertFalse(is_safe_public_http_url('https://nonexistent.example.com/feed'))

    @patch('apps.decision.ssrf_guard.socket.getaddrinfo')
    def test_all_public_records_accepted(self, mock_getaddrinfo):
        mock_getaddrinfo.return_value = _make_getaddrinfo_result('8.8.8.8', '1.1.1.1')
        self.assertTrue(is_safe_public_http_url('https://example.com/feed'))

    @patch('apps.decision.ssrf_guard.socket.getaddrinfo')
    def test_one_private_record_rejects(self, mock_getaddrinfo):
        """If ANY resolved A/AAAA record is private, reject the URL."""
        mock_getaddrinfo.return_value = _make_getaddrinfo_result('8.8.8.8', '10.0.0.1')
        self.assertFalse(is_safe_public_http_url('https://example.com/feed'))

    @patch('apps.decision.ssrf_guard.socket.getaddrinfo')
    def test_one_link_local_record_rejects(self, mock_getaddrinfo):
        mock_getaddrinfo.return_value = _make_getaddrinfo_result('8.8.8.8', '169.254.169.254')
        self.assertFalse(is_safe_public_http_url('https://example.com/feed'))

    @patch('apps.decision.ssrf_guard.socket.getaddrinfo')
    def test_ipv6_private_record_rejects(self, mock_getaddrinfo):
        mock_getaddrinfo.return_value = _make_getaddrinfo_result('2001:4860:4860::8888', 'fc00::1')
        self.assertFalse(is_safe_public_http_url('https://example.com/feed'))

    @patch('apps.decision.ssrf_guard.socket.getaddrinfo')
    def test_one_cgnat_record_rejects(self, mock_getaddrinfo):
        """If ANY resolved A record is in 100.64.0.0/10, reject the URL."""
        mock_getaddrinfo.return_value = _make_getaddrinfo_result('8.8.8.8', '100.64.0.1')
        self.assertFalse(is_safe_public_http_url('https://example.com/feed'))

    @patch('apps.decision.ssrf_guard.socket.getaddrinfo')
    def test_all_cgnat_records_reject(self, mock_getaddrinfo):
        mock_getaddrinfo.return_value = _make_getaddrinfo_result('100.64.0.0', '100.127.255.255')
        self.assertFalse(is_safe_public_http_url('https://example.com/feed'))

    @patch('apps.decision.ssrf_guard.socket.getaddrinfo')
    def test_public_ipv4_and_ipv6_records_accepted(self, mock_getaddrinfo):
        # Guard against over-correction: public records stay accepted.
        mock_getaddrinfo.return_value = _make_getaddrinfo_result(
            '8.8.8.8', '1.1.1.1', '2606:4700:4700::1111',
        )
        self.assertTrue(is_safe_public_http_url('https://example.com/feed'))

    @patch('apps.decision.ssrf_guard.socket.getaddrinfo')
    def test_empty_resolution_rejects(self, mock_getaddrinfo):
        mock_getaddrinfo.return_value = []
        self.assertFalse(is_safe_public_http_url('https://example.com/feed'))

    @patch('apps.decision.ssrf_guard.socket.getaddrinfo')
    def test_localhost_domain_rejected_without_dns(self, mock_getaddrinfo):
        """localhost variants are rejected before DNS is even called."""
        for host in ('localhost', 'localhost.', 'LOCALHOST'):
            with self.subTest(host=host):
                self.assertFalse(is_safe_public_http_url(f'http://{host}/feed'))
        mock_getaddrinfo.assert_not_called()

    @patch('apps.decision.ssrf_guard.socket.getaddrinfo')
    def test_alternative_ip_representation_rejected(self, mock_getaddrinfo):
        """Hex/octal/decimal IP forms either fail DNS or resolve to private."""
        # These are not valid per ipaddress; getaddrinfo may or may not resolve.
        # If it resolves to a private address, reject. If DNS fails, reject.
        mock_getaddrinfo.side_effect = socket.gaierror('not known')
        self.assertFalse(is_safe_public_http_url('http://0x7f000001/feed'))
        self.assertFalse(is_safe_public_http_url('http://2130706433/feed'))

    @patch('apps.decision.ssrf_guard.socket.getaddrinfo')
    def test_alternative_ip_resolving_to_private_rejected(self, mock_getaddrinfo):
        """If the resolver maps an alternative form to 127.0.0.1, reject."""
        mock_getaddrinfo.return_value = _make_getaddrinfo_result('127.0.0.1')
        self.assertFalse(is_safe_public_http_url('http://0x7f000001/feed'))


class NoRedirectOpenerTests(SimpleTestCase):
    def test_opener_refuses_redirect(self):
        """The no-redirect opener must not follow 3xx responses."""
        opener = build_no_redirect_opener()
        # Verify the opener has a HTTPRedirectHandler that returns None.
        handlers = opener.handlers
        redirect_handlers = [
            h for h in handlers
            if isinstance(h, urllib.request.HTTPRedirectHandler)
        ]
        self.assertTrue(redirect_handlers, 'Expected a HTTPRedirectHandler')
        handler = redirect_handlers[0]
        result = handler.redirect_request(
            urllib.request.Request('http://example.com/'),
            None, 302, 'Found', {}, 'http://169.254.169.254/latest',
        )
        self.assertIsNone(result, 'redirect_request must return None to refuse redirects')


class SourcesSyncRssSourceTests(SimpleTestCase):
    """Test that sync_rss_source uses fail-closed validation and no redirects."""

    @patch('apps.decision.sources._no_redirect_opener')
    @patch('apps.decision.sources.is_safe_public_http_url')
    def test_rejects_unsafe_url_before_open(self, mock_safe, mock_opener):
        from apps.decision.sources import KnowledgeSourcesService

        mock_safe.return_value = False
        with self.assertRaises(ValueError):
            KnowledgeSourcesService.sync_rss_source({'id': 'x', 'url': 'http://169.254.169.254/'})
        mock_opener.open.assert_not_called()

    @patch('apps.decision.sources._no_redirect_opener')
    @patch('apps.decision.sources.is_safe_public_http_url')
    def test_uses_no_redirect_opener(self, mock_safe, mock_opener):
        from apps.decision.sources import KnowledgeSourcesService

        mock_safe.return_value = True
        mock_resp = MagicMock()
        mock_resp.read.return_value = b'<rss><channel></channel></rss>'
        mock_opener.open.return_value.__enter__.return_value = mock_resp

        with patch('apps.decision.sources._news_dir') as mock_news_dir:
            import tempfile
            from pathlib import Path
            tmp = tempfile.mkdtemp()
            self.addCleanup(lambda: __import__('shutil').rmtree(tmp, True))
            mock_news_dir.return_value = Path(tmp)

            KnowledgeSourcesService.sync_rss_source({'id': 'x', 'name': 'Test', 'url': 'https://example.com/feed'})

        mock_opener.open.assert_called_once()
        # Verify the opener was used, not urllib.request.urlopen directly.
        call_args = mock_opener.open.call_args
        self.assertIsNotNone(call_args)

    @patch('apps.decision.sources.urllib.request.urlopen')
    @patch('apps.decision.sources.is_safe_public_http_url')
    def test_does_not_use_direct_urlopen(self, mock_safe, mock_urlopen):
        """sync_rss_source must NOT call urllib.request.urlopen directly."""
        from apps.decision.sources import KnowledgeSourcesService

        mock_safe.return_value = True
        with patch('apps.decision.sources._no_redirect_opener') as mock_opener:
            mock_resp = MagicMock()
            mock_resp.read.return_value = b'<rss><channel></channel></rss>'
            mock_opener.open.return_value.__enter__.return_value = mock_resp
            with patch('apps.decision.sources._news_dir') as mock_news_dir:
                import tempfile
                from pathlib import Path
                tmp = tempfile.mkdtemp()
                self.addCleanup(lambda: __import__('shutil').rmtree(tmp, True))
                mock_news_dir.return_value = Path(tmp)

                KnowledgeSourcesService.sync_rss_source({'id': 'x', 'name': 'Test', 'url': 'https://example.com/feed'})

        mock_urlopen.assert_not_called()


class ProviderProbeSsrfTests(SimpleTestCase):
    """Test that provider_probe validates base_url before making requests."""

    @patch('apps.decision.provider_probe.requests.get')
    @patch('apps.decision.provider_probe.is_safe_public_http_url')
    def test_quick_rejects_private_base_url(self, mock_safe, mock_get):
        from apps.decision.provider_probe import probe_quick

        mock_safe.return_value = False
        result = probe_quick({
            'kind': 'openai_compat',
            'base_url': 'http://169.254.169.254/latest',
            'api_key': 'test-key',
        })
        self.assertFalse(result['ok'])
        self.assertIn('base_url', result['detail'])
        mock_get.assert_not_called()

    @patch('apps.decision.provider_probe.requests.post')
    @patch('apps.decision.provider_probe.is_safe_public_http_url')
    def test_full_rejects_private_base_url(self, mock_safe, mock_post):
        from apps.decision.provider_probe import probe_full

        mock_safe.return_value = False
        result = probe_full({
            'kind': 'openai_compat',
            'base_url': 'http://192.168.1.1/api',
            'api_key': 'test-key',
            'default_model': 'm1',
        })
        self.assertFalse(result['ok'])
        self.assertIn('base_url', result['detail'])
        mock_post.assert_not_called()

    @patch('apps.decision.provider_probe.requests.get')
    @patch('apps.decision.provider_probe.is_safe_public_http_url')
    def test_quick_allows_public_base_url(self, mock_safe, mock_get):
        from apps.decision.provider_probe import probe_quick

        mock_safe.return_value = True
        mock_get.return_value.status_code = 200
        mock_get.return_value.json.return_value = {'data': [{'id': 'm1'}]}

        result = probe_quick({
            'kind': 'openai_compat',
            'base_url': 'https://api.example.com/v1',
            'api_key': 'test-key',
        })
        self.assertTrue(result['ok'])
        mock_get.assert_called_once()
        # Verify allow_redirects=False was passed.
        self.assertFalse(mock_get.call_args[1].get('allow_redirects', True))

    @patch('apps.decision.provider_probe.requests.post')
    @patch('apps.decision.provider_probe.is_safe_public_http_url')
    def test_full_allows_public_base_url(self, mock_safe, mock_post):
        from apps.decision.provider_probe import probe_full

        mock_safe.return_value = True
        mock_post.return_value.status_code = 200
        mock_post.return_value.json.return_value = {
            'choices': [{'message': {'content': 'ok'}}],
        }

        result = probe_full({
            'kind': 'openai_compat',
            'base_url': 'https://api.example.com/v1',
            'api_key': 'test-key',
            'default_model': 'm1',
        })
        self.assertTrue(result['ok'])
        mock_post.assert_called_once()
        # Verify allow_redirects=False was passed.
        self.assertFalse(mock_post.call_args[1].get('allow_redirects', True))

    @patch('apps.decision.provider_probe.requests.get')
    @patch('apps.decision.provider_probe.is_safe_public_http_url')
    def test_quick_rejects_localhost_base_url(self, mock_safe, mock_get):
        from apps.decision.provider_probe import probe_quick

        # Even if the validation function is mocked to return True, the
        # preflight should still catch obvious localhost cases via the
        # real validation. Here we test the integration: mock returns False
        # for localhost (simulating real behavior).
        mock_safe.return_value = False
        result = probe_quick({
            'kind': 'openai_compat',
            'base_url': 'http://localhost:8080/v1',
            'api_key': 'test-key',
        })
        self.assertFalse(result['ok'])
        mock_get.assert_not_called()

    @patch('apps.decision.provider_probe.requests.get')
    def test_quick_default_base_url_validated(self, mock_get):
        """When no base_url is given (empty spec), the default OpenAI URL is used.

        The default URL must pass validation. We mock the validator to return
        True for the default public URL.
        """
        from apps.decision.provider_probe import probe_quick

        with patch('apps.decision.provider_probe.is_safe_public_http_url') as mock_safe:
            mock_safe.return_value = True
            mock_get.return_value.status_code = 200
            mock_get.return_value.json.return_value = {'data': []}

            result = probe_quick({})
            self.assertTrue(result['ok'])
            mock_get.assert_called_once()
            called_url = mock_get.call_args[0][0]
            self.assertIn('api.openai.com', called_url)

    @patch('apps.decision.provider_probe.requests.get')
    def test_quick_key_without_base_url_still_rejected(self, mock_get):
        """Existing fail-closed control: key without base_url must not leak."""
        from apps.decision.provider_probe import probe_quick

        result = probe_quick({'kind': 'openai_compat', 'api_key': 'secret', 'base_url': ''})
        self.assertFalse(result['ok'])
        self.assertEqual(result['detail'], 'Не задан base_url.')
        mock_get.assert_not_called()


class RedirectToPrivateNotFollowedTests(SimpleTestCase):
    """Verify that a redirect to a private address is never followed."""

    def test_no_redirect_handler_returns_none(self):
        """The redirect handler must return None for any redirect target."""
        opener = build_no_redirect_opener()
        handler = next(
            h for h in opener.handlers
            if isinstance(h, urllib.request.HTTPRedirectHandler)
        )
        for target in (
            'http://169.254.169.254/latest/meta-data',
            'http://192.168.1.1/admin',
            'http://10.0.0.1/internal',
            'http://127.0.0.1:8080/',
            'http://[::1]/',
            'http://localhost/',
        ):
            with self.subTest(target=target):
                result = handler.redirect_request(
                    urllib.request.Request('http://example.com/'),
                    None, 302, 'Found', {}, target,
                )
                self.assertIsNone(result)

    @patch('apps.decision.provider_probe.requests.get')
    @patch('apps.decision.provider_probe.is_safe_public_http_url')
    def test_requests_get_has_allow_redirects_false(self, mock_safe, mock_get):
        """requests.get must be called with allow_redirects=False."""
        from apps.decision.provider_probe import probe_quick

        mock_safe.return_value = True
        mock_get.return_value.status_code = 200
        mock_get.return_value.json.return_value = {'data': []}

        probe_quick({'kind': 'openai_compat', 'base_url': 'https://example.com/v1'})

        self.assertIn('allow_redirects', mock_get.call_args[1])
        self.assertFalse(mock_get.call_args[1]['allow_redirects'])

    @patch('apps.decision.provider_probe.requests.post')
    @patch('apps.decision.provider_probe.is_safe_public_http_url')
    def test_requests_post_has_allow_redirects_false(self, mock_safe, mock_post):
        """requests.post must be called with allow_redirects=False."""
        from apps.decision.provider_probe import probe_full

        mock_safe.return_value = True
        mock_post.return_value.status_code = 200
        mock_post.return_value.json.return_value = {'choices': [{'message': {'content': 'ok'}}]}

        probe_full({'kind': 'openai_compat', 'base_url': 'https://example.com/v1', 'default_model': 'm'})

        self.assertIn('allow_redirects', mock_post.call_args[1])
        self.assertFalse(mock_post.call_args[1]['allow_redirects'])
