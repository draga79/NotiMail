#!/usr/bin/env python3
"""
NotiMail
Version: 2.0.3
Author: Stefano Marinelli <stefano@dragas.it>
License: BSD 3-Clause License

NotiMail is a script designed to monitor one or more email inboxes using the IMAP IDLE feature
and send notifications via HTTP POST requests when a new email arrives. This version includes
additional features to store processed email UIDs in a SQLite3 database and ensure they are not
processed repeatedly.

The script uses:
- IMAP to connect to one or more email server(s)
- IDLE mode to wait for new emails
- Sends a notification containing the sender and subject of the new email upon receipt
- Maintains a SQLite database to keep track of processed emails

Python Dependencies:
- imaplib: For handling IMAP connections.
- email: For parsing received emails.
- requests: For sending HTTP POST notifications.
- configparser: For reading the configuration from a file.
- time, socket: For handling timeouts and delays.
- sqlite3: For database operations.
- datetime: For date and time operations.
- signal, sys: For handling script shutdown and signals.
- threading: To deal with multiple inboxes.
- os, select: For handling socket pairs and interrupting blocking calls.
- BytesParser from email.parser: For parsing raw email data.
- apprise: For Apprise notifications
"""

#!/usr/bin/env python3

import imaplib
import hashlib
import json
import requests
import configparser
import time
import socket
import sqlite3
import datetime
import signal
import sys
import logging
import argparse
import threading
import select
from email import policy
from email.parser import BytesParser
from logging.handlers import RotatingFileHandler, TimedRotatingFileHandler

# Create a global socket pair to handle shutdown
shutdown_sock_r, shutdown_sock_w = socket.socketpair()
shutdown_sock_r.setblocking(0)
shutdown_sock_w.setblocking(0)

# Global flag to indicate shutdown in progress
shutdown_in_progress = False

IMAP_TIMEOUT = 30
PUSH_TIMEOUT = 15
# Delay between retry attempts (in seconds)
RETRY_DELAY = 30
# IDLE timeout to ensure we periodically check connection status (in seconds)
IDLE_TIMEOUT = 600  # 10 minutes

# Conditional import of Apprise
try:
    import apprise
    apprise_available = True
except ImportError:
    apprise_available = False

# Conditional import of Flask
try:
    from flask import Flask, jsonify, request
    flask_available = True
except ImportError:
    flask_available = False

# Conditional import of Prometheus client
try:
    from prometheus_client import start_http_server, Counter, Histogram
    from prometheus_client import Gauge, Summary
    prometheus_available = True
except ImportError:
    prometheus_available = False

# Argument parsing to get the config file path
parser = argparse.ArgumentParser(description='NotiMail Notification Service.')
parser.add_argument('-c', '--config', type=str, default='config.ini', help='Path to the configuration file.')
parser.add_argument('--print-config', action='store_true', help='Print the configuration options from config.ini')
parser.add_argument('--test-config', action='store_true', help='Test the configuration options to ensure they work properly')
parser.add_argument('--list-folders', action='store_true', help='List all IMAP folders of the configured mailboxes')
args = parser.parse_args()

# Read configuration
config = configparser.ConfigParser()
config.read(args.config)

def validate_config(config):
    accounts = [section for section in config.sections() if section.startswith('EMAIL:')]
    if not accounts:
        raise ValueError("At least one EMAIL:account section is required.")
    for section in accounts:
        for option in ('Host', 'EmailUser', 'EmailPass'):
            if not config[section].get(option):
                raise ValueError(f"{section} requires {option}.")

validate_config(config)

# Logging setup using configuration (or default if not set)
database_location = config.get('GENERAL', 'DataBaseLocation', fallback='processed_emails.db')
log_file_location = config.get('GENERAL', 'LogFileLocation', fallback='notimail.log')
log_rotation_type = config.get('GENERAL', 'LogRotationType', fallback='size')
log_rotation_size = config.getint('GENERAL', 'LogRotationSize', fallback=10485760)  # 10MB
log_rotation_interval = config.getint('GENERAL', 'LogRotationInterval', fallback=1)  # 1 day
log_backup_count = config.getint('GENERAL', 'LogBackupCount', fallback=5)

