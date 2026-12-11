import logging
import runpy
import sqlite3
import sys
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

SCRIPT = Path(__file__).resolve().parents[1] / "NotiMail.py"


class NotiMailTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.load_notimail()
        self.app["database_location"] = str(self.directory / "mail.db")
        self.addCleanup(self.app["shutdown_sock_r"].close)
        self.addCleanup(self.app["shutdown_sock_w"].close)

    def load_notimail(self):
        self.config_path = self.directory / "config.ini"
        self.config_text = (
            f"[GENERAL]\nLogFileLocation = {self.directory / 'notimail.log'}\n"
            "[EMAIL:demo]\nHost = mail.example.org\nEmailUser = demo\n"
            "EmailPass = password\nFolders = INBOX, Archive\n"
            "[NTFY]\nUrl1 = https://example.org/topic\n"
        )
        self.config_path.write_text(self.config_text)
        self.requests = Mock()
        logger = logging.getLogger()
        previous_handlers = list(logger.handlers)
        previous_level = logger.level
        previous_disabled = logging.root.manager.disable
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, previous_disabled)
        with patch.object(sys, "argv", [str(SCRIPT), "-c", str(self.config_path)]), patch.dict(
            sys.modules, requests=self.requests, apprise=None, flask=None, prometheus_client=None
        ):
            module = runpy.run_path(str(SCRIPT))
        for handler in logger.handlers[:]:
            if handler not in previous_handlers:
                logger.removeHandler(handler)
                handler.close()
        logger.setLevel(previous_level)
        self.app = module["test_config"].__globals__

    def test_partial_delivery_survives_restart_and_read_message(self):
        success = Mock()
        failure = Mock()
        success.send_notification.return_value = True
        failure.send_notification.side_effect = [False, True]
        mail = Mock()
        mail.uid.side_effect = [
            ("OK", [b"42"]),
            ("OK", [(b"header", b"From: sender@example.org\r\nSubject: Test\r\n\r\n")]),
            ("OK", [b""]),
        ]
        notifier = self.app["Notifier"]({"one": success, "two": failure})
        processor = self.app["EmailProcessor"]
        with patch.object(self.app["time"], "time", return_value=100):
            self.assertTrue(processor(mail, "INBOX", "1", notifier).process())
        with patch.object(self.app["time"], "time", return_value=131):
            self.assertFalse(processor(mail, "INBOX", "2", notifier).process())
        self.assertEqual(success.send_notification.call_count, 1)
        self.assertEqual(failure.send_notification.call_count, 2)

    def test_uids_are_scoped_to_mailbox_and_uidvalidity(self):
        provider = Mock()
        provider.send_notification.return_value = True
        notifier = self.app["Notifier"]({"push": provider})
        with closing(sqlite3.connect(self.app["database_location"])) as db:
            db.execute("CREATE TABLE processed_emails (email_account TEXT, uid TEXT)")
            db.execute("INSERT INTO processed_emails VALUES ('demo', '42')")
            db.commit()
        for mailbox, validity in [("INBOX", "1"), ("Archive", "1"), ("INBOX", "2"), ("INBOX", "2")]:
            mail = Mock()
            mail.uid.side_effect = lambda command, *_: (
                ("OK", [b"42"]) if command == "search"
                else ("OK", [(b"header", b"Subject: Test\r\n\r\n")])
            )
            self.app["EmailProcessor"](mail, mailbox, validity, notifier).process()
        self.assertEqual(provider.send_notification.call_count, 3)
        with closing(sqlite3.connect(self.app["database_location"])) as db:
            self.assertEqual(db.execute("SELECT * FROM processed_emails").fetchall(), [("demo", "42")])

    def test_slow_provider_does_not_block_another_mailbox(self):
        started = threading.Event()
        release = threading.Event()
        delivered = threading.Event()

        def slow_send(*args):
            started.set()
            return release.wait(5)

        def fast_send(*args):
            delivered.set()
            return True

        def process(mailbox, send):
            mail = Mock()
            mail.uid.side_effect = [
                ("OK", [b"42"]),
                ("OK", [(b"header", b"Subject: Test\r\n\r\n")]),
            ]
            provider = Mock()
            provider.send_notification.side_effect = send
            notifier = self.app["Notifier"]({"push": provider})
            self.app["EmailProcessor"](mail, mailbox, "1", notifier).process()

        slow = threading.Thread(target=process, args=("INBOX", slow_send))
        fast = threading.Thread(target=process, args=("Archive", fast_send))
        slow.start()
        try:
            self.assertTrue(started.wait(2))
            fast.start()
            self.assertTrue(delivered.wait(2))
        finally:
            release.set()
            slow.join(5)
            if fast.ident is not None:
                fast.join(5)
        self.assertFalse(slow.is_alive() or fast.is_alive())
        with closing(sqlite3.connect(self.app["database_location"])) as db:
            self.assertEqual(db.execute(
                "SELECT COUNT(*) FROM notification_delivery WHERE delivered_at IS NOT NULL"
            ).fetchone(), (2,))

    def test_cli_returns_failure_and_lists_without_selecting(self):
        mail = Mock()
        mail.select.return_value = "OK", []
        mail.response.return_value = "UIDVALIDITY", [b"1"]
        mail.list.return_value = "OK", [b"INBOX"]
        self.app["IMAPConnection"] = Mock(return_value=mail)
        self.requests.post.return_value.status_code = 503
        self.assertEqual(self.app["test_config"](), 1)
        self.assertEqual(mail.select.call_count, 2)
        self.assertGreater(self.requests.post.call_args[1]["timeout"], 0)

        mail.reset_mock()
        with patch("builtins.print") as output:
            self.assertEqual(self.app["list_imap_folders"](), 0)
        mail.select.assert_not_called()
        output.assert_called_once_with("INBOX")

    def test_legacy_imap_reads_a_split_literal(self):
        connection_type = self.app["IMAPConnection"]
        if hasattr(connection_type, "idle"):
            self.skipTest("This Python uses imaplib's native IDLE")
        connection = connection_type.__new__(connection_type)
        connection.file = Mock()
        connection.file.read.side_effect = [b"sub", b"ject"]
        self.assertEqual(connection.read(7), b"subject")
        self.assertEqual(connection.file.read.call_args_list[-1][0], (4,))

    def test_invalid_reload_keeps_configuration(self):
        self.app["args"].config = str(self.directory / "config.ini")
        Path(self.app["args"].config).write_text("[GENERAL\n")
        original = self.app["config"]
        self.app["reload_config_handler"](None, None)
        self.assertIs(self.app["config"], original)
        Path(self.app["args"].config).write_text(self.config_text.replace("[GENERAL]", "[GENERAL]\nAPIKey = new"))
        self.app["reload_config_handler"](None, None)
        self.assertEqual(self.app["config"]["GENERAL"]["APIKey"], "new")

    def test_supervisor_restarts_last_worker(self):
        manager = self.app["MultiIMAPHandler"]([])
        manager.handlers = [Mock(email_user="demo", folder="INBOX")]
        worker_finished = threading.Event()
        calls = []

        def monitor(handler):
            calls.append(handler)
            if len(calls) == 1:
                worker_finished.set()
            else:
                self.app["shutdown_in_progress"] = True

        manager.monitor_account = monitor
        real_select = self.app["select"].select

        def wait(read, write, error, timeout):
            if len(calls) <= 1:
                worker_finished.wait(1)
            return real_select(read, write, error, 0.01)

        with patch.object(self.app["select"], "select", side_effect=wait):
            manager.run()
        self.assertEqual(len(calls), 2)


if __name__ == "__main__":
    unittest.main()
