import threading
from unittest.mock import patch
from django.test import SimpleTestCase
from . import history_cycle


class HistoryTimerTests(SimpleTestCase):
    def tearDown(self):
        history_cycle.stop_history_timer()

    def test_single_worker_stops_during_long_wait_and_restarts(self):
        called = threading.Event()
        def clean():
            called.set()
            return 3600
        with patch.object(history_cycle, 'clean_if_due', side_effect=clean) as cleanup:
            history_cycle.start_history_timer()
            self.assertTrue(called.wait(2))
            first = history_cycle._timer_thread
            history_cycle.start_history_timer()
            self.assertIs(history_cycle._timer_thread, first)
            history_cycle.stop_history_timer()
            self.assertFalse(first.is_alive())
            self.assertEqual(cleanup.call_count, 1)
            called.clear()
            history_cycle.start_history_timer()
            self.assertTrue(called.wait(2))
            self.assertIsNot(history_cycle._timer_thread, first)
            history_cycle.stop_history_timer()