logger = logging.getLogger()
logger.setLevel(logging.INFO)

if log_rotation_type == 'size':
    handler = RotatingFileHandler(log_file_location, maxBytes=log_rotation_size, backupCount=log_backup_count)
elif log_rotation_type == 'time':
    handler = TimedRotatingFileHandler(log_file_location, when='midnight', interval=log_rotation_interval, backupCount=log_backup_count)
else:
    raise ValueError(f"Invalid LogRotationType: {log_rotation_type}")

formatter = logging.Formatter('%(asctime)s - %(threadName)s - %(levelname)s - %(message)s')
handler.setFormatter(formatter)
logger.addHandler(handler)

# Add a console handler for better debugging
console_handler = logging.StreamHandler()
console_handler.setFormatter(formatter)
logger.addHandler(console_handler)

logging.info("Module availability:")
logging.info(f" - Apprise available: {apprise_available}")
logging.info(f" - Flask available: {flask_available}")
logging.info(f" - Prometheus client available: {prometheus_available}")

# Start Prometheus metrics server if available and configured
prometheus_host = config.get('GENERAL', 'PrometheusHost', fallback=None)
prometheus_port = config.getint('GENERAL', 'PrometheusPort', fallback=None)

if prometheus_available and prometheus_host and prometheus_port:
    try:
        start_http_server(prometheus_port, addr=prometheus_host)
        logging.info(f"Prometheus metrics server started on {prometheus_host}:{prometheus_port}")
        EMAILS_PROCESSED = Counter('emails_processed_total', 'Total number of emails processed')
        NOTIFICATIONS_SENT = Counter('notifications_sent_total', 'Total number of notifications sent')
        PROCESSING_TIME = Histogram('email_processing_seconds', 'Time spent processing emails')
        ERRORS = Counter('errors_total', 'Total number of errors encountered')
        CONNECTIONS = Gauge('active_connections', 'Number of active IMAP connections')
        RECONNECTS = Counter('reconnect_attempts_total', 'Total number of reconnection attempts')
        IDLE_TIMEOUTS = Counter('idle_timeouts_total', 'Total number of IDLE timeouts')
    except Exception as e:
        logging.error(f"Failed to start Prometheus metrics server: {str(e)}")
        prometheus_available = False
if not (prometheus_available and prometheus_host and prometheus_port):
    if not prometheus_available:
        logging.info("Prometheus client library is not available. Metrics will not be exposed.")
    else:
        logging.info("PrometheusHost or PrometheusPort not specified. Metrics will not be exposed.")
    class DummyMetric:
        def inc(self, amount=1):
            pass
        def dec(self, amount=1):
            pass
        def time(self):
            class DummyTimer:
                def __enter__(self):
                    pass
                def __exit__(self, exc_type, exc_val, exc_tb):
                    pass
            return DummyTimer()
    EMAILS_PROCESSED = NOTIFICATIONS_SENT = ERRORS = RECONNECTS = IDLE_TIMEOUTS = DummyMetric()
    CONNECTIONS = DummyMetric()
    PROCESSING_TIME = DummyMetric()

# Flask web interface setup
flask_host = config.get('GENERAL', 'FlaskHost', fallback=None)
flask_port = config.getint('GENERAL', 'FlaskPort', fallback=None)

