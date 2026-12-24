import os
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pymysql  # noqa: E402

from config import Config  # noqa: E402

TEST_DB = {
    "host": os.environ.get("TEST_DB_HOST", "127.0.0.1"),
    "port": int(os.environ.get("TEST_DB_PORT", "3306")),
    "user": os.environ.get("TEST_DB_USER", "root"),
    "password": os.environ.get("TEST_DB_PASSWORD", ""),
    "name": os.environ.get("TEST_DB_NAME", "roundcube_ai_inbox_test"),
}


def _admin_connect(database=None):
    kwargs = dict(
        host=TEST_DB["host"], port=TEST_DB["port"], user=TEST_DB["user"],
        password=TEST_DB["password"], charset="utf8mb4", autocommit=True,
    )
    if database:
        kwargs["database"] = database
    return pymysql.connect(**kwargs)


def _db_available():
    try:
        conn = _admin_connect()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    f"CREATE DATABASE IF NOT EXISTS `{TEST_DB['name']}` "
                    "CHARACTER SET utf8mb4"
                )
        finally:
            conn.close()
        return True
    except Exception:
        return False


@pytest.fixture(scope="session")
def mariadb_available():
    return _db_available()


@pytest.fixture()
def clean_db(mariadb_available, monkeypatch):
    """Fresh ai_inbox_* tables + a minimal Roundcube `users` table.

    Point Config at the test database (TEST_DB_* env vars; GitHub Actions
    provides MariaDB as a service container). Skipped, not failed, when no
    MariaDB is reachable -- see README "Tests".
    """
    if not mariadb_available:
        pytest.skip(
            "MariaDB not available for DB tests (set TEST_DB_HOST/PORT/USER/"
            "PASSWORD/NAME; CI provides MariaDB as a service container)"
        )

    monkeypatch.setattr(Config, "DB_HOST", TEST_DB["host"])
    monkeypatch.setattr(Config, "DB_PORT", TEST_DB["port"])
    monkeypatch.setattr(Config, "DB_NAME", TEST_DB["name"])
    monkeypatch.setattr(Config, "DB_USER", TEST_DB["user"])
    monkeypatch.setattr(Config, "DB_PASSWORD", TEST_DB["password"])
    monkeypatch.setattr(Config, "ROUNDCUBE_USER", "")
    monkeypatch.setattr(Config, "ROUNDCUBE_MAIL_HOST", "")
    monkeypatch.setattr(Config, "ROUNDCUBE_DB_PREFIX", "")
    monkeypatch.setattr(Config, "BACKFILL_NULL_USER_ROWS", "false")
    monkeypatch.setattr(Config, "TIMEZONE", "")

    conn = _admin_connect(TEST_DB["name"])
    try:
        with conn.cursor() as cur:
            for table in ("ai_inbox_emails", "ai_inbox_items", "ai_inbox_runs", "users", "rc_users"):
                cur.execute(f"DROP TABLE IF EXISTS `{table}`")
            # Minimal stand-in for Roundcube's users table (user_id,
            # username, mail_host are the columns this worker reads).
            cur.execute("""
                CREATE TABLE users (
                    user_id INT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
                    username VARCHAR(255) NOT NULL DEFAULT '',
                    mail_host VARCHAR(255) NOT NULL DEFAULT '',
                    created DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    last_login DATETIME NULL,
                    language VARCHAR(16) DEFAULT '',
                    preferences TEXT
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """)
    finally:
        conn.close()

    import db as db_module

    db_module.init_db()

    def connect():
        return _admin_connect(TEST_DB["name"])

    def seed_user(username, mail_host="localhost", preferences=None):
        c = connect()
        try:
            with c.cursor() as cur:
                cur.execute(
                    "INSERT INTO users (username, mail_host, preferences) VALUES (%s, %s, %s)",
                    (username, mail_host, preferences),
                )
                return cur.lastrowid
        finally:
            c.close()

    def add_item_raw(user_id, title, due_bucket="other", due_date=None,
                     status="active", description=None, source_uid=None,
                     source_folder="INBOX", source_subject=None, updated_at=None):
        c = connect()
        try:
            with c.cursor() as cur:
                if updated_at is not None:
                    cur.execute(
                        """INSERT INTO ai_inbox_items
                               (user_id, title, description, due_bucket, due_date, status,
                                source_uid, source_folder, source_subject, updated_at)
                           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                        (user_id, title, description, due_bucket, due_date, status,
                         source_uid, source_folder, source_subject, updated_at),
                    )
                else:
                    cur.execute(
                        """INSERT INTO ai_inbox_items
                               (user_id, title, description, due_bucket, due_date, status,
                                source_uid, source_folder, source_subject)
                           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                        (user_id, title, description, due_bucket, due_date, status,
                         source_uid, source_folder, source_subject),
                    )
                return cur.lastrowid
        finally:
            c.close()

    def record_email(user_id, uid, folder, subject, sender, date):
        # Test seeding only (the worker records emails inside its apply
        # transaction; db.record_email used to live in db.py for this).
        execute(
            "INSERT IGNORE INTO ai_inbox_emails "
            "(user_id, uid, folder, subject, sender, date) VALUES (%s,%s,%s,%s,%s,%s)",
            (user_id, str(uid), folder, subject, sender, date),
        )

    def get_item(item_id):
        c = connect()
        try:
            with c.cursor(pymysql.cursors.DictCursor) as cur:
                cur.execute("SELECT * FROM ai_inbox_items WHERE id = %s", (item_id,))
                return cur.fetchone()
        finally:
            c.close()

    def query(sql, params=()):
        c = connect()
        try:
            with c.cursor(pymysql.cursors.DictCursor) as cur:
                cur.execute(sql, params)
                # PyMySQL returns () (not []) for an empty result set.
                return list(cur.fetchall())
        finally:
            c.close()

    def execute(sql, params=()):
        c = connect()
        try:
            with c.cursor() as cur:
                cur.execute(sql, params)
                return cur.rowcount
        finally:
            c.close()

    return SimpleNamespace(
        connect=connect, seed_user=seed_user, add_item_raw=add_item_raw,
        record_email=record_email,
        get_item=get_item, query=query, execute=execute, db=db_module,
    )


