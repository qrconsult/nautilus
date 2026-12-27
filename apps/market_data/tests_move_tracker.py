from datetime import datetime, timezone
import os
from unittest.mock import patch

from django.test import TestCase

from apps.exchanges.models import ExchangeAccount


class MoveTrackerTests(TestCase):
    def setUp(self):
        self.account = ExchangeAccount.objects.create(pk=1, name='Test', exchange_id='bybit')
        self.t = 1797960000

    def tick(self, minute, bid=99, alert=False, size=200, missing=False):
        from .move_tracker import record
        ts = self.t + minute * 60
        quote = dict(bid=bid, ask=bid+1, bid_usd=size, ask_usd=size, turnover=300000, oi=10)
        alerts = [dict(symbol='A', stage='early', reason='test', depth_usd=1000)] if alert else []
        quotes = {'B': dict(quote, bid=99, ask=100)}
        if not missing:
            quotes['A'] = quote
        record(self.account, dict(ts=ts, quotes=quotes, alerts=alerts, checked=1, errors=0),
               datetime.fromtimestamp(ts, timezone.utc))

    def test_finished_events_are_never_purged(self):
        from .models import MoveEvent
        old = MoveEvent.objects.create(
            account=self.account, symbol='OLD/USDT:USDT',
            alerted_at=datetime.fromtimestamp(self.t - 100 * 86400, timezone.utc),
            stage='early', observation={'status': 'thin'}, finished=True,
        )
        self.tick(0)
        self.assertTrue(MoveEvent.objects.filter(pk=old.pk).exists())

    def test_first_alert_is_not_entry_and_repeated_alert_does_not_reset(self):
        from .models import MoveEvent
        self.tick(0, 97, True)
        self.tick(1, 99, True)
        self.tick(2, 105)
        event = MoveEvent.objects.get()
        self.assertEqual(event.observation['entry'], 100)
        self.assertEqual(event.observation['hit_seconds'], 120)
        self.assertEqual(event.control_symbol, 'B')
        for m in range(3, 32):
            self.tick(m)
        event.refresh_from_db()
        self.assertEqual(event.observation['status'], 'hit')
        self.assertEqual(event.control['status'], 'miss')

    def test_missing_quotes_and_late_spike_do_not_count(self):
        from .models import MoveEvent
        self.tick(0, alert=True)
        self.tick(1)
        self.tick(2, missing=True)
        self.tick(31, 120)
        self.assertEqual(MoveEvent.objects.get().observation['status'], 'missing')

    def test_too_little_liquidity_for_entry_or_sale(self):
        from .models import MoveEvent
        self.tick(0, alert=True)
        self.tick(1, size=20)
        self.tick(2, 110)
        self.assertEqual(MoveEvent.objects.get().observation['status'], 'thin')

    def test_thin_exit_is_not_a_hit(self):
        from .models import MoveEvent
        self.tick(0, alert=True)
        self.tick(1)
        self.tick(2, 110, size=5)
        self.assertTrue(MoveEvent.objects.get().observation['thin_exit'])
        self.assertNotIn('hit_seconds', MoveEvent.objects.get().observation)

    def test_independent_jobs(self):
        from types import SimpleNamespace
        from .management.commands import run_scheduler as cmd
        fake_session = SimpleNamespace(
            value='cli_run_scheduler',
            verify_cycle=lambda: True,
            release=lambda: None,
            event_sink=None,
            handle=None,
        )
        fake_channel = SimpleNamespace(value='cli_run_scheduler')
        with patch.dict(os.environ, {}, clear=False), \
             patch.object(cmd, 'BlockingScheduler') as sched, \
             patch.object(cmd, 'run_full_cycle') as full, \
             patch.object(cmd.Command, '_open_guarded_session',
                          return_value=(fake_session, fake_channel)):
            os.environ.pop('NAUTILUS_SCHEDULER_SOURCE', None)
            os.environ.pop('NAUTILUS_SCHEDULER_CHANNEL', None)
            cmd.Command().handle(once=False)
            full.assert_not_called()
            jobs = {c.kwargs['id']: c.kwargs for c in sched.return_value.add_job.call_args_list}
            self.assertEqual(jobs['market_moves']['minutes'], 1)
            self.assertEqual(jobs['btc_eth_study']['minutes'], 5)
            self.assertEqual(jobs['market_data_collector']['minutes'], 5)
            self.assertTrue(all(j['max_instances'] == 1 for j in jobs.values()))

    def test_fractional_exact_five_percent(self):
        from .move_tracker import advance
        state = {'entry': .1, 'last': self.t + 60}
        advance(state, {'bid': .105, 'bid_usd': 110}, self.t + 120, self.t)
        self.assertEqual(state.get('hit_seconds'), 120)

    def test_in_app_schedule_has_the_same_two_independent_observers(self):
        from apps.market_data.management.commands import run_scheduler as cmd
        from unittest.mock import Mock
        scheduler = Mock()
        cmd.add_observers(scheduler)
        self.assertEqual({c.kwargs['id']: c.kwargs['minutes'] for c in scheduler.add_job.call_args_list},
                         {'market_moves': 1, 'btc_eth_study': 5})

    def test_old_thread_cannot_stop_replacement(self):
        from types import SimpleNamespace
        from apps.core.runtime_manager import RuntimeServiceManager as manager

        def fake_session():
            return SimpleNamespace(
                verify_cycle=lambda: True,
                release=lambda: None,
                event_sink=None,
                handle=None,
            )

        with patch.object(manager, 'external_scheduler_active', return_value=False), \
                patch.object(manager, '_state', {'scheduler': {'interval_min': 5, 'running': False}}), \
                patch.object(manager, '_stop_events', {}), patch.object(manager, '_threads', {}), \
                patch.object(manager, '_lease_sessions', {}), \
                patch.object(manager, '_manually_stopped', set()), \
                patch.object(manager, '_observers', None, create=True), \
                patch('apps.core.runtime_manager._open_runtime_lease_session',
                      side_effect=fake_session), \
                patch('apps.core.runtime_manager.threading.Thread') as thread, \
                patch('apscheduler.schedulers.background.BackgroundScheduler') as scheduler:
            manager.start_loop('scheduler')
            old_loop = thread.call_args.kwargs['target']
            manager.stop_loop('scheduler')
            manager.start_loop('scheduler')
            old_loop()
            self.assertTrue(manager.status()['scheduler']['running'])
            manager.start_loop('scheduler')
            self.assertEqual(scheduler.call_count, 2)
            manager.stop_loop('scheduler')

    def test_panel_owner_only_and_paired_result(self):
        from .move_tracker import panel
        self.tick(0, alert=True)
        for m in range(1, 31):
            self.tick(m, bid=105 if m==2 else 99)
        result = panel(self.account)
        self.assertEqual(result['groups'][0]['paired'], 1)
        self.assertEqual(result['groups'][0]['hits'], 1)
        self.assertEqual(result['groups'][0]['control_hits'], 0)
        other = ExchangeAccount.objects.create(name='Other', exchange_id='bybit')
        self.assertIsNone(panel(other))