if flask_available and flask_host and flask_port:
    app = Flask(__name__)

    @app.route('/status')
    def status():
        api_key = request.args.get('api_key')
        configured_api_key = config.get('GENERAL', 'APIKey', fallback=None)
        if api_key == configured_api_key and api_key is not None:
            status_info = {'accounts': []}
            for handler in multi_handler.handlers:
                account_status = {
                    'email_user': handler.email_user,
                    'folder': handler.folder,
                    'connected': handler.mail is not None,
                    'last_check': handler.last_check.strftime("%Y-%m-%d %H:%M:%S") if handler.last_check else None,
                    'last_error': handler.last_error,
                    'retry_count': handler.retry_count
                }
                status_info['accounts'].append(account_status)
            return jsonify(status_info)
        else:
            all_connected = all(handler.mail is not None for handler in multi_handler.handlers)
            if all_connected:
                return jsonify({'status': 'OK'}), 200
            else:
                return jsonify({'status': 'ERROR'}), 500

    @app.route('/logs')
    def logs():
        api_key = request.args.get('api_key')
        configured_api_key = config.get('GENERAL', 'APIKey', fallback=None)
        if api_key == configured_api_key and api_key is not None:
            try:
                with open(log_file_location, 'r') as f:
                    logs = f.readlines()
                    last_n_lines = logs[-100:]
                return ''.join(last_n_lines), 200, {'Content-Type': 'text/plain; charset=utf-8'}
            except Exception as e:
                return f"Failed to read log file: {str(e)}", 500
        else:
            return "Unauthorized", 401

    @app.route('/config', methods=['GET'])
    def get_config():
        current = config
        api_key = request.args.get('api_key')
        configured_api_key = current.get('GENERAL', 'APIKey', fallback=None)
        if api_key == configured_api_key and api_key is not None:
            config_dict = {}
            sensitive_keys = ('emailpass', 'apikey', 'apitoken', 'userkey')
            for section in current.sections():
                config_dict[section] = {}
                for key, value in current[section].items():
                    if key in sensitive_keys or key.startswith(('token', 'url')):
                        config_dict[section][key] = 'REDACTED'
                    else:
                        config_dict[section][key] = value
            return jsonify(config_dict)
        else:
            return "Unauthorized", 401

    # Add a new endpoint to reset a specific connection
    @app.route('/reset/<email_user>/<folder>', methods=['POST'])
    def reset_connection(email_user, folder):
        api_key = request.args.get('api_key')
        configured_api_key = config.get('GENERAL', 'APIKey', fallback=None)
        if api_key == configured_api_key and api_key is not None:
            for handler in multi_handler.handlers:
                if handler.email_user == email_user and handler.folder == folder:
                    logging.info(f"Manual reset of connection for {email_user} - {folder}")
                    handler.interrupt()
                    return jsonify({'status': 'Connection reset initiated'}), 200
            return jsonify({'error': 'Account not found'}), 404
        else:
            return "Unauthorized", 401
else:
    if not flask_available:
        logging.info("Flask is not available. Web interface is disabled.")
    else:
        logging.info("FlaskHost or FlaskPort not specified. Web interface will not be started.")
    app = None

class DatabaseHandler:
    def __init__(self, db_name=None):
        self.connection = sqlite3.connect(database_location if db_name is None else db_name)
        try:
            self.connection.executescript("""
                CREATE TABLE IF NOT EXISTS notification_delivery (
                    mailbox TEXT NOT NULL,
                    uid TEXT NOT NULL,
                    destination TEXT NOT NULL,
                    sender TEXT,
                    subject TEXT,
                    retry_at INTEGER NOT NULL DEFAULT 0,
                    delivered_at INTEGER,
                    PRIMARY KEY (mailbox, uid, destination)
                );
                CREATE INDEX IF NOT EXISTS notification_pending
                ON notification_delivery (mailbox, destination, retry_at)
                WHERE delivered_at IS NULL;
            """)
        except Exception:
            self.connection.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.connection.close()

    def destinations(self, mailbox, uid):
        rows = self.connection.execute(
            "SELECT destination FROM notification_delivery WHERE mailbox=? AND uid=?",
            (mailbox, uid))
        return {row[0] for row in rows}

    def queue(self, mailbox, uid, destinations, sender, subject):
        with self.connection:
            self.connection.executemany("""
                INSERT OR IGNORE INTO notification_delivery (mailbox, uid, destination, sender, subject)
                VALUES (?, ?, ?, ?, ?)
            """, [(mailbox, uid, destination, sender, subject) for destination in destinations])

    def pending(self, mailbox, destination):
        return self.connection.execute("""
            SELECT uid, sender, subject FROM notification_delivery
            WHERE mailbox=? AND destination=? AND delivered_at IS NULL AND retry_at<=?
            ORDER BY retry_at, rowid
        """, (mailbox, destination, int(time.time()))).fetchall()

    def has_pending(self, mailbox, destination):
        return self.connection.execute("""
            SELECT 1 FROM notification_delivery
            WHERE mailbox=? AND destination=? AND delivered_at IS NULL LIMIT 1
        """, (mailbox, destination)).fetchone() is not None

    def record_attempt(self, mailbox, uid, destination, sent):
        now = int(time.time())
        with self.connection:
            if sent:
                self.connection.execute("""
                    UPDATE notification_delivery SET delivered_at=?, sender=NULL, subject=NULL
                    WHERE mailbox=? AND uid=? AND destination=?
                """, (now, mailbox, uid, destination))
            else:
                self.connection.execute("""
                    UPDATE notification_delivery SET retry_at=?
                    WHERE mailbox=? AND uid=? AND destination=?
                """, (now + RETRY_DELAY, mailbox, uid, destination))

