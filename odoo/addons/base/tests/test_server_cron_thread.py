from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import psycopg2

from odoo.service import server
from odoo.tests.common import BaseCase, tagged


class StopLoop(BaseException):
    """Ends ``cron_thread``'s endless loop; not an ``Exception`` on purpose, so
    that it is not swallowed by the code under test."""


@tagged("standard", "at_install")
class TestThreadedServerCronThread(BaseCase):
    """``ThreadedServer.cron_thread`` must survive the loss of its connection
    to the database, otherwise the thread dies silently and no cron runs until
    the process is restarted."""

    NUMBER = 2

    def _run_cron_thread(self, db_connect_side_effect):
        sleeps = []
        fake_time = SimpleNamespace(sleep=sleeps.append, monotonic=lambda: 0.0)
        fake_select = SimpleNamespace(select=lambda *args: ([], [], []))
        db_connect = MagicMock(side_effect=db_connect_side_effect)
        with (
            patch.object(server, "time", fake_time),
            patch.object(server, "select", fake_select),
            patch("odoo.sql_db.db_connect", db_connect),
            self.assertLogs("odoo.service.server", "WARNING") as logs,
            self.assertRaises(StopLoop),
        ):
            # self is not used by cron_thread
            server.ThreadedServer.cron_thread(None, self.NUMBER)
        self.assertTrue(
            all("lost its connection to the database" in message for message in logs.output),
            "the failure must be logged, and nothing else",
        )
        return db_connect, sleeps

    def _listening_cursor(self, poll_side_effect=None):
        cr = MagicMock()
        cr.fetchone.return_value = [False]  # pg_is_in_recovery()
        cr._cnx.poll.side_effect = poll_side_effect
        return MagicMock(**{"cursor.return_value": cr}), cr

    def test_poll_failure_reconnects(self):
        """The incident: the server closes the LISTEN connection (restart or
        failover), ``poll()`` raises and the thread used to die."""
        broken_conn, broken_cr = self._listening_cursor(psycopg2.OperationalError("SSL connection has been closed unexpectedly"))
        # the second connection attempt ends the test
        db_connect, sleeps = self._run_cron_thread([broken_conn, StopLoop()])

        self.assertEqual(db_connect.call_count, 2, "the thread must reconnect after the failure")
        self.assertIn(server.SLEEP_INTERVAL + self.NUMBER, sleeps, "the thread must wait before reconnecting")
        broken_cr._cnx.close.assert_called_once()  # the LISTENing connection is never reused

    def test_reconnection_failure_retries(self):
        """The database is still down when the thread tries to reconnect."""
        db_connect, sleeps = self._run_cron_thread(
            [
                psycopg2.OperationalError("connection refused"),
                psycopg2.OperationalError("connection refused"),
                StopLoop(),
            ]
        )

        self.assertEqual(db_connect.call_count, 3, "the thread must keep retrying while the database is down")
        self.assertEqual(sleeps.count(server.SLEEP_INTERVAL + self.NUMBER), 2)

    def test_recovery_listens_again(self):
        """After the reconnection the thread polls again with the new connection."""
        broken_conn, _broken_cr = self._listening_cursor(psycopg2.InterfaceError("connection already closed"))
        healthy_conn, healthy_cr = self._listening_cursor(StopLoop())  # first poll() of the new connection
        db_connect, _sleeps = self._run_cron_thread([broken_conn, healthy_conn])

        self.assertEqual(db_connect.call_count, 2)
        healthy_cr.execute.assert_any_call("LISTEN cron_trigger")
        healthy_cr._cnx.poll.assert_called_once()
