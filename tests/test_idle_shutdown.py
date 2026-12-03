import time
import unittest
from unittest.mock import patch

from paladin_controller.app import DeviceSession
from paladin_controller.idle_shutdown import ClosedShutterTimer
from paladin_controller.protocol import parse_response
from paladin_controller.simulator import SimulatorTransport


class Clock:
    value = 0.0

    def __call__(self):
        return self.value


class TimerTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.timer = ClosedShutterTimer(clock=self.clock)

    def sample(self, on=True, shutter="closed"):
        self.timer.observe_laser(on)
        self.timer.observe_shutter(shutter)

    def arm(self, until=895):
        for now in range(0, until + 1, 5):
            self.clock.value = now
            self.sample()

    def test_exact_fifteen_minute_boundary_and_one_attempt(self):
        self.arm()
        self.clock.value = 899.999
        self.sample()
        self.assertIsNone(self.timer.claim())
        self.clock.value = 900
        self.sample()
        ticket = self.timer.claim()
        self.assertIsNotNone(ticket)
        self.assertTrue(self.timer.can_shutdown(ticket))
        self.assertIsNone(self.timer.claim())

    def test_open_unknown_and_off_each_require_a_new_full_interval(self):
        for on, shutter in ((True, "open"), (True, "unknown"), (False, "closed"), (None, "closed")):
            with self.subTest(on=on, shutter=shutter):
                self.setUp()
                self.arm()
                self.sample(on, shutter)
                self.clock.value = 900
                self.sample()
                self.assertIsNone(self.timer.claim())

    def test_unobserved_time_does_not_count(self):
        self.arm()
        self.clock.value = 910
        self.sample()
        self.assertIsNone(self.timer.claim())
        self.assertIn("15:00", self.timer.description())

    def test_both_shutter_and_laser_readings_must_stay_fresh(self):
        for missing in ("laser", "shutter"):
            with self.subTest(missing=missing):
                self.setUp()
                self.sample()
                for now in range(5, 905, 5):
                    self.clock.value = now
                    if missing == "laser":
                        self.timer.observe_shutter("closed")
                    else:
                        self.timer.observe_laser(True)
                self.assertIsNone(self.timer.claim())

    def test_disable_reenable_and_disconnect_cancel_ticket(self):
        for cancel in (lambda: self.timer.set_enabled(False), self.timer.reset):
            self.timer.reset()
            self.clock.value = 0
            self.timer.set_enabled(True)
            self.arm(900)
            ticket = self.timer.claim()
            self.assertIsNotNone(ticket)
            cancel()
            self.assertFalse(self.timer.can_shutdown(ticket))

    def test_laser_off_or_disabled_never_starts_timer(self):
        self.timer.set_enabled(False)
        self.arm(900)
        self.assertIsNone(self.timer.claim())
        self.timer.set_enabled(True)
        self.sample(False)
        self.assertNotIn("Laser off in", self.timer.description())

    def test_clock_is_monotonic_and_not_wall_time(self):
        with patch("time.time", side_effect=AssertionError("wall clock used")):
            self.arm(900)
            self.assertIsNotNone(self.timer.claim())


class RecordingSimulator(SimulatorTransport):
    def __init__(self):
        super().__init__(delay=0)
        self.commands = []
        self.replies = {}

    def send(self, command):
        self.commands.append(command)
        self._last_write = -1e10
        if command in self.replies:
            return self.replies[command]()
        return super().send(command)


class AutomaticShutdownTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.transport = RecordingSimulator()
        self.session = DeviceSession()
        self.session.idle_shutdown = ClosedShutterTimer(clock=self.clock)
        with patch("paladin_controller.app.SimulatorTransport", return_value=self.transport):
            self.run_command(lambda cb: self.session.connect("SIMULATOR", 9600, cb))
        self.transport.laser_on = 1
        self.transport.status = 8
        self.transport.commands.clear()

    def tearDown(self):
        self.session.shutdown()

    def run_command(self, submit):
        results = []
        submit(lambda result, error: results.append((result, error)))
        deadline = time.monotonic() + 2
        while not results and time.monotonic() < deadline:
            self.session.drain_callbacks()
            time.sleep(.001)
        self.assertTrue(results, "Worker did not finish")
        self.assertIsNone(results[0][1])
        return results[0][0]

    def arm(self):
        for now in range(0, 900, 5):
            self.clock.value = now
            self.session.idle_shutdown.observe_laser(True)
            self.session.idle_shutdown.observe_shutter("closed")
        self.clock.value = 900

    def test_shutdown_verifies_then_closes_then_turns_off_and_confirms(self):
        self.arm()
        self.run_command(lambda cb: self.session.send("?S", cb))
        self.assertEqual(self.transport.commands, ["?S", "?L", "?S", "S=0", "L=0", "?L"])
        self.assertEqual(self.transport.laser_on, 0)
        self.assertEqual(self.session.automation_events.get_nowait()[0], "AUTO OFF")

    def test_shutter_opens_during_final_check_prevents_shutdown(self):
        self.arm()
        replies = iter(("0:0;", "1:0;"))
        self.transport.replies["?S"] = lambda: parse_response(next(replies), "?S")
        self.run_command(lambda cb: self.session.send("?S", cb))
        self.assertNotIn("L=0", self.transport.commands)
        self.assertNotIn("S=0", self.transport.commands)

    def test_final_query_timeout_prevents_shutdown_and_is_not_replayed(self):
        self.arm()

        def failed():
            raise TimeoutError("simulated read timeout")

        self.transport.replies["?L"] = failed
        self.run_command(lambda cb: self.session.send("?S", cb))
        self.run_command(lambda cb: self.session.send("?S", cb))
        self.assertEqual(self.transport.commands.count("?L"), 1)
        self.assertNotIn("L=0", self.transport.commands)
        self.assertEqual(self.session.automation_events.get_nowait()[0], "AUTO OFF ERROR")

    def test_rejected_close_does_not_send_laser_off_or_retry(self):
        self.arm()
        self.transport.replies["S=0"] = lambda: parse_response("0:160;", "S=0")
        self.run_command(lambda cb: self.session.send("?S", cb))
        self.run_command(lambda cb: self.session.send("?S", cb))
        self.assertEqual(self.transport.commands.count("S=0"), 1)
        self.assertNotIn("L=0", self.transport.commands)

    def test_rejected_laser_off_is_attempted_only_once(self):
        self.arm()
        self.transport.replies["L=0"] = lambda: parse_response("1:120;", "L=0")
        self.run_command(lambda cb: self.session.send("?S", cb))
        self.run_command(lambda cb: self.session.send("?S", cb))
        self.assertEqual(self.transport.commands.count("L=0"), 1)
        self.assertEqual(self.session.automation_events.get_nowait()[0], "AUTO OFF ERROR")

    def test_unchecking_during_final_verification_cancels_shutdown(self):
        self.arm()

        def cancel():
            self.session.idle_shutdown.set_enabled(False)
            return parse_response("1:0;", "?L")

        self.transport.replies["?L"] = cancel
        self.run_command(lambda cb: self.session.send("?S", cb))
        self.assertNotIn("S=0", self.transport.commands)
        self.assertNotIn("L=0", self.transport.commands)

    def test_missing_or_faulted_shutter_reply_never_triggers_shutdown(self):
        self.arm()
        self.transport.replies["?S"] = lambda: parse_response("0:160;", "?S")
        self.run_command(lambda cb: self.session.send("?S", cb))
        self.assertEqual(self.transport.commands, ["?S"])

    def test_user_write_cancels_timer_before_it_can_fire(self):
        self.arm()
        self.run_command(lambda cb: self.session.send("S=1", cb))
        self.run_command(lambda cb: self.session.send("?S", cb))
        self.assertNotIn("L=0", self.transport.commands)

    def test_disabled_option_prevents_shutdown(self):
        self.arm()
        self.session.idle_shutdown.set_enabled(False)
        self.run_command(lambda cb: self.session.send("?S", cb))
        self.assertEqual(self.transport.commands, ["?S"])

    def test_simulator_to_new_connection_discards_old_timer(self):
        self.arm()
        self.run_command(lambda cb: self.session.disconnect(cb))
        self.assertIsNone(self.session.idle_shutdown.claim())
        self.assertNotIn("L=0", self.transport.commands)


if __name__ == "__main__":
    unittest.main()