class EmailProcessor:
    def __init__(self, mail, mailbox, uidvalidity, notifier):
        self.mail = mail
        self.mailbox = mailbox
        self.uidvalidity = uidvalidity
        self.notifier = notifier

    def process(self):
        with DatabaseHandler() as db:
            status, messages = self.mail.uid('search', None, 'UNSEEN')
            if status != 'OK':
                raise imaplib.IMAP4.error(f"Search for UNSEEN emails returned {status}")

            for message in (messages[0] or b'').split():
                uid = f"{self.uidvalidity}:{message.decode('ascii')}"
                destinations = self.notifier.providers.keys() - db.destinations(self.mailbox, uid)
                if not destinations:
                    continue

                status, parts = self.mail.uid('fetch', message, '(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT)])')
                if status != 'OK':
                    logging.warning(f"Failed to fetch email with UID {uid}: {status}")
                    continue
                headers = next((part[1] for part in parts if isinstance(part, tuple)), None)
                if headers is None:
                    continue

                with PROCESSING_TIME.time():
                    email_message = BytesParser(policy=policy.default).parsebytes(headers, headersonly=True)
                    sender = str(email_message.get('From', 'Unknown Sender'))
                    subject = str(email_message.get('Subject', 'No Subject'))
                    db.queue(self.mailbox, uid, destinations, sender, subject)
                    EMAILS_PROCESSED.inc()

            pending = False
            for destination, provider in self.notifier.providers.items():
                for uid, sender, subject in db.pending(self.mailbox, destination):
                    if shutdown_in_progress:
                        return
                    sent = self.notifier.send(provider, sender, subject)
                    db.record_attempt(self.mailbox, uid, destination, sent)
                    if sent:
                        NOTIFICATIONS_SENT.inc()
                    else:
                        pending = True
                        break
                pending = pending or db.has_pending(self.mailbox, destination)
            return pending

class NotificationProvider:
    def accepted(self, response):
        if response.status_code == 200:
            return True
        logging.error(f"{type(self).__name__} returned HTTP {response.status_code}")
        return False

    def send_notification(self, mail_from, mail_subject):
        raise NotImplementedError("Subclasses must implement this method")

if apprise_available:
    class AppriseNotificationProvider(NotificationProvider):
        def __init__(self, url):
            self.url = url

        def send_notification(self, mail_from, mail_subject):
            client = apprise.Apprise()
            return client.add(self.url) and client.notify(title=mail_subject, body=mail_from)

class NTFYNotificationProvider(NotificationProvider):
    def __init__(self, url, token):
        self.url = url
        self.token = token

    def send_notification(self, mail_from, mail_subject):
        headers = {"Title": mail_subject.encode('utf-8')}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        response = requests.post(self.url, data=mail_from.encode('utf-8'), headers=headers, timeout=PUSH_TIMEOUT)
        return self.accepted(response)

