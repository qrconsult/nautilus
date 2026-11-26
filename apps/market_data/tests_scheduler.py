import os
from unittest.mock import patch

from django.core.management import call_command
from django.test import SimpleTestCase

from apps.market_data.tasks import scheduler_source


class SchedulerTasksTests(SimpleTestCase):
    def test_scheduler_source_from_environment(self):
        with patch.dict(os.environ, {'NAUTILUS_SCHEDULER_SOURCE': 'docker'}):
            self.assertEqual(scheduler_source(), 'docker')
        with patch.dict(os.environ, {'NAUTILUS_SCHEDULER_SOURCE': ''}):
            self.assertEqual(scheduler_source(), 'in_app')

    def test_scheduler_calls_funding_and_rss(self):
        with patch('apps.market_data.management.commands.run_scheduler.run_market_data_scheduler', return_value=0), \
             patch('apps.market_data.management.commands.run_scheduler.backfill_funding') as funding, \
             patch('apps.market_data.management.commands.run_scheduler.sync_rss') as rss:
            call_command('run_scheduler', once=True, verbosity=0)
        funding.assert_called_once()
        rss.assert_called_once()
