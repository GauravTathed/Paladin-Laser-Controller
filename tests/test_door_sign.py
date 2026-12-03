from queue import Queue
from threading import Event, Thread
import time
import unittest
from unittest.mock import MagicMock, patch

import paramiko

from paladin_controller.door_sign import DoorSession, DoorSign, PiHostKeyMismatch


class StopAfterWaits:
    def __init__(self, count):
        self.count = count
        self.waits = []
        self.stopped = False

    def is_set(self):
        return self.stopped

    def wait(self, seconds):
        self.waits.append(seconds)
        self.stopped = len(self.waits) >= self.count
        return self.stopped


def client_with_error(error=None):
    client = MagicMock()
    client.__enter__.return_value = client
    if error:
        client.connect.side_effect = error
    client.get_transport.return_value.is_active.return_value = True
    return client


class DoorReconnectTests(unittest.TestCase):
    def test_transient_failure_retries_with_bounded_backoff(self):
        session, events = DoorSession(), Queue()
        session.stop = StopAfterWaits(7)
        with patch("paladin_controller.door_sign.paramiko.SSHClient", return_value=client_with_error(TimeoutError("offline"))):
            session.run("pi", 22, "user", "password", events)
        self.assertEqual(session.stop.waits, [2, 4, 8, 16, 30, 30, 30])
        self.assertTrue(all(events.get_nowait()[1] == "reconnecting" for _ in range(7)))

    def test_reconnect_resumes_current_shutter_feed_with_same_credentials(self):
        session, events = DoorSession(), Queue()
        session.stop = StopAfterWaits(9)
        offline, online = client_with_error(TimeoutError()), client_with_error()
        session.pending.put((time.monotonic(), "closed"))
        sent = []

        def send(_client, message, **_kwargs):
            sent.append(message)
            if message == "closed":
                session.stop.stopped = True

        with patch("paladin_controller.door_sign.paramiko.SSHClient", side_effect=[offline, online]), patch.object(session, "send", side_effect=send):
            session.run("pi", 22, "user", "password", events)
        self.assertEqual(sent, ["probe", "closed"])
        self.assertEqual(session.stop.waits, [2])
        self.assertEqual(online.connect.call_args.kwargs["password"], "password")
        self.assertEqual([events.get_nowait()[1], events.get_nowait()[1]], ["reconnecting", "connected"])

    def test_timeout_on_established_connection_reconnects_and_resumes_live_feed(self):
        session, events = DoorSession(), Queue()
        session.stop = StopAfterWaits(9)
        session.pending.put((time.monotonic(), "closed"))
        sent = []

        def send(_client, message, **_kwargs):
            sent.append(message)
            if message == "closed":
                session.pending.put((time.monotonic(), "open"))
                raise TimeoutError("established SSH channel timed out")
            if message == "open":
                session.stop.stopped = True

        with patch("paladin_controller.door_sign.paramiko.SSHClient", side_effect=[client_with_error(), client_with_error()]), patch.object(session, "send", side_effect=send):
            session.run("pi", 22, "user", "password", events)
        self.assertEqual(sent, ["probe", "closed", "probe", "open"])
        self.assertEqual(session.stop.waits, [2])
        self.assertEqual([events.get_nowait()[1] for _ in range(3)], ["connected", "reconnecting", "connected"])

    def test_authentication_or_host_key_errors_require_operator_correction(self):
        for error in (paramiko.AuthenticationException("bad login"), PiHostKeyMismatch("changed key")):
            with self.subTest(error=error):
                session, events = DoorSession(), Queue()
                session.stop = StopAfterWaits(1)
                with patch("paladin_controller.door_sign.paramiko.SSHClient", return_value=client_with_error(error)):
                    session.run("pi", 22, "user", "password", events)
                self.assertEqual(session.stop.waits, [])
                self.assertEqual(events.get_nowait()[1], "closed")

    def test_explicit_disconnect_interrupts_retry_wait(self):
        door = DoorSign()
        with patch("paladin_controller.door_sign.paramiko.SSHClient", return_value=client_with_error(TimeoutError())), patch("paladin_controller.door_sign.RETRY_INITIAL", 60):
            door.connect("pi", 22, "user", "password")
            session = door.session
            event = door.events.get(timeout=2)
            self.assertEqual(event[1], "reconnecting")
            door.disconnect()
            self.assertTrue(session.stop.is_set())
            self.assertIsNone(door.session)

    def test_no_reconnection_after_explicit_stop(self):
        session = DoorSession()
        session.stop.set()
        with patch("paladin_controller.door_sign.paramiko.SSHClient") as factory:
            session.run("pi", 22, "user", "password", Queue())
        factory.assert_not_called()

    def test_old_queued_reading_becomes_unknown_instead_of_replaying_closed(self):
        for message, expected in (("closed", "unknown"), ("sim-closed", "sim-unknown")):
            client = MagicMock()
            stdin, stdout, stderr = MagicMock(), MagicMock(), MagicMock()
            stdout.readline.return_value = "OK\n"
            client.exec_command.return_value = stdin, stdout, stderr
            DoorSession().send(client, message, sampled_at=time.monotonic() - 30)
            stdin.write.assert_called_once_with(expected + "\n")


if __name__ == "__main__":
    unittest.main()