class PushoverNotificationProvider(NotificationProvider):
    def __init__(self, api_token, user_key):
        self.api_token = api_token
        self.user_key = user_key
        self.pushover_url = "https://api.pushover.net/1/messages.json"

    def send_notification(self, mail_from, mail_subject):
        data = {
            "token": self.api_token,
            "user": self.user_key,
            "message": f"From: {mail_from}\nSubject: {mail_subject}"
        }
        response = requests.post(self.pushover_url, data=data, timeout=PUSH_TIMEOUT)
        return self.accepted(response)

class GotifyNotificationProvider(NotificationProvider):
    def __init__(self, gotify_url, gotify_token):
        self.gotify_url = gotify_url
        self.gotify_token = gotify_token

    def send_notification(self, mail_from, mail_subject):
        payload = {
            "title": mail_subject,
            "message": f"From: {mail_from}\nSubject: {mail_subject}",
            "priority": 5
        }
        response = requests.post(self.gotify_url, params={"token": self.gotify_token},
                                 json=payload, timeout=PUSH_TIMEOUT)
        return self.accepted(response)

class Notifier:
    def __init__(self, providers):
        self.providers = providers

    @staticmethod
    def send(provider, mail_from, mail_subject):
        name = type(provider).__name__
        try:
            if provider.send_notification(mail_from, mail_subject):
                return True
            logging.warning(f"Notification rejected by {name}")
        except Exception as e:
            logging.error(f"Notification failed via {name}: {type(e).__name__}")
        ERRORS.inc()
        return False

    def send_notification(self, mail_from, mail_subject):
        results = [self.send(provider, mail_from, mail_subject) for provider in self.providers.values()]
        return all(results)

class IMAPConnection(imaplib.IMAP4_SSL):
    def open(self, *args, **kwargs):
        super().open(*args, **kwargs)
        if not hasattr(self, 'idle'):
            # select() cannot see bytes buffered by imaplib's file.
            self.file.close()
            self.file = self.sock.makefile('rb', buffering=0)

    def read(self, size):
        if hasattr(self, 'idle'):
            return super().read(size)
        data = bytearray()
        while len(data) < size:
            chunk = self.file.read(size - len(data))
            if not chunk:
                break
            data.extend(chunk)
        return bytes(data)

class IMAPHandler:
    def __init__(self, host, email_user, email_pass, folder="inbox", notifier=None):
        self.host = host
        self.email_user = email_user
        self.email_pass = email_pass
        self.folder = 'INBOX' if folder.upper() == 'INBOX' else folder
        self.notifier = notifier
        self.mail = None
        self.mailbox = json.dumps((host, email_user, self.folder))
        self.uidvalidity = None
        self.last_check = None
        self.last_error = None
        self.retry_count = 0

    def connect(self, select_folder=True):
        mail = IMAPConnection(self.host, 993)
        try:
            mail.login(self.email_user, self.email_pass)
            if select_folder:
                status, _ = mail.select(self.folder, readonly=True)
                if status != 'OK':
                    raise imaplib.IMAP4.error(f"Could not select {self.folder}: {status}")
                _, uidvalidity = mail.response('UIDVALIDITY')
                if not uidvalidity[0]:
                    raise imaplib.IMAP4.error(f"No UIDVALIDITY for {self.folder}")
                self.uidvalidity = uidvalidity[0].decode('ascii')
        except BaseException:
            try:
                mail.shutdown()
            except OSError:
                pass
            raise

        self.mail = mail
        CONNECTIONS.inc()
        logging.info(f"[{self.email_user} - {self.folder}] Successfully connected to IMAP server")

    def disconnect(self):
        mail, self.mail = self.mail, None
        if mail is not None:
            try:
                mail.shutdown()
            except OSError:
                pass
            finally:
                CONNECTIONS.dec()

    def interrupt(self):
        mail = self.mail
        if mail is not None:
            try:
                mail.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def idle(self, timeout):
        mail = self.mail
        if 'IDLE' not in mail.capabilities:
            select.select([mail.sock, shutdown_sock_r], [], [], timeout)
            return

        if hasattr(mail, 'idle'):
            with mail.idle(duration=timeout) as responses:
                for kind, data in responses:
                    if kind == 'BYE':
                        raise imaplib.IMAP4.abort(f"Server closed IDLE: {data}")
                    if kind == 'EXISTS':
                        return
                IDLE_TIMEOUTS.inc()
            return

        tag = mail._new_tag()
        mail.send(tag + b' IDLE\r\n')
        while mail._get_response() is not None:
            mail._check_bye()
            if mail.tagged_commands[tag] is not None:
                status, data = mail._command_complete('IDLE', tag)
                raise imaplib.IMAP4.error(f"IDLE rejected: {status} {data}")

        deadline = time.monotonic() + timeout
        while not shutdown_in_progress:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                IDLE_TIMEOUTS.inc()
                break
            if not mail.sock.pending() and not select.select([mail.sock, shutdown_sock_r], [], [], remaining)[0]:
                IDLE_TIMEOUTS.inc()
                break
            if shutdown_in_progress:
                return
            response = mail._get_response()
            mail._check_bye()
            if mail.tagged_commands[tag] is not None:
                status, data = mail._command_complete('IDLE', tag)
                raise imaplib.IMAP4.error(f"IDLE ended: {status} {data}")
            if response and response.startswith(b'* ') and response.split()[2:3] == [b'EXISTS']:
                break

        if not shutdown_in_progress:
            mail.send(b'DONE\r\n')
            status, data = mail._command_complete('IDLE', tag)
            if status != 'OK':
                raise imaplib.IMAP4.error(f"IDLE failed: {status} {data}")