def make_raw_email(uid, subject=None, body=None, message_id=None, sender=None):
    subject = subject if subject is not None else f"Email {uid}"
    body = body if body is not None else f"Body of email {uid}"
    sender = sender if sender is not None else "Sender <sender@example.com>"
    headers = [
        f"Subject: {subject}",
        f"From: {sender}",
        "Date: Mon, 05 Jan 2026 10:00:00 +0000",
    ]
    if message_id is not None:
        headers.append(f"Message-ID: {message_id}")
    headers.append("Content-Type: text/plain; charset=utf-8")
    return ("\r\n".join(headers) + "\r\n\r\n" + f"{body}\r\n").encode("utf-8")


class FakeIMAPClient:
    """Stand-in for imapclient.IMAPClient (search/fetch/login/select/logout)."""

    uids = []
    messages = {}  # uid -> raw bytes
    search_calls = []
    fetch_calls = []  # (uids, parts) per fetch() call
    select_calls = []  # (folder, readonly) per select_folder() call
    since_min_uid = 0  # SINCE searches only return UIDs >= this (fake server dates)
    folder_status_error = None  # when set, folder_status() raises it

    @classmethod
    def reset(cls, uids):
        cls.uids = list(uids)
        cls.messages = {int(u): make_raw_email(u) for u in cls.uids}
        cls.search_calls = []
        cls.fetch_calls = []
        cls.select_calls = []
        cls.since_min_uid = 0
        cls.folder_status_error = None

    def __init__(self, host, port, ssl=True):
        self.host, self.port, self.ssl = host, port, ssl

    def login(self, user, password):
        self.user = user

    def select_folder(self, folder, readonly=False):
        self.folder = folder
        type(self).select_calls.append((folder, readonly))

    def search(self, criteria):
        type(self).search_calls.append(criteria)
        if criteria and criteria[0] == "UID" and len(criteria) > 1:
            lo_s, _, hi_s = str(criteria[1]).partition(":")
            lo = int(lo_s) if lo_s.isdigit() else 1
            hi = int(hi_s) if hi_s.isdigit() else None
            return [u for u in type(self).uids
                    if int(u) >= lo and (hi is None or int(u) <= hi)]
        if "SINCE" in criteria:
            return [u for u in type(self).uids if int(u) >= type(self).since_min_uid]
        return list(type(self).uids)

    def folder_status(self, folder, what=None):
        if type(self).folder_status_error is not None:
            raise type(self).folder_status_error
        available = {
            "UIDNEXT": (max(int(u) for u in type(self).uids) + 1) if type(self).uids else 1,
            "MESSAGES": len(type(self).uids),
        }
        if what:
            return {k: available[k] for k in what if k in available}
        return available

    def fetch(self, uids, parts):
        type(self).fetch_calls.append((list(uids), list(parts)))
        # Like a real server: UIDs no longer present are simply absent.
        return {uid: {1: type(self).messages[int(uid)]}
                for uid in uids if int(uid) in type(self).messages}

    def logout(self):
        pass


@pytest.fixture()
def fake_imap(monkeypatch):
    import imap_client

    FakeIMAPClient.reset([])
    monkeypatch.setattr(imap_client.imapclient, "IMAPClient", FakeIMAPClient)
    return FakeIMAPClient
