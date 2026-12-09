# SPDX-License-Identifier: MIT
"""The dashboard side of the tick loop: the view contract, the page and the serve wiring.

The loop itself is covered by ``tests/test_watchdog.py``. This file fixes only the parts the
dashboard owns: the ``watchdog`` block in the trigger snapshot, the banner the page draws, and
the fact that ``serve`` starts and stops the loop instead of leaving schedules inert.
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import routeDashboard as dash  # noqa: E402
import watchdog  # noqa: E402

WATCHDOG_KEYS = ("running", "interval_seconds", "started_at", "last_tick_at", "next_tick_at",
                 "ticks", "fired", "queued", "executed", "refused", "last_error", "last_codes")


class FakeThread:
    """A thread that never runs, so a serve test cannot start a real background loop."""

    def __init__(self, *args, **kwargs):
        self.target, self.args, self.kwargs = kwargs.get("target"), args, kwargs

    def start(self):
        return None


class FakeServer:
    server_address = ("127.0.0.1", 0)

    def __init__(self, error=None):
        self.error = error
        self.closed = False

    def serve_forever(self, poll_interval=0.5):
        raise self.error or KeyboardInterrupt

    def server_close(self):
        self.closed = True


class TriggerViewWatchdogTest(unittest.TestCase):
    def test_the_trigger_snapshot_carries_the_loop_state(self):
        view = dash.trigger_view()
        self.assertIn("watchdog", view)
        state = view["watchdog"]
        for key in WATCHDOG_KEYS:
            with self.subTest(key=key):
                self.assertIn(key, state)
        self.assertFalse(state["running"])

    def test_the_page_shows_the_loop_instead_of_only_the_next_slot(self):
        page = dash.TRIGGERS_PAGE
        self.assertIn('id="trigger-watchdog"', page)
        self.assertIn('id="trigger-watchdog-pill"', page)
        self.assertIn("renderWatchdog", page)
        # A dead loop has to be visible: "nothing due" and "nothing ticking" look alike.
        self.assertIn("자동 틱", page)


class ServeWatchdogTest(unittest.TestCase):
    def serve(self, *, seconds, server=None, start_side_effect=None):
        server = server or FakeServer()
        with mock.patch.object(dash, "_stop_previous"), \
                mock.patch.object(dash, "DashboardServer", return_value=server), \
                mock.patch.object(dash, "_write_pid_record", return_value={"pid": 1}), \
                mock.patch.object(dash, "_remove_pid_record") as remove, \
                mock.patch.object(dash.threading, "Thread", FakeThread), \
                mock.patch.object(dash.watchdog, "start",
                                  side_effect=start_side_effect) as start, \
                mock.patch.object(dash.watchdog, "stop") as stop, \
                mock.patch("builtins.print"):
            dash.serve(watchdog_seconds=seconds)
        return start, stop, remove, server

    def test_serve_starts_the_loop_at_the_requested_interval(self):
        start, stop, _remove, server = self.serve(seconds=30)
        start.assert_called_once_with(interval_seconds=30)
        stop.assert_called_once()
        self.assertTrue(server.closed)

    def test_a_zero_interval_leaves_the_loop_off(self):
        start, stop, _remove, _server = self.serve(seconds=0)
        start.assert_not_called()
        stop.assert_called_once()

    def test_the_default_serve_call_starts_nothing(self):
        # An embedding caller (a test, a supervisor) must not acquire a background loop just
        # by calling serve: the loop is started when main asks for an interval.
        with mock.patch.object(dash, "_stop_previous"), \
                mock.patch.object(dash, "DashboardServer", return_value=FakeServer()), \
                mock.patch.object(dash, "_write_pid_record", return_value={"pid": 1}), \
                mock.patch.object(dash, "_remove_pid_record"), \
                mock.patch.object(dash.threading, "Thread", FakeThread), \
                mock.patch.object(dash.watchdog, "start") as start, \
                mock.patch.object(dash.watchdog, "stop"), \
                mock.patch("builtins.print"):
            dash.serve()
        start.assert_not_called()

    def test_main_asks_for_the_default_interval(self):
        with mock.patch.object(dash, "serve") as serve:
            dash.main([])
        self.assertEqual(watchdog.DEFAULT_INTERVAL_SECONDS,
                         serve.call_args.kwargs["watchdog_seconds"])

    def test_a_mocked_thread_does_not_poison_the_next_start(self):
        # Regression: `main()` under `mock.patch.object(dash.threading, "Thread")` - which
        # several lifecycle tests do - hands the loop a mock whose `is_alive()` is always
        # true. A stop that kept that registration behind left every later `start` in the
        # same process answering `already_failed`.
        with mock.patch.object(dash, "_stop_previous"), \
                mock.patch.object(dash.DashboardServer, "serve_forever", side_effect=KeyboardInterrupt), \
                mock.patch.object(dash, "_write_pid_record", return_value={"pid": 1}), \
                mock.patch.object(dash, "_remove_pid_record"), \
                mock.patch.object(dash.threading, "Thread"), \
                mock.patch("builtins.print"):
            dash.main(["--port", "0"])
        self.assertFalse(watchdog.running(), "a stopped loop must not stay registered")
        spawned = []

        class FakeSpawn:
            def __init__(self, *args, **kwargs):
                spawned.append(self)

            def start(self):
                return None

            def join(self, timeout=None):
                return None

            def is_alive(self):
                return False

        watchdog.start(interval_seconds=60, spawn=FakeSpawn)
        self.assertEqual(1, len(spawned), "the next start has to be accepted")
        watchdog.stop()

    def test_a_bad_interval_does_not_take_the_dashboard_down(self):
        start, stop, _remove, server = self.serve(
            seconds=10, start_side_effect=watchdog.WatchdogError("interval_invalid"))
        start.assert_called_once()
        stop.assert_called_once()
        self.assertTrue(server.closed, "the dashboard still has to serve and shut down")

    def test_a_failing_stop_does_not_skip_the_shutdown(self):
        server = FakeServer()
        with mock.patch.object(dash, "_stop_previous"), \
                mock.patch.object(dash, "DashboardServer", return_value=server), \
                mock.patch.object(dash, "_write_pid_record", return_value={"pid": 1}), \
                mock.patch.object(dash, "_remove_pid_record") as remove, \
                mock.patch.object(dash.threading, "Thread", FakeThread), \
                mock.patch.object(dash.watchdog, "start"), \
                mock.patch.object(dash.watchdog, "stop",
                                  side_effect=watchdog.WatchdogError("stop_timeout")), \
                mock.patch("builtins.print"):
            dash.serve(watchdog_seconds=30)
        self.assertTrue(server.closed)
        remove.assert_called_once()


if __name__ == "__main__":
    unittest.main()