class MultiIMAPHandler:
    def __init__(self, accounts):
        self.handlers = [IMAPHandler(account['Host'], account['EmailUser'], account['EmailPass'],
                                     account['Folder'], account['Notifier']) for account in accounts]

    def run(self):
        threads = [None] * len(self.handlers)
        while not shutdown_in_progress:
            for index, handler in enumerate(self.handlers):
                thread = threads[index]
                if thread is not None and thread.is_alive():
                    continue
                if thread is not None:
                    logging.warning(f"Restarting monitor for {handler.email_user} - {handler.folder}")
                thread = threading.Thread(target=self.monitor_account, args=(handler,),
                                          name=f"{handler.email_user}-{handler.folder}", daemon=True)
                threads[index] = thread
                thread.start()
            select.select([shutdown_sock_r], [], [], 5)

        for handler in self.handlers:
            handler.interrupt()
        deadline = time.monotonic() + 5
        for thread in threads:
            if thread is not None:
                thread.join(max(0, deadline - time.monotonic()))

    def monitor_account(self, handler):
        while not shutdown_in_progress:
            try:
                handler.connect()
                processor = EmailProcessor(handler.mail, handler.mailbox, handler.uidvalidity, handler.notifier)
                while not shutdown_in_progress:
                    pending = processor.process()
                    handler.last_check = datetime.datetime.now()
                    handler.last_error = None
                    handler.retry_count = 0
                    if not shutdown_in_progress:
                        handler.idle(RETRY_DELAY if pending else IDLE_TIMEOUT)
            except Exception as e:
                if not shutdown_in_progress:
                    handler.last_error = str(e)
                    handler.retry_count += 1
                    RECONNECTS.inc()
                    ERRORS.inc()
                    logging.exception(f"[{handler.email_user} - {handler.folder}] IMAP monitor failed")
            finally:
                handler.disconnect()

            if not shutdown_in_progress:
                if handler.retry_count == 1:
                    handler.notifier.send_notification(
                        "Connection Error", f"IMAP monitor failed for {handler.email_user} - {handler.folder}")
                delay = min(RETRY_DELAY * 2 ** min(handler.retry_count - 1, 4), 300)
                select.select([shutdown_sock_r], [], [], delay)

def shutdown_handler(signum, frame):
    global shutdown_in_progress
    if not shutdown_in_progress:
        shutdown_in_progress = True
        shutdown_sock_w.send(b'\x00')
        logging.info(f"Shutdown signal received ({signum})")

def reload_config_handler(signum, frame):
    global config
    updated = configparser.ConfigParser()
    try:
        with open(args.config) as source:
            updated.read_file(source)
        validate_config(updated)
        for section in updated.sections():
            list(updated.items(section))
    except (OSError, configparser.Error, ValueError) as e:
        logging.error(f"Could not reload configuration: {type(e).__name__}")
        return
    config = updated
    logging.info("Configuration reloaded for the web interface")

def parse_notification_providers(account_name=None):
    providers = {}
    for section in config.sections():
        kind, _, account = section.partition(':')
        if account != (account_name or ''):
            continue
        options = config[section]
        if kind.startswith('NTFY'):
            for key, url in options.items():
                if key.startswith('url') and url:
                    providers[('ntfy', url)] = NTFYNotificationProvider(url, options.get('Token' + key[3:]))
        elif kind.startswith('PUSHOVER') and options.get('ApiToken') and options.get('UserKey'):
            providers[('pushover', options['UserKey'], options['ApiToken'])] = PushoverNotificationProvider(
                options['ApiToken'], options['UserKey'])
        elif kind.startswith('GOTIFY') and options.get('Url') and options.get('Token'):
            providers[('gotify', options['Url'], options['Token'])] = GotifyNotificationProvider(
                options['Url'], options['Token'])
        elif kind.startswith('APPRISE') and apprise_available:
            for url in options.get('urls', '').split(','):
                if url.strip():
                    providers[('apprise', url.strip())] = AppriseNotificationProvider(url.strip())

    return {hashlib.sha256(json.dumps(key).encode('utf-8')).hexdigest(): provider
            for key, provider in providers.items()}

def configured_folders(section):
    folders = [folder.strip() for folder in section.get('Folders', 'inbox').split(',')]
    return dict.fromkeys('INBOX' if folder.upper() == 'INBOX' else folder for folder in folders if folder)

def multi_account_main():
    accounts = []
    # Parse global notification providers
    global_providers = parse_notification_providers()
    if global_providers:
        global_notifier = Notifier(global_providers)
    else:
        global_notifier = None

    for section in config.sections():
        if section.startswith("EMAIL:"):
            account_name = section.split(":", 1)[1]
            folders = configured_folders(config[section])
            if not folders:
                logging.error(f"No IMAP folders configured for {section}")
                sys.exit(1)
            account_providers = parse_notification_providers(account_name)
            notifier = Notifier(account_providers) if account_providers else global_notifier
            if notifier is None:
                logging.error(f"No notification providers configured for {section}")
                sys.exit(1)
            for folder in folders:
                account = {
                    'EmailUser': config[section]['EmailUser'],
                    'EmailPass': config[section]['EmailPass'],
                    'Host': config[section]['Host'],
                    'Folder': folder,
                    'Notifier': notifier
                }
                accounts.append(account)

    if not accounts:
        logging.error("No IMAP folders configured.")
        sys.exit(1)

    global multi_handler
    unique_accounts = set()
    for account in accounts:
        key = (account['Host'], account['EmailUser'], account['Folder'])
        if key in unique_accounts:
            logging.error(f"Duplicate IMAP folder: {account['EmailUser']} - {account['Folder']}")
            sys.exit(1)
        unique_accounts.add(key)
    multi_handler = MultiIMAPHandler(accounts)

    # Signal handlers for graceful shutdown and config reload
    signal.signal(signal.SIGTERM, shutdown_handler)
    signal.signal(signal.SIGINT, shutdown_handler)
    signal.signal(signal.SIGHUP, reload_config_handler)

    logging.info("Script started. Press Ctrl+C to stop it at any time.")

    # Start Flask app in a separate thread if available and configured
    if flask_available and app:
        flask_thread = threading.Thread(target=run_flask_app)
        flask_thread.daemon = True
        flask_thread.start()
    else:
        if not flask_available:
            logging.info("Flask is not available. Skipping web interface.")
        else:
            logging.info("FlaskHost or FlaskPort not specified. Web interface will not be started.")

    multi_handler.run()
    logging.info("Cleanup complete. Exiting.")

def print_config():
    for section in config.sections():
        print(f"[{section}]")
        for key, value in config[section].items():
            print(f"{key} = {value}")
        print()

def test_config():
    failed = False
    global_providers = parse_notification_providers()
    if global_providers:
        logging.info("Testing global notification providers...")
        if not Notifier(global_providers).send_notification("Test Sender", "Test Notification from NotiMail"):
            failed = True

    for section in config.sections():
        if not section.startswith("EMAIL:"):
            continue
        options = config[section]
        logging.info(f"Testing {section}...")
        folders = configured_folders(options)
        if not folders:
            logging.error(f"No IMAP folders configured for {section}")
            failed = True
        for folder in folders:
            handler = IMAPHandler(options['Host'], options['EmailUser'], options['EmailPass'], folder)
            try:
                handler.connect()
            except Exception as e:
                logging.error(f"Connection failed for {section} - {folder}: {e}")
                failed = True
            finally:
                handler.disconnect()

        providers = parse_notification_providers(section.split(':', 1)[1])
        if providers:
            if not Notifier(providers).send_notification("Test Sender", f"Test Notification from NotiMail - {section}"):
                failed = True
        elif not global_providers:
            logging.error(f"No notification providers configured for {section}")
            failed = True
    return int(failed)

def list_imap_folders():
    failed = False
    for section in config.sections():
        if not section.startswith("EMAIL:"):
            continue
        options = config[section]
        logging.info(f"Listing folders for {section}...")
        handler = IMAPHandler(options['Host'], options['EmailUser'], options['EmailPass'])
        try:
            handler.connect(select_folder=False)
            status, folders = handler.mail.list()
            if status != 'OK':
                raise imaplib.IMAP4.error(f"LIST returned {status}")
            for folder in folders:
                if folder is not None:
                    print(folder.decode(errors='replace'))
        except Exception as e:
            logging.error(f"Failed to list folders for {section}: {e}")
            failed = True
        finally:
            handler.disconnect()
    return int(failed)

def run_flask_app():
    app.run(host=flask_host, port=flask_port)

def initial_checks():
    logging.info("Performing initial tests...")
    # Test log file write
    try:
        with open(log_file_location, 'a') as f:
            test_message = f"{datetime.datetime.now()} - Test log write from NotiMail startup.\n"
            f.write(test_message)
    except Exception as e:
        print("Error: unable to write to log file:", e)
        logging.error("Error: unable to write to log file: " + str(e))
        sys.exit(1)
    
    # Test database operations
    try:
        with DatabaseHandler() as db:
            with db.connection:
                db.connection.execute("""
                    UPDATE notification_delivery SET retry_at=retry_at WHERE 0
                """)
    except Exception as e:
        print("Error: unable to write to database:", e)
        logging.error("Error: unable to write to database: " + str(e))
        sys.exit(1)
    
    # Test sending a test notification via global providers
    try:
        global_providers = parse_notification_providers()
        if not global_providers:
            print("Warning: no global notification providers configured for the test.")
            logging.warning("Warning: no global notification providers configured for the test.")
        else:
            test_notifier = Notifier(global_providers)
            if not test_notifier.send_notification("Test Notification", "Test notification from NotiMail startup"):
                logging.warning("Startup test notification failed.")
    except Exception as e:
        print("Warning: unable to send test notification:", e)
        logging.warning("Warning: unable to send test notification: " + str(e))
    
    logging.info("Initial tests completed successfully.")

if __name__ == "__main__":
    socket.setdefaulttimeout(IMAP_TIMEOUT)
    if args.print_config:
        print_config()
    elif args.test_config:
        sys.exit(test_config())
    elif args.list_folders:
        sys.exit(list_imap_folders())
    else:
        initial_checks()
        multi_account_main()
