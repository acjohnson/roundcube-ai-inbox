"""Database tests against real MariaDB (CI service container).

Skipped locally when no MariaDB is reachable (see conftest.clean_db);
GitHub Actions runs these against a mariadb service.
"""

import logging
from datetime import date, datetime, timedelta, timezone

import pytest

import db as db_module
import llm_client
import worker
from config import Config
from due_dates import today_in_timezone as _real_today_in_timezone

TODAY = date(2026, 1, 15)
TOMORROW = TODAY + timedelta(days=1)


def _columns(clean_db, table):
    rows = clean_db.query(
        "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s", (table,)
    )
    return {r["COLUMN_NAME"] for r in rows}


def _indexes(clean_db, table):
    rows = clean_db.query(
        "SELECT INDEX_NAME, COLUMN_NAME, SEQ_IN_INDEX FROM information_schema.STATISTICS "
        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s "
        "ORDER BY INDEX_NAME, SEQ_IN_INDEX", (table,)
    )
    out = {}
    for r in rows:
        out.setdefault(r["INDEX_NAME"], []).append(r["COLUMN_NAME"])
    return out


def _drop_ai_tables(clean_db):
    for table in ("ai_inbox_emails", "ai_inbox_items", "ai_inbox_runs"):
        clean_db.execute(f"DROP TABLE IF EXISTS {table}")


def _email(uid, subject="Subject"):
    return {"uid": str(uid), "subject": subject, "sender": "s@example.com",
            "body": "body text",
            "date": datetime(2026, 1, 15, 9, 0, tzinfo=timezone.utc)}


# --------------------------------------------------------------------------
# Migrations
# --------------------------------------------------------------------------

OLD_INIT_DB_SCHEMA = [
    """CREATE TABLE ai_inbox_emails (
        id INT AUTO_INCREMENT PRIMARY KEY, uid VARCHAR(255) NOT NULL,
        folder VARCHAR(255) NOT NULL DEFAULT 'INBOX', subject TEXT, sender TEXT,
        date DATETIME, processed_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE KEY uq_uid_folder (uid, folder)) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
    """CREATE TABLE ai_inbox_items (
        id INT AUTO_INCREMENT PRIMARY KEY, title TEXT NOT NULL, description TEXT,
        due_bucket VARCHAR(50) NOT NULL DEFAULT 'other',
        status VARCHAR(20) NOT NULL DEFAULT 'active', source_uid VARCHAR(255),
        source_folder VARCHAR(255) DEFAULT 'INBOX', source_subject TEXT,
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
    """CREATE TABLE ai_inbox_runs (
        id INT AUTO_INCREMENT PRIMARY KEY,
        started_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, finished_at DATETIME,
        emails_processed INT DEFAULT 0, items_added INT DEFAULT 0, items_updated INT DEFAULT 0,
        items_cancelled INT DEFAULT 0, items_completed INT DEFAULT 0, error TEXT
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
]


def test_migration_from_old_schema_and_running_twice(clean_db):
    _drop_ai_tables(clean_db)
    for stmt in OLD_INIT_DB_SCHEMA:
        clean_db.execute(stmt)
    clean_db.execute(
        "INSERT INTO ai_inbox_items (title, due_bucket, status) VALUES ('Legacy', 'today', 'active')"
    )
    clean_db.execute(
        "INSERT INTO ai_inbox_emails (uid, folder, subject) VALUES ('42', 'INBOX', 'Old')"
    )
    clean_db.execute("INSERT INTO ai_inbox_runs (error) VALUES ('old failure')")

    db_module.init_db()
    db_module.init_db()  # second run must be a no-op, not an error

    assert {"user_id", "uid", "folder"} <= _columns(clean_db, "ai_inbox_emails")
    assert {"user_id", "due_date", "source_folder"} <= _columns(clean_db, "ai_inbox_items")
    assert "user_id" in _columns(clean_db, "ai_inbox_runs")

    email_indexes = _indexes(clean_db, "ai_inbox_emails")
    assert email_indexes.get("uq_user_uid_folder") == ["user_id", "uid", "folder"]
    assert "uq_uid_folder" not in email_indexes
    assert _indexes(clean_db, "ai_inbox_items").get("idx_user_status") == ["user_id", "status"]
    assert _indexes(clean_db, "ai_inbox_runs").get("idx_user_started_at") == ["user_id", "started_at"]

    # Pre-existing rows are preserved untouched: still unowned, legacy
    # bucket intact, no invented due_date.
    items = clean_db.query("SELECT * FROM ai_inbox_items")
    assert len(items) == 1
    assert items[0]["user_id"] is None
    assert items[0]["due_date"] is None
    assert items[0]["due_bucket"] == "today"
    assert clean_db.query("SELECT user_id FROM ai_inbox_emails")[0]["user_id"] is None
    assert clean_db.query("SELECT user_id FROM ai_inbox_runs")[0]["user_id"] is None


def test_migration_from_old_schema_sql_variant(clean_db):
    """Old schema.sql lacked source_folder and had unused body_preview."""
    _drop_ai_tables(clean_db)
    clean_db.execute(OLD_INIT_DB_SCHEMA[0].replace(
        "date DATETIME,", "date DATETIME, body_preview TEXT,"))
    clean_db.execute("""CREATE TABLE ai_inbox_items (
        id INT AUTO_INCREMENT PRIMARY KEY, title TEXT NOT NULL, description TEXT,
        due_bucket VARCHAR(50) NOT NULL DEFAULT 'other',
        status VARCHAR(20) NOT NULL DEFAULT 'active', source_uid VARCHAR(255),
        source_subject TEXT,
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")
    clean_db.execute(OLD_INIT_DB_SCHEMA[2])

    db_module.init_db()
    db_module.init_db()

    assert "source_folder" in _columns(clean_db, "ai_inbox_items")
    assert "due_date" in _columns(clean_db, "ai_inbox_items")
    # body_preview from a manual old install is ignored, not dropped.
    assert "body_preview" in _columns(clean_db, "ai_inbox_emails")
    assert _indexes(clean_db, "ai_inbox_emails").get("uq_user_uid_folder") == [
        "user_id", "uid", "folder"]


def test_migration_tolerates_manually_added_user_id_columns(clean_db):
    """Plugin README may have had admins add items/runs user_id by hand."""
    _drop_ai_tables(clean_db)
    for stmt in OLD_INIT_DB_SCHEMA:
        clean_db.execute(stmt)
    clean_db.execute("ALTER TABLE ai_inbox_items ADD COLUMN user_id INT UNSIGNED NULL")
    clean_db.execute("ALTER TABLE ai_inbox_runs ADD COLUMN user_id INT UNSIGNED NULL")

    db_module.init_db()
    db_module.init_db()  # must not error on the pre-existing columns/indexes

    assert _indexes(clean_db, "ai_inbox_items").get("idx_user_status") == ["user_id", "status"]
    assert _indexes(clean_db, "ai_inbox_runs").get("idx_user_started_at") == ["user_id", "started_at"]
    assert "user_id" in _columns(clean_db, "ai_inbox_emails")


# --------------------------------------------------------------------------
# User resolution
# --------------------------------------------------------------------------

def test_resolve_user_by_username(clean_db, monkeypatch):
    alice = clean_db.seed_user("alice@example.com", "mail.example.com")
    monkeypatch.setattr(Config, "ROUNDCUBE_USER", "alice@example.com")
    assert db_module.resolve_roundcube_user_id() == alice


def test_resolve_unknown_user_returns_none(clean_db, monkeypatch):
    clean_db.seed_user("alice@example.com")
    monkeypatch.setattr(Config, "ROUNDCUBE_USER", "nobody@example.com")
    assert db_module.resolve_roundcube_user_id() is None


def test_resolve_ambiguous_user_returns_none_unless_mail_host_matches(clean_db, monkeypatch):
    clean_db.seed_user("sam@example.com", "a.example.com")
    bob_host_id = clean_db.seed_user("sam@example.com", "b.example.com")
    monkeypatch.setattr(Config, "ROUNDCUBE_USER", "sam@example.com")
    monkeypatch.setattr(Config, "ROUNDCUBE_MAIL_HOST", "")
    assert db_module.resolve_roundcube_user_id() is None  # do not guess

    monkeypatch.setattr(Config, "ROUNDCUBE_MAIL_HOST", "b.example.com")
    assert db_module.resolve_roundcube_user_id() == bob_host_id


def test_resolve_with_db_prefix(clean_db, monkeypatch):
    clean_db.execute("""CREATE TABLE rc_users (
        user_id INT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
        username VARCHAR(255) NOT NULL DEFAULT '', mail_host VARCHAR(255) NOT NULL DEFAULT '')""")
    clean_db.execute(
        "INSERT INTO rc_users (user_id, username, mail_host) VALUES (42, 'alice@example.com', 'h')"
    )
    monkeypatch.setattr(Config, "ROUNDCUBE_USER", "alice@example.com")
    monkeypatch.setattr(Config, "ROUNDCUBE_DB_PREFIX", "rc_")
    assert db_module.resolve_roundcube_user_id() == 42

    monkeypatch.setattr(Config, "ROUNDCUBE_DB_PREFIX", "rc_; DROP TABLE users")
    with pytest.raises(ValueError):
        db_module.resolve_roundcube_user_id()


def test_resolve_bare_username_infers_domain_from_db(clean_db, monkeypatch):
    # IMAP_USER is the bare local part, but Roundcube stored the full
    # email address as users.username: infer the domain from the DB.
    alice = clean_db.seed_user("alice@mail.example.com", "mail.example.com")
    monkeypatch.setattr(Config, "ROUNDCUBE_USER", "alice")
    monkeypatch.setattr(Config, "ROUNDCUBE_MAIL_HOST", "")
    assert db_module.resolve_roundcube_user_id() == alice


def test_resolve_bare_username_multiple_domains_is_ambiguous(clean_db, monkeypatch):
    clean_db.seed_user("alice@a.example.com", "a.example.com")
    clean_db.seed_user("alice@b.example.com", "b.example.com")
    monkeypatch.setattr(Config, "ROUNDCUBE_USER", "alice")
    monkeypatch.setattr(Config, "ROUNDCUBE_MAIL_HOST", "")
    assert db_module.resolve_roundcube_user_id() is None  # do not guess


def test_resolve_bare_username_inference_narrowed_by_mail_host(clean_db, monkeypatch):
    clean_db.seed_user("alice@a.example.com", "a.example.com")
    bob = clean_db.seed_user("alice@b.example.com", "b.example.com")
    monkeypatch.setattr(Config, "ROUNDCUBE_USER", "alice")
    monkeypatch.setattr(Config, "ROUNDCUBE_MAIL_HOST", "b.example.com")
    assert db_module.resolve_roundcube_user_id() == bob


def test_resolve_exact_bare_wins_over_domain_rows(clean_db, monkeypatch):
    bare = clean_db.seed_user("alice", "mail.example.com")
    clean_db.seed_user("alice@mail.example.com", "mail.example.com")
    monkeypatch.setattr(Config, "ROUNDCUBE_USER", "alice")
    monkeypatch.setattr(Config, "ROUNDCUBE_MAIL_HOST", "")
    assert db_module.resolve_roundcube_user_id() == bare


def test_resolve_full_username_infers_bare_stored_username(clean_db, monkeypatch):
    alice = clean_db.seed_user("alice", "mail.example.com")
    monkeypatch.setattr(Config, "ROUNDCUBE_USER", "alice@mail.example.com")
    monkeypatch.setattr(Config, "ROUNDCUBE_MAIL_HOST", "")
    assert db_module.resolve_roundcube_user_id() == alice


def test_resolve_bare_username_no_match_anywhere(clean_db, monkeypatch):
    clean_db.seed_user("alice@mail.example.com")
    monkeypatch.setattr(Config, "ROUNDCUBE_USER", "bob")
    monkeypatch.setattr(Config, "ROUNDCUBE_MAIL_HOST", "")
    assert db_module.resolve_roundcube_user_id() is None


class _FakeResolveCursor:
    """Serves queued fetchall() results, one per query, recording calls."""

    def __init__(self, results):
        self._results = list(results)
        self.calls = []

    def execute(self, sql, params=None):
        self.calls.append((sql, list(params or [])))

    def fetchall(self):
        return self._results.pop(0)

    def close(self):
        pass


class _FakeResolveConn:
    def __init__(self, cursor):
        self._cursor = cursor

    def cursor(self):
        return self._cursor

    def close(self):
        pass


def _fake_resolve(monkeypatch, configured, results, mail_host=""):
    cursor = _FakeResolveCursor(results)
    monkeypatch.setattr(db_module, "get_connection", lambda: _FakeResolveConn(cursor))
    monkeypatch.setattr(Config, "ROUNDCUBE_USER", configured)
    monkeypatch.setattr(Config, "ROUNDCUBE_MAIL_HOST", mail_host)
    return cursor


def test_resolve_exact_match_short_circuits_inference(monkeypatch):
    cursor = _fake_resolve(monkeypatch, "alice",
                           [[{"user_id": 3, "username": "alice"}]])
    assert db_module.resolve_roundcube_user_id() == 3
    assert len(cursor.calls) == 1  # inference query never runs


def test_resolve_bare_infers_domain_with_fake_db(monkeypatch):
    cursor = _fake_resolve(monkeypatch, "alice", [
        [],
        [{"user_id": 7, "username": "alice@mail.example.com"}],
    ])
    assert db_module.resolve_roundcube_user_id() == 7
    assert len(cursor.calls) == 2
    # Tier 2 anchors on the local part plus '@' via LEFT(), not LIKE, so
    # wildcards in a username cannot widen the match.
    assert "LEFT(username" in cursor.calls[1][0]
    assert cursor.calls[1][1] == [len("alice@"), "alice@"]


def test_resolve_full_infers_bare_with_fake_db(monkeypatch):
    cursor = _fake_resolve(monkeypatch, "alice@mail.example.com", [
        [],
        [{"user_id": 9, "username": "alice"}],
    ])
    assert db_module.resolve_roundcube_user_id() == 9
    assert cursor.calls[1][1] == ["alice"]


def test_resolve_inference_ambiguous_and_missing_with_fake_db(monkeypatch):
    _fake_resolve(monkeypatch, "alice", [
        [],
        [{"user_id": 1, "username": "alice@a.example.com"},
         {"user_id": 2, "username": "alice@b.example.com"}],
    ])
    assert db_module.resolve_roundcube_user_id() is None

    _fake_resolve(monkeypatch, "alice", [[], []])
    assert db_module.resolve_roundcube_user_id() is None

    # mail_host narrowing applies to the inference query too.
    cursor = _fake_resolve(monkeypatch, "alice", [
        [],
        [{"user_id": 5, "username": "alice@b.example.com"}],
    ], mail_host="b.example.com")
    assert db_module.resolve_roundcube_user_id() == 5
    assert cursor.calls[1][1] == [len("alice@"), "alice@", "b.example.com"]


# --------------------------------------------------------------------------
# Per-user isolation
# --------------------------------------------------------------------------

def test_two_users_same_uid_and_folder_stay_separate(clean_db):
    alice = clean_db.seed_user("alice@example.com")
    bob = clean_db.seed_user("bob@example.com")

    clean_db.record_email(alice, "100", "INBOX", "For Alice", "a@x", None)
    clean_db.record_email(bob, "100", "INBOX", "For Bob", "b@x", None)
    # Duplicate for the same user is ignored; the other user is unaffected.
    clean_db.record_email(alice, "100", "INBOX", "Dup", "a@x", None)

    assert db_module.get_processed_uids(alice, "INBOX") == {"100"}
    assert db_module.get_processed_uids(bob, "INBOX") == {"100"}
    rows = clean_db.query(
        "SELECT user_id, subject FROM ai_inbox_emails ORDER BY user_id")
    assert [(r["user_id"], r["subject"]) for r in rows] == [
        (alice, "For Alice"), (bob, "For Bob")]

    db_module.apply_actions_and_record_emails(
        [{"op": "add", "title": "Alice task", "source_uid": "100"}], [],
        alice, Config.IMAP_FOLDER, valid_item_ids=set(), batch_uids={"100"}, today=TODAY)
    db_module.apply_actions_and_record_emails(
        [{"op": "add", "title": "Bob task", "source_uid": "100"}], [],
        bob, Config.IMAP_FOLDER, valid_item_ids=set(), batch_uids={"100"}, today=TODAY)

    assert [i["title"] for i in db_module.get_active_items(alice)] == ["Alice task"]
    assert [i["title"] for i in db_module.get_active_items(bob)] == ["Bob task"]


def test_get_active_items_scoped_and_includes_due_date(clean_db):
    alice = clean_db.seed_user("alice@example.com")
    bob = clean_db.seed_user("bob@example.com")
    clean_db.add_item_raw(alice, "Alice active", due_date=TODAY)
    clean_db.add_item_raw(alice, "Alice done", status="completed")
    clean_db.add_item_raw(bob, "Bob active")

    items = db_module.get_active_items(alice)
    assert [i["title"] for i in items] == ["Alice active"]
    assert items[0]["due_date"] == TODAY
    assert items[0]["user_id"] == alice


def test_get_active_items_ordered_by_due_date_undated_last(clean_db):
    alice = clean_db.seed_user("alice@example.com")
    clean_db.add_item_raw(alice, "later", due_date=TODAY + timedelta(days=3))
    clean_db.add_item_raw(alice, "undated", due_date=None, due_bucket="today")
    clean_db.add_item_raw(alice, "today", due_date=TODAY)
    clean_db.add_item_raw(alice, "overdue", due_date=TODAY - timedelta(days=1))

    titles = [i["title"] for i in db_module.get_active_items(alice)]
    assert titles == ["overdue", "today", "later", "undated"]


def test_scoped_sql_prevents_cross_user_update_even_if_id_leaked(clean_db):
    """Defence in depth: valid_ids containing another user's id still
    cannot change that user's row (WHERE user_id = ...)."""
    alice = clean_db.seed_user("alice@example.com")
    bob = clean_db.seed_user("bob@example.com")
    bob_item = clean_db.add_item_raw(bob, "Bob item")

    counts = db_module.apply_actions_and_record_emails(
        [{"op": "cancel", "item_id": bob_item}], [],
        alice, Config.IMAP_FOLDER, valid_item_ids={bob_item}, today=TODAY)

    assert counts["cancelled"] == 0
    assert clean_db.get_item(bob_item)["status"] == "active"


# --------------------------------------------------------------------------
# Action validation
# --------------------------------------------------------------------------

def test_each_invalid_action_skipped_valid_ones_applied(clean_db, caplog):
    alice = clean_db.seed_user("alice@example.com")
    bob = clean_db.seed_user("bob@example.com")
    item_a = clean_db.add_item_raw(
        alice, "Original A", description="keep me", due_date=TOMORROW, due_bucket="tomorrow")
    item_c = clean_db.add_item_raw(alice, "To cancel")
    item_d = clean_db.add_item_raw(alice, "To complete")
    item_bob = clean_db.add_item_raw(bob, "Bob item")

    actions = [
        # valid
        {"op": "add", "title": "Valid add", "source_uid": 101,
         "due_date": (TODAY + timedelta(days=2)).isoformat()},
        # invalid: not a dict / no op / unknown op
        "not-a-dict",
        {},
        {"op": "explode", "title": "Boom"},
        {"op": 123, "title": "Boom"},
        # invalid adds: no/blank title
        {"op": "add"},
        {"op": "add", "title": "   "},
        {"op": "add", "title": None},
        # invalid item references
        {"op": "update", "item_id": item_bob, "title": "hijacked"},
        {"op": "cancel", "item_id": item_bob},
        {"op": "update", "item_id": 999999, "title": "ghost"},
        {"op": "complete", "item_id": "not-a-number"},
        {"op": "cancel"},  # no item_id
        # invalid update payloads (must not NULL out NOT NULL title)
        {"op": "update", "item_id": item_a, "title": None},
        {"op": "update", "item_id": item_a, "title": ""},
        {"op": "update", "item_id": item_a},  # no fields at all
        # valid partial update: title only
        {"op": "update", "item_id": item_a, "title": "Renamed A"},
        # valid cancel / complete
        {"op": "cancel", "item_id": item_c},
        {"op": "complete", "item_id": item_d},
        # valid add, but source_uid not in batch -> NULL; bad date -> null
        {"op": "add", "title": "Bad source and date", "source_uid": "999",
         "due_date": "next Friday"},
    ]

    with caplog.at_level(logging.WARNING, logger="db"):
        counts = db_module.apply_actions_and_record_emails(
            actions, [], alice, Config.IMAP_FOLDER, valid_item_ids={item_a, item_c, item_d},
            batch_uids={"100", "101"}, today=TODAY)

    assert counts == {"added": 2, "updated": 1, "cancelled": 1, "completed": 1}
    assert "Skipping invalid" in caplog.text

    a = clean_db.get_item(item_a)
    assert a["title"] == "Renamed A"
    assert a["description"] == "keep me"      # untouched by partial update
    assert a["due_date"] == TOMORROW           # untouched (field not provided)
    assert a["due_bucket"] == "tomorrow"

    assert clean_db.get_item(item_c)["status"] == "cancelled"
    assert clean_db.get_item(item_d)["status"] == "completed"

    bob_item = clean_db.get_item(item_bob)
    assert bob_item["title"] == "Bob item" and bob_item["status"] == "active"

    alice_items = {i["title"]: i for i in db_module.get_active_items(alice)}
    valid_add = alice_items["Valid add"]
    assert valid_add["source_uid"] == "101"    # int compared/stored as string
    assert valid_add["due_date"] == TODAY + timedelta(days=2)
    assert valid_add["due_bucket"] == "this_week"

    bad = alice_items["Bad source and date"]
    assert bad["source_uid"] is None
    assert bad["due_date"] is None and bad["due_bucket"] == "other"


def test_update_changes_only_provided_fields(clean_db):
    alice = clean_db.seed_user("alice@example.com")
    item = clean_db.add_item_raw(
        alice, "Title", description="desc", due_date=TODAY + timedelta(days=7),
        due_bucket="this_week")

    # description only
    db_module.apply_actions_and_record_emails(
        [{"op": "update", "item_id": item, "description": "new desc"}], [],
        alice, Config.IMAP_FOLDER, valid_item_ids={item}, today=TODAY)
    row = clean_db.get_item(item)
    assert (row["title"], row["description"]) == ("Title", "new desc")
    assert row["due_date"] == TODAY + timedelta(days=7)

    # explicit null due_date clears date and resets bucket to other
    db_module.apply_actions_and_record_emails(
        [{"op": "update", "item_id": item, "due_date": None}], [],
        alice, Config.IMAP_FOLDER, valid_item_ids={item}, today=TODAY)
    row = clean_db.get_item(item)
    assert row["due_date"] is None and row["due_bucket"] == "other"
    assert row["title"] == "Title"

    # explicit description null clears description only
    db_module.apply_actions_and_record_emails(
        [{"op": "update", "item_id": item, "description": None}], [],
        alice, Config.IMAP_FOLDER, valid_item_ids={item}, today=TODAY)
    assert clean_db.get_item(item)["description"] is None


def test_legacy_undated_item_keeps_bucket_on_partial_update(clean_db):
    alice = clean_db.seed_user("alice@example.com")
    legacy = clean_db.add_item_raw(alice, "Legacy", due_bucket="today", due_date=None)

    db_module.apply_actions_and_record_emails(
        [{"op": "update", "item_id": legacy, "title": "Legacy renamed"}], [],
        alice, Config.IMAP_FOLDER, valid_item_ids={legacy}, today=TODAY)

    row = clean_db.get_item(legacy)
    assert row["title"] == "Legacy renamed"
    assert row["due_date"] is None and row["due_bucket"] == "today"


def test_add_due_date_parsing_and_bucket(clean_db, caplog):
    alice = clean_db.seed_user("alice@example.com")
    actions = [
        {"op": "add", "title": "Tomorrow", "due_date": TOMORROW.isoformat()},
        {"op": "add", "title": "Invalid date", "due_date": "2026-02-30"},
        {"op": "add", "title": "No date"},
        {"op": "add", "title": "Old bucket style", "due_bucket": "today"},
    ]
    with caplog.at_level(logging.WARNING, logger="due_dates"):
        db_module.apply_actions_and_record_emails(actions, [], alice, Config.IMAP_FOLDER, valid_item_ids=set(),
                                batch_uids=set(), today=TODAY)
    by_title = {i["title"]: i for i in db_module.get_active_items(alice)}

    assert by_title["Tomorrow"]["due_bucket"] == "tomorrow"
    assert by_title["Tomorrow"]["due_date"] == TOMORROW
    assert by_title["Invalid date"]["due_date"] is None
    assert by_title["Invalid date"]["due_bucket"] == "other"
    assert "Invalid due_date" in caplog.text
    assert by_title["No date"]["due_bucket"] == "other"
    # due_bucket from the LLM is ignored; buckets are computed in code.
    assert by_title["Old bucket style"]["due_date"] is None
    assert by_title["Old bucket style"]["due_bucket"] == "other"


# --------------------------------------------------------------------------
# Transaction: apply + record emails atomically
# --------------------------------------------------------------------------

def test_rollback_when_applying_actions_fails(clean_db):
    alice = clean_db.seed_user("alice@example.com")
    actions = [
        {"op": "add", "title": "Would be added", "source_uid": "100"},
        # Valid per validation, but exceeds VARCHAR(255) in MariaDB strict
        # mode -> database error mid-transaction.
        {"op": "add", "title": "Poison", "source_folder": "x" * 300},
    ]
    with pytest.raises(Exception):
        db_module.apply_actions_and_record_emails(
            actions, [_email(100)], alice, "INBOX",
            valid_item_ids=set(), batch_uids={"100"}, today=TODAY)

    # Neither the first (valid) action nor the email record survived.
    assert db_module.get_active_items(alice) == []
    assert db_module.get_processed_uids(alice, "INBOX") == set()

    # The same batch minus the poison action succeeds cleanly (no dupes).
    counts = db_module.apply_actions_and_record_emails(
        actions[:1], [_email(100)], alice, "INBOX",
        valid_item_ids=set(), batch_uids={"100"}, today=TODAY)
    assert counts["added"] == 1
    assert db_module.get_processed_uids(alice, "INBOX") == {"100"}


def test_valid_empty_actions_record_emails_as_processed(clean_db):
    alice = clean_db.seed_user("alice@example.com")
    counts = db_module.apply_actions_and_record_emails(
        [], [_email(1), _email(2)], alice, "INBOX",
        valid_item_ids=set(), batch_uids={"1", "2"}, today=TODAY)
    assert counts == {"added": 0, "updated": 0, "cancelled": 0, "completed": 0}
    assert db_module.get_processed_uids(alice, "INBOX") == {"1", "2"}


# --------------------------------------------------------------------------
# Bucket recalculation
# --------------------------------------------------------------------------

def test_recalculate_buckets_boundaries_legacy_and_updated_at(clean_db):
    alice = clean_db.seed_user("alice@example.com")
    bob = clean_db.seed_user("bob@example.com")
    old_updated = datetime(2020, 1, 2, 3, 4, 5)

    def seed(user, title, due, bucket, status="active"):
        return clean_db.add_item_raw(
            user, title, due_bucket=bucket, due_date=due, status=status,
            updated_at=old_updated)

    cases = [
        # (title, due_date, stale bucket, expected at TODAY)
        ("overdue", TODAY - timedelta(days=1), "other", "today"),
        ("today", TODAY, "this_week", "today"),
        ("tomorrow", TOMORROW, "this_week", "tomorrow"),
        ("plus2", TODAY + timedelta(days=2), "other", "this_week"),
        ("plus7", TODAY + timedelta(days=7), "tomorrow", "this_week"),
        ("plus8", TODAY + timedelta(days=8), "today", "other"),
        ("far", TODAY + timedelta(days=60), "today", "other"),
        # legacy undated: bucket preserved, no date invented
        ("legacy undated", None, "today", "today"),
        # new undated (as stored by apply_actions): already 'other'
        ("new undated", None, "other", "other"),
    ]
    ids = {title: seed(alice, title, due, stale) for title, due, stale, _exp in cases}
    bob_item = seed(bob, "bob dated", TODAY, "other")
    cancelled = seed(alice, "cancelled dated", TODAY, "other", status="cancelled")

    changed = db_module.recalculate_due_buckets(alice, TODAY)

    expected_changed = sum(
        1 for _t, _d, stale, exp in cases if exp != stale)
    assert changed == expected_changed
    for title, _due, _stale, exp in cases:
        row = clean_db.get_item(ids[title])
        assert row["due_bucket"] == exp, title
        assert row["updated_at"] == old_updated, f"{title} updated_at must not move"

    # Other users' and non-active items are untouched.
    assert clean_db.get_item(bob_item)["due_bucket"] == "other"
    assert clean_db.get_item(cancelled)["due_bucket"] == "other"

    # Buckets follow the calendar with no new mail: next day, "tomorrow"
    # becomes "today" and "plus7" still falls inside this_week (now +6).
    db_module.recalculate_due_buckets(alice, TODAY + timedelta(days=1))
    assert clean_db.get_item(ids["tomorrow"])["due_bucket"] == "today"
    assert clean_db.get_item(ids["plus2"])["due_bucket"] == "tomorrow"
    assert clean_db.get_item(ids["plus7"])["due_bucket"] == "this_week"
    assert clean_db.get_item(ids["legacy undated"])["due_bucket"] == "today"
    # updated_at still pinned for every active alice item.
    for item_id in ids.values():
        assert clean_db.get_item(item_id)["updated_at"] == old_updated


# --------------------------------------------------------------------------
# Backfill of NULL-owner rows
# --------------------------------------------------------------------------

def test_claim_null_user_rows_assigns_all_tables(clean_db):
    alice = clean_db.seed_user("alice@example.com")
    bob = clean_db.seed_user("bob@example.com")
    clean_db.execute("INSERT INTO ai_inbox_emails (user_id, uid, folder) VALUES (NULL, '1', 'INBOX')")
    clean_db.execute("INSERT INTO ai_inbox_emails (user_id, uid, folder) VALUES (%s, '2', 'INBOX')", (bob,))
    clean_db.execute("INSERT INTO ai_inbox_items (user_id, title) VALUES (NULL, 'legacy')")
    clean_db.execute("INSERT INTO ai_inbox_runs (user_id) VALUES (NULL)")

    counts = db_module.claim_null_user_rows(alice)

    assert counts == {"ai_inbox_emails": 1, "ai_inbox_items": 1, "ai_inbox_runs": 1,
                      "deleted_duplicate_emails": 0}
    assert clean_db.query("SELECT user_id FROM ai_inbox_emails ORDER BY uid") == [
        {"user_id": alice}, {"user_id": bob}]
    # Idempotent: nothing left to claim.
    assert db_module.claim_null_user_rows(alice) == {
        "ai_inbox_emails": 0, "ai_inbox_items": 0, "ai_inbox_runs": 0,
        "deleted_duplicate_emails": 0}


# --------------------------------------------------------------------------
# Worker integration against real DB (IMAP/LLM faked at the seams)
# --------------------------------------------------------------------------

def _patch_worker_common(clean_db, monkeypatch, fetch_impl, backfill="false"):
    alice = clean_db.seed_user("alice@example.com")
    monkeypatch.setattr(Config, "ROUNDCUBE_USER", "alice@example.com")
    monkeypatch.setattr(Config, "BACKFILL_NULL_USER_ROWS", backfill)
    monkeypatch.setattr(Config, "TIMEZONE", "")
    monkeypatch.setattr(worker, "_last_timezone_choice", None)
    monkeypatch.setattr(worker, "_last_auto_claim_skip_reason", None)
    monkeypatch.setattr(worker, "today_in_timezone", lambda tz=None: TODAY)
    monkeypatch.setattr(worker.imap_client, "get_lookback_date",
                        lambda tz_name=None: datetime(2026, 1, 8, tzinfo=timezone.utc))

    def fetch(since, exclude_uids=None, folder=None, limit=None):
        return fetch_impl(since, exclude_uids=exclude_uids)

    monkeypatch.setattr(worker.imap_client, "fetch_new_emails", fetch)
    return alice


def test_worker_retries_emails_after_llm_outage(clean_db, monkeypatch):
    state = {"fail": True}

    def fetch(since, exclude_uids=None):
        exclude = {str(u) for u in (exclude_uids or set())}
        return [] if "100" in exclude else [_email(100)]

    def fake_triage(emails, **kwargs):
        if state["fail"]:
            raise RuntimeError("LLM outage")
        return {(e.get("folder") or "INBOX", str(e["uid"])): {
            "decision": "track", "priority": "normal", "reason": "Task"}
            for e in emails}

    def fake_reconcile(tracked, items, today=None, timezone_name=None):
        return ([{"op": "add", "title": "Task", "due_date": TOMORROW.isoformat(),
                  "source_uid": "100"}], set())

    alice = _patch_worker_common(clean_db, monkeypatch, fetch)
    monkeypatch.setattr(worker.llm_client, "triage_emails", fake_triage)
    monkeypatch.setattr(worker.llm_client, "reconcile_actions", fake_reconcile)

    worker.run_once()
    assert db_module.get_processed_uids(alice, "INBOX") == set()
    assert db_module.get_active_items(alice) == []
    runs = clean_db.query("SELECT * FROM ai_inbox_runs WHERE user_id = %s", (alice,))
    assert "LLM outage" in runs[0]["error"]

    state["fail"] = False
    worker.run_once()
    assert db_module.get_processed_uids(alice, "INBOX") == {"100"}
    items = db_module.get_active_items(alice)
    assert [i["title"] for i in items] == ["Task"]
    assert items[0]["due_bucket"] == "tomorrow" and items[0]["user_id"] == alice


def test_worker_retries_emails_after_invalid_llm_json(clean_db, monkeypatch):
    def fetch(since, exclude_uids=None):
        exclude = {str(u) for u in (exclude_uids or set())}
        return [] if "100" in exclude else [_email(100)]

    alice = _patch_worker_common(clean_db, monkeypatch, fetch)
    mode = {"bad": True}

    def fake_post(system_prompt, user_prompt):
        if mode["bad"]:
            return "definitely not json", "stop"
        if "triage assistant" in system_prompt:
            return ('[{"folder": "INBOX", "uid": "100", "decision": "track", '
                    '"priority": "normal", "reason": "Task"}]'), "stop"
        return '[{"op": "add", "title": "Task", "due_date": null, "source_uid": "100"}]', "stop"

    monkeypatch.setattr(llm_client, "_llm_post", fake_post)

    worker.run_once()
    assert db_module.get_processed_uids(alice, "INBOX") == set()
    runs = clean_db.query("SELECT error FROM ai_inbox_runs WHERE user_id = %s", (alice,))
    assert runs and "Invalid JSON" in runs[0]["error"]

    mode["bad"] = False
    worker.run_once()
    assert db_module.get_processed_uids(alice, "INBOX") == {"100"}
    assert [i["title"] for i in db_module.get_active_items(alice)] == ["Task"]


def test_worker_recalculates_buckets_with_no_new_mail(clean_db, monkeypatch):
    old_updated = datetime(2020, 5, 6, 7, 8, 9)
    alice = _patch_worker_common(clean_db, monkeypatch, lambda since, exclude_uids=None: [])
    item = clean_db.add_item_raw(
        alice, "Due today but stale bucket", due_bucket="other", due_date=TODAY,
        updated_at=old_updated)

    worker.run_once()

    row = clean_db.get_item(item)
    assert row["due_bucket"] == "today"
    assert row["updated_at"] == old_updated


def test_worker_recalculates_buckets_even_when_imap_fails(clean_db, monkeypatch):
    def boom(since, exclude_uids=None):
        raise RuntimeError("IMAP down")

    alice = _patch_worker_common(clean_db, monkeypatch, boom)
    item = clean_db.add_item_raw(
        alice, "Due tomorrow but stale", due_bucket="other", due_date=TOMORROW)

    worker.run_once()

    assert clean_db.get_item(item)["due_bucket"] == "tomorrow"
    runs = clean_db.query("SELECT error FROM ai_inbox_runs WHERE user_id = %s", (alice,))
    assert "IMAP down" in runs[0]["error"]


def test_worker_unknown_user_processes_nothing(clean_db, monkeypatch):
    clean_db.seed_user("alice@example.com")
    monkeypatch.setattr(Config, "ROUNDCUBE_USER", "ghost@example.com")
    fetch_calls = []
    monkeypatch.setattr(
        worker.imap_client, "fetch_new_emails",
        lambda *a, **k: fetch_calls.append(1) or [])

    worker.run_once()

    assert fetch_calls == []
    assert clean_db.query("SELECT * FROM ai_inbox_runs") == []
    assert clean_db.query("SELECT * FROM ai_inbox_emails") == []


def test_backlog_larger_than_max_drains_over_runs(clean_db, monkeypatch, fake_imap):
    """End-to-end: a backlog larger than MAX drains oldest-first over
    runs, including mail that a SINCE/lookback search would no longer
    return (real fetch_new_emails + fake IMAPClient + real DB)."""
    alice = clean_db.seed_user("alice@example.com")
    monkeypatch.setattr(Config, "ROUNDCUBE_USER", "alice@example.com")
    monkeypatch.setattr(Config, "MAX_EMAILS_PER_RUN", 2)
    monkeypatch.setattr(worker, "today_in_timezone", lambda tz=None: TODAY)
    monkeypatch.setattr(llm_client, "_llm_post", lambda system, user: ("[]", "stop"))

    fake_imap.reset([1, 2, 3, 4, 5])
    # Baseline established (UID 1 processed in an earlier run); a SINCE
    # search would now only return UID 5, stranding 2-4 -- post-baseline
    # UID search must not.
    fake_imap.since_min_uid = 5
    clean_db.record_email(alice, "1", "INBOX", "Email 1", "s@x", None)

    worker.run_once()
    assert db_module.get_processed_uids(alice, "INBOX") == {"1", "2", "3"}  # oldest first
    worker.run_once()
    assert db_module.get_processed_uids(alice, "INBOX") == {"1", "2", "3", "4", "5"}
    worker.run_once()  # nothing left; still a clean successful run
    runs = clean_db.query(
        "SELECT error FROM ai_inbox_runs WHERE user_id = %s ORDER BY id", (alice,))
    assert len(runs) == 3 and all(r["error"] is None for r in runs)


# --------------------------------------------------------------------------
# Connection pool + retry (pure unit tests; no MariaDB needed)
# --------------------------------------------------------------------------

class _FakePhysicalConn:
    def __init__(self, name):
        self.name = name
        self.closed = False
        self.rollbacks = 0
        self.ping_error = None

    def ping(self, reconnect=False):
        if self.ping_error:
            raise self.ping_error

    def rollback(self):
        self.rollbacks += 1

    def commit(self):
        pass

    def cursor(self, *args, **kwargs):
        raise AssertionError("not used")

    def close(self):
        self.closed = True


def test_connection_pool_reuses_and_rolls_back_on_release(monkeypatch):
    created = []

    def fake_connect(**kwargs):
        conn = _FakePhysicalConn(f"conn{len(created)}")
        created.append(conn)
        return conn

    monkeypatch.setattr(db_module.pymysql, "connect", fake_connect)
    db_module._reset_connection_pool()
    try:
        first = db_module.get_connection()
        first.close()
        first.close()  # idempotent
        second = db_module.get_connection()
        assert len(created) == 1  # reused, no second physical connect
        assert created[0].rollbacks >= 1  # released with rollback
        second.close()
    finally:
        db_module._reset_connection_pool()


def test_connection_pool_discards_stale_and_replaces(monkeypatch):
    created = []

    def fake_connect(**kwargs):
        conn = _FakePhysicalConn(f"conn{len(created)}")
        created.append(conn)
        return conn

    monkeypatch.setattr(db_module.pymysql, "connect", fake_connect)
    db_module._reset_connection_pool()
    try:
        conn = db_module.get_connection()
        conn.close()
        created[0].ping_error = RuntimeError("server gone away")
        conn = db_module.get_connection()
        assert len(created) == 2
        assert created[0].closed
        conn.close()
    finally:
        db_module._reset_connection_pool()


def test_new_connection_retries_transient_operational_errors(monkeypatch):
    from pymysql.err import OperationalError

    fake = _FakePhysicalConn("ok")
    attempts = {"n": 0}

    def flaky_connect(**kwargs):
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise OperationalError(2003, "can't connect")
        return fake

    monkeypatch.setattr(db_module.pymysql, "connect", flaky_connect)
    monkeypatch.setattr(db_module, "_CONNECT_RETRY_DELAY", 0)
    db_module._reset_connection_pool()
    try:
        conn = db_module.get_connection()
        assert attempts["n"] == 3
        conn.close()
        # Pooled now: next checkout reuses the one physical connection.
        conn = db_module.get_connection()
        assert attempts["n"] == 3
        conn.close()
    finally:
        db_module._reset_connection_pool()


def test_new_connection_gives_up_after_max_attempts(monkeypatch):
    from pymysql.err import OperationalError

    def always_fail(**kwargs):
        raise OperationalError(2003, "still down")

    monkeypatch.setattr(db_module.pymysql, "connect", always_fail)
    monkeypatch.setattr(db_module, "_CONNECT_MAX_ATTEMPTS", 2)
    monkeypatch.setattr(db_module, "_CONNECT_RETRY_DELAY", 0)
    db_module._reset_connection_pool()
    try:
        with pytest.raises(OperationalError):
            db_module.get_connection()
    finally:
        db_module._reset_connection_pool()


# --------------------------------------------------------------------------
# Roundcube preferences / timezone from DB, auto-backfill helpers
# --------------------------------------------------------------------------

def test_user_preferences_and_timezone_from_roundcube_row(clean_db, monkeypatch):
    import phpserialize

    prefs = phpserialize.dumps(
        {"ai_inbox_timezone": "Europe/Paris", "timezone": "auto"}).decode("utf-8")
    alice = clean_db.seed_user("alice@example.com", preferences=prefs)
    bob = clean_db.seed_user("bob@example.com", preferences="corrupt{not php")
    carol = clean_db.seed_user("carol@example.com", preferences=None)
    # A second user whose ai_inbox_timezone is unknown falls back to timezone pref.
    dave = clean_db.seed_user("dave@example.com", preferences=phpserialize.dumps(
        {"ai_inbox_timezone": "Not/AZone", "timezone": "Asia/Tokyo"}).decode("utf-8"))

    assert db_module.get_user_preferences(alice) == {
        "ai_inbox_timezone": "Europe/Paris", "timezone": "auto"}
    assert db_module.get_user_preferences(bob) == {}
    assert db_module.get_user_preferences(carol) == {}

    monkeypatch.setattr(Config, "TIMEZONE", "")
    monkeypatch.setattr(worker, "_last_timezone_choice", None)
    assert worker._resolve_timezone(alice) == "Europe/Paris"
    assert worker._resolve_timezone(dave) == "Asia/Tokyo"
    assert worker._resolve_timezone(bob) == "UTC"  # corrupt prefs never fail

    monkeypatch.setattr(Config, "TIMEZONE", "America/Chicago")
    assert worker._resolve_timezone(alice) == "America/Chicago"  # explicit wins
    monkeypatch.setattr(Config, "TIMEZONE", "Not/AZone")
    with pytest.raises(ValueError, match="Unknown TIMEZONE"):
        worker._resolve_timezone(alice)


def test_worker_uses_preference_timezone_for_buckets(clean_db, monkeypatch):
    import phpserialize

    alice = _patch_worker_common(clean_db, monkeypatch, lambda since, exclude_uids=None: [])
    clean_db.execute(
        "UPDATE users SET preferences = %s WHERE user_id = %s",
        (phpserialize.dumps({"ai_inbox_timezone": "America/Chicago"}).decode("utf-8"), alice))
    # 2026-01-15T02:00Z is Jan 14 in Chicago but Jan 15 in UTC.
    monkeypatch.setattr(
        worker, "today_in_timezone",
        lambda tz=None: _real_today_in_timezone(
            tz, now=datetime(2026, 1, 15, 2, 0, tzinfo=timezone.utc)))
    due_chicago_today = clean_db.add_item_raw(
        alice, "due Jan 14", due_bucket="other", due_date=date(2026, 1, 14))
    due_chicago_tomorrow = clean_db.add_item_raw(
        alice, "due Jan 15", due_bucket="other", due_date=date(2026, 1, 15))

    worker.run_once()

    assert clean_db.get_item(due_chicago_today)["due_bucket"] == "today"
    assert clean_db.get_item(due_chicago_tomorrow)["due_bucket"] == "tomorrow"


def test_null_owner_inspection_helpers(clean_db):
    alice = clean_db.seed_user("alice@example.com")
    clean_db.seed_user("bob@example.com")
    clean_db.execute(
        "INSERT INTO ai_inbox_emails (user_id, uid, folder, subject, sender) "
        "VALUES (NULL,'100','INBOX','S','A'), (NULL,'200','Archive','S2','B')")
    clean_db.execute("INSERT INTO ai_inbox_items (user_id, title) VALUES (NULL,'legacy')")
    clean_db.execute("INSERT INTO ai_inbox_runs (user_id) VALUES (NULL)")

    assert db_module.count_roundcube_users() == 2
    assert db_module.null_user_row_counts() == {
        "ai_inbox_emails": 2, "ai_inbox_items": 1, "ai_inbox_runs": 1}
    assert db_module.null_owner_email_folders() == {"Archive": 1, "INBOX": 1}
    rows = db_module.get_null_owner_emails("INBOX")
    assert [(r["uid"], r["subject"], r["sender"]) for r in rows] == [("100", "S", "A")]
    assert db_module.get_null_owner_emails("Nope") == []
    assert alice  # silence linters; alice is the implicit owner in other tests


def test_claim_null_user_rows_deletes_duplicates(clean_db):
    alice = clean_db.seed_user("alice@example.com")
    bob = clean_db.seed_user("bob@example.com")
    clean_db.record_email(alice, "100", "INBOX", "Alice original", "a@x", None)
    clean_db.record_email(bob, "101", "INBOX", "Bob 101", "b@x", None)
    clean_db.execute(
        "INSERT INTO ai_inbox_emails (user_id, uid, folder, subject, sender) VALUES "
        "(NULL,'100','INBOX','Null duplicate of alice','n@x'),"
        "(NULL,'101','INBOX','Null 101 first','n@x'),"
        "(NULL,'101','INBOX','Null 101 second','n@x')")

    counts = db_module.claim_null_user_rows(alice)

    assert counts["ai_inbox_emails"] == 1  # only the kept 101 row
    assert counts["deleted_duplicate_emails"] == 2  # null-100 + second null-101
    rows = clean_db.query(
        "SELECT user_id, uid, subject FROM ai_inbox_emails ORDER BY user_id, uid, subject")
    assert [(r["user_id"], r["uid"], r["subject"]) for r in rows] == [
        (alice, "100", "Alice original"),
        (alice, "101", "Null 101 first"),
        (bob, "101", "Bob 101"),
    ]
    assert db_module.null_user_row_counts()["ai_inbox_emails"] == 0


def _setup_auto_worker(clean_db, monkeypatch, *, second_user=True, header_map=None,
                       header_error=None, fetch_impl=None):
    fetch_impl = fetch_impl or (lambda since, exclude_uids=None: [])
    alice = _patch_worker_common(clean_db, monkeypatch, fetch_impl, backfill="auto")
    if second_user:
        clean_db.seed_user("bob@example.com")
    header_calls = []

    def fake_headers(uids, batch_size=100, folder=None):
        header_calls.append(list(uids))
        if header_error:
            raise header_error
        wanted = {str(u) for u in uids}
        return {k: v for k, v in (header_map or {}).items() if k in wanted}

    monkeypatch.setattr(worker.imap_client, "fetch_email_headers", fake_headers)
    return alice, header_calls


def _insert_null(clean_db, uid, folder="INBOX", subject="Subject", sender="Sender <s@x>"):
    clean_db.execute(
        "INSERT INTO ai_inbox_emails (user_id, uid, folder, subject, sender) "
        "VALUES (NULL,%s,%s,%s,%s)", (uid, folder, subject, sender))


def _null_count(clean_db, table="ai_inbox_emails"):
    rows = clean_db.query(f"SELECT COUNT(*) AS c FROM {table} WHERE user_id IS NULL")
    return rows[0]["c"]


def test_auto_backfill_single_user_real_db(clean_db, monkeypatch):
    def fetch_impl(since, exclude_uids=None):
        return [] if "100" in (exclude_uids or set()) else [_email(100)]

    alice, header_calls = _setup_auto_worker(
        clean_db, monkeypatch, second_user=False, fetch_impl=fetch_impl)
    _insert_null(clean_db, "100", subject="Subject", sender="s@example.com")
    clean_db.execute("INSERT INTO ai_inbox_items (user_id, title) VALUES (NULL,'legacy')")
    clean_db.execute("INSERT INTO ai_inbox_runs (user_id) VALUES (NULL)")

    worker.run_once()

    assert header_calls == []  # single Roundcube user: no IMAP check needed
    assert _null_count(clean_db, "ai_inbox_emails") == 0
    assert _null_count(clean_db, "ai_inbox_items") == 0
    assert clean_db.query(
        "SELECT user_id FROM ai_inbox_emails WHERE uid='100'")[0]["user_id"] == alice
    # Claimed before processed was read: email 100 was not fetched/processed
    # again (the fake fetch returns [] once 100 is in the exclude set), so
    # the only active item is the claimed legacy one and no new item was added.
    items = db_module.get_active_items(alice)
    assert [i["title"] for i in items] == ["legacy"]
    processed = clean_db.query(
        "SELECT uid FROM ai_inbox_emails WHERE user_id=%s", (alice,))
    assert [r["uid"] for r in processed] == ["100"]


def test_auto_backfill_matching_mailbox_real_db_and_twice(clean_db, monkeypatch):
    alice, header_calls = _setup_auto_worker(
        clean_db, monkeypatch,
        header_map={"100": {"subject": "Subject 100", "sender": "Sender <s@example.com>"}})
    _insert_null(clean_db, "100", subject="Subject 100", sender="Sender <s@example.com>")
    _insert_null(clean_db, "999", subject="Gone", sender="Gone <g@x>")  # deleted: neither
    _insert_null(clean_db, "101", subject="", sender=None)               # both empty: neither
    clean_db.execute("INSERT INTO ai_inbox_items (user_id, title) VALUES (NULL,'legacy')")

    worker.run_once()
    assert _null_count(clean_db) == 0
    assert _null_count(clean_db, "ai_inbox_items") == 0
    assert clean_db.query(
        "SELECT user_id FROM ai_inbox_emails WHERE uid='100'")[0]["user_id"] == alice
    assert header_calls == [["100", "999"]]  # both-empty row not fetched

    worker.run_once()  # second run: no NULL rows => no IMAP header fetch
    assert header_calls == [["100", "999"]]


def test_auto_backfill_mismatch_and_mixed_claim_nothing(clean_db, monkeypatch):
    alice, _calls = _setup_auto_worker(
        clean_db, monkeypatch,
        header_map={
            "100": {"subject": "Other subject", "sender": "Sender <s@example.com>"},
            "101": {"subject": "Subject 101", "sender": "Sender <s@example.com>"},
        })
    _insert_null(clean_db, "100", subject="Subject 100", sender="Sender <s@example.com>")
    _insert_null(clean_db, "101", subject="Subject 101", sender="Sender <s@example.com>")

    worker.run_once()  # one match + one mismatch => claim nothing

    assert _null_count(clean_db) == 2
    assert clean_db.query(
        "SELECT COUNT(*) AS c FROM ai_inbox_emails WHERE user_id=%s", (alice,))[0]["c"] == 0


def test_auto_backfill_each_folder_checked_against_its_own_folder(clean_db, monkeypatch):
    """NULL rows in several folders are each verified against this
    mailbox's headers for that folder. The Archive row's UID is gone
    from the mailbox (counts as neither), the INBOX row matches, and
    nothing mismatches -- so the claim goes ahead."""
    alice, header_calls = _setup_auto_worker(
        clean_db, monkeypatch,
        header_map={"100": {"subject": "Subject 100", "sender": "Sender <s@example.com>"}})
    _insert_null(clean_db, "100", subject="Subject 100", sender="Sender <s@example.com>")
    _insert_null(clean_db, "200", folder="Archive", subject="Old", sender="Old <o@x>")

    worker.run_once()

    assert _null_count(clean_db) == 0
    # Both folders were checked (Archive first, sorted): each folder's
    # comparable UIDs fetched for that folder.
    assert header_calls == [["200"], ["100"]]
    assert alice


def test_auto_backfill_deleted_only_claims_nothing(clean_db, monkeypatch):
    alice, _calls = _setup_auto_worker(clean_db, monkeypatch, header_map={})
    _insert_null(clean_db, "999", subject="Gone", sender="Gone <g@x>")
    worker.run_once()
    assert _null_count(clean_db) == 1
    assert alice


def test_auto_backfill_imap_failure_fails_run(clean_db, monkeypatch):
    fetch_calls = []

    def fetch_impl(since, exclude_uids=None):
        fetch_calls.append(since)
        return []

    alice, _calls = _setup_auto_worker(
        clean_db, monkeypatch, header_error=RuntimeError("IMAP down"),
        fetch_impl=fetch_impl)
    _insert_null(clean_db, "100", subject="Subject 100", sender="Sender <s@example.com>")

    worker.run_once()

    assert _null_count(clean_db) == 1
    assert fetch_calls == []  # mail not processed without the claim
    runs = clean_db.query(
        "SELECT error FROM ai_inbox_runs WHERE user_id=%s ORDER BY id DESC LIMIT 1", (alice,))
    assert "IMAP down" in runs[0]["error"]


def test_auto_backfill_duplicate_null_row_deleted(clean_db, monkeypatch):
    alice, _calls = _setup_auto_worker(
        clean_db, monkeypatch,
        header_map={
            "100": {"subject": "Subject 100", "sender": "Sender <s@example.com>"},
            "101": {"subject": "Subject 101", "sender": "Sender <s@example.com>"},
        })
    # Alice already processed UID 100 (same mailbox email); the NULL row
    # for it duplicates that on claim and must be deleted, not fail.
    clean_db.record_email(alice, "100", "INBOX", "Alice original", "a@x", None)
    _insert_null(clean_db, "100", subject="Subject 100", sender="Sender <s@example.com>")
    _insert_null(clean_db, "101", subject="Subject 101", sender="Sender <s@example.com>")

    worker.run_once()

    assert _null_count(clean_db) == 0
    rows = clean_db.query(
        "SELECT uid, subject FROM ai_inbox_emails WHERE user_id=%s ORDER BY uid", (alice,))
    assert [(r["uid"], r["subject"]) for r in rows] == [
        ("100", "Alice original"), ("101", "Subject 101")]


def test_finish_run_truncates_long_error(clean_db):
    alice = clean_db.seed_user("alice@example.com")
    run_id = db_module.start_run(alice)
    # e.g. an IMAP abort embedding a huge SEARCH response: 50k chars must
    # not overflow the TEXT column (DataError 1406) and lose the run row.
    db_module.finish_run(run_id, 0, {}, error="x" * 50000, user_id=alice)
    row = clean_db.query(
        "SELECT error, finished_at FROM ai_inbox_runs WHERE id=%s", (run_id,))[0]
    assert row["finished_at"] is not None
    assert len(row["error"]) == db_module._MAX_RUN_ERROR_CHARS + len(" [truncated]")
    assert row["error"].endswith("[truncated]")


def test_prune_old_rows_runs_and_items(clean_db):
    alice = clean_db.seed_user("alice@example.com")
    bob = clean_db.seed_user("bob@example.com")
    old = TODAY - timedelta(days=400)
    recent = TODAY - timedelta(days=10)
    clean_db.execute(
        "INSERT INTO ai_inbox_runs (user_id, started_at) VALUES (%s,%s),(%s,%s),(%s,%s)",
        (alice, old, alice, recent, bob, old))
    clean_db.execute(
        "INSERT INTO ai_inbox_items (user_id, title, status, updated_at) VALUES "
        "(%s,'done old','completed',%s),(%s,'active old','active',%s),"
        "(%s,'cancel recent','cancelled',%s),(%s,'bob done old','completed',%s)",
        (alice, old, alice, old, alice, recent, bob, old))

    # All disabled (0): nothing pruned.
    assert db_module.prune_old_rows(
        alice, runs_days=0, items_days=0, emails_days=0, today=TODAY) == {
            "ai_inbox_runs": 0, "ai_inbox_items": 0, "ai_inbox_emails": 0}

    counts = db_module.prune_old_rows(
        alice, runs_days=90, items_days=365, emails_days=365, today=TODAY)

    assert counts["ai_inbox_runs"] == 1      # alice's old run only
    assert counts["ai_inbox_items"] == 1     # completed+old only
    titles = [r["title"] for r in clean_db.query(
        "SELECT title FROM ai_inbox_items WHERE user_id=%s ORDER BY title", (alice,))]
    assert titles == ["active old", "cancel recent"]  # active never pruned
    # Bob's rows are untouched (pruning is scoped to the resolved user).
    assert clean_db.query(
        "SELECT COUNT(*) AS c FROM ai_inbox_runs WHERE user_id=%s", (bob,))[0]["c"] == 1
    assert clean_db.query(
        "SELECT COUNT(*) AS c FROM ai_inbox_items WHERE user_id=%s", (bob,))[0]["c"] == 1


def test_prune_emails_keeps_watermark_and_recent(clean_db):
    alice = clean_db.seed_user("alice@example.com")
    old = TODAY - timedelta(days=400)
    recent = TODAY - timedelta(days=10)
    clean_db.execute(
        "INSERT INTO ai_inbox_emails (user_id, uid, folder, processed_at) VALUES "
        "(%s,'100','INBOX',%s),(%s,'200','INBOX',%s),(%s,'300','INBOX',%s),"
        "(%s,'50','Archive',%s),(NULL,'999','INBOX',%s)",
        (alice, old, alice, recent, alice, old, alice, old, old))

    counts = db_module.prune_old_rows(alice, emails_days=365, today=TODAY)

    # 100 deleted (old, below the INBOX watermark 300); 300 kept despite
    # its age (it IS the watermark); 200 kept (recent); 50 kept (Archive
    # watermark); the NULL-owner row is never touched.
    assert counts["ai_inbox_emails"] == 1
    rows = clean_db.query(
        "SELECT uid, folder FROM ai_inbox_emails WHERE user_id=%s "
        "ORDER BY folder, CAST(uid AS UNSIGNED)", (alice,))
    assert [(r["uid"], r["folder"]) for r in rows] == [
        ("50", "Archive"), ("200", "INBOX"), ("300", "INBOX")]
    assert clean_db.query(
        "SELECT COUNT(*) AS c FROM ai_inbox_emails WHERE user_id IS NULL")[0]["c"] == 1


# --------------------------------------------------------------------------
# Decision columns: migration, recording, lookups
# --------------------------------------------------------------------------

def test_migration_adds_decision_columns_together_on_existing_db(clean_db):
    """An existing (pre-decisions) database gains ALL decision columns in
    one init_db -- the plugin feature-detects them as a group. Old rows
    keep NULL decisions; legacy items get priority 'normal'."""
    _drop_ai_tables(clean_db)
    for stmt in OLD_INIT_DB_SCHEMA:
        clean_db.execute(stmt)
    clean_db.execute(
        "INSERT INTO ai_inbox_items (title, due_bucket, status) "
        "VALUES ('Legacy', 'today', 'active')")
    clean_db.execute(
        "INSERT INTO ai_inbox_emails (uid, folder, subject) "
        "VALUES ('42', 'INBOX', 'Old')")

    db_module.init_db()
    db_module.init_db()  # idempotent

    cols = {
        r["COLUMN_NAME"]: r for r in clean_db.query(
            "SELECT COLUMN_NAME, COLUMN_TYPE, IS_NULLABLE, COLUMN_DEFAULT "
            "FROM information_schema.COLUMNS "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'ai_inbox_emails'")
    }
    for name in ("message_id", "decision", "reason", "priority", "user_decision"):
        assert name in cols, name
        assert cols[name]["IS_NULLABLE"] == "YES"
    assert cols["message_id"]["COLUMN_TYPE"] == "varchar(998)"
    assert cols["decision"]["COLUMN_TYPE"] == "varchar(20)"
    assert cols["priority"]["COLUMN_TYPE"] == "varchar(10)"
    assert cols["user_decision"]["COLUMN_TYPE"] == "varchar(10)"

    item_cols = {
        r["COLUMN_NAME"]: r for r in clean_db.query(
            "SELECT COLUMN_NAME, COLUMN_TYPE, IS_NULLABLE, COLUMN_DEFAULT "
            "FROM information_schema.COLUMNS "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'ai_inbox_items'")
    }
    assert item_cols["priority"]["COLUMN_TYPE"] == "varchar(10)"
    assert item_cols["priority"]["IS_NULLABLE"] == "NO"
    assert "normal" in str(item_cols["priority"]["COLUMN_DEFAULT"])

    # The Message-ID lookup rides a prefix index (full 998 chars of
    # utf8mb4 cannot be indexed).
    idx_rows = clean_db.query(
        "SELECT COLUMN_NAME, SUB_PART FROM information_schema.STATISTICS "
        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'ai_inbox_emails' "
        "AND INDEX_NAME = 'idx_user_message_id' ORDER BY SEQ_IN_INDEX")
    assert [(r["COLUMN_NAME"], r["SUB_PART"]) for r in idx_rows] == [
        ("user_id", None), ("message_id", 191)]

    # Old rows: decisions stay NULL, legacy item defaults to normal.
    old_email = clean_db.query("SELECT * FROM ai_inbox_emails")[0]
    for name in ("message_id", "decision", "reason", "priority", "user_decision"):
        assert old_email[name] is None
    legacy = clean_db.query("SELECT * FROM ai_inbox_items")[0]
    assert legacy["priority"] == "normal"


def _decision_email(uid, folder, decision="track", priority="normal",
                    reason="Because", message_id=None, user_decision=None,
                    subject="Subject"):
    email = _email(uid, subject)
    email.update({
        "folder": folder, "decision": decision, "priority": priority,
        "reason": reason, "message_id": message_id,
        "user_decision": user_decision,
    })
    return email


def test_decisions_recorded_per_folder_and_user_decision_never_overwritten(clean_db):
    alice = clean_db.seed_user("alice@example.com")
    emails = [
        _decision_email(5, "INBOX", message_id="<m1@x>", user_decision=None),
        _decision_email(5, "Alert", decision="duplicate",
                        message_id="<m1@x>", user_decision=None),
    ]
    db_module.apply_actions_and_record_emails(
        [], emails, alice, Config.IMAP_FOLDER, today=TODAY)

    rows = clean_db.query(
        "SELECT folder, decision, reason, priority, message_id, user_decision "
        "FROM ai_inbox_emails WHERE user_id=%s ORDER BY folder", (alice,))
    assert [(r["folder"], r["decision"], r["message_id"]) for r in rows] == [
        ("Alert", "duplicate", "<m1@x>"), ("INBOX", "track", "<m1@x>")]
    assert rows[1]["reason"] == "Because"
    assert rows[1]["priority"] == "normal"

    # The plugin writes user_decision; a later worker re-record of the
    # same (folder, uid) must not change it (INSERT IGNORE wholesale).
    clean_db.execute(
        "UPDATE ai_inbox_emails SET user_decision='skip' "
        "WHERE user_id=%s AND folder='INBOX'", (alice,))
    db_module.apply_actions_and_record_emails(
        [], [_decision_email(5, "INBOX", user_decision="track")],
        alice, Config.IMAP_FOLDER, today=TODAY)
    assert clean_db.query(
        "SELECT user_decision FROM ai_inbox_emails "
        "WHERE user_id=%s AND folder='INBOX'", (alice,))[0]["user_decision"] == "skip"


def test_get_email_by_message_id_scoped_trimmed_and_latest(clean_db):
    alice = clean_db.seed_user("alice@example.com")
    bob = clean_db.seed_user("bob@example.com")
    db_module.apply_actions_and_record_emails(
        [], [_decision_email(5, "INBOX", message_id="<dup@x>")],
        alice, Config.IMAP_FOLDER, today=TODAY)
    db_module.apply_actions_and_record_emails(
        [], [_decision_email(9, "Alert", decision="skip", message_id="<dup@x>")],
        alice, Config.IMAP_FOLDER, today=TODAY)
    db_module.apply_actions_and_record_emails(
        [], [_decision_email(5, "INBOX", message_id="<dup@x>")],
        bob, Config.IMAP_FOLDER, today=TODAY)

    found = db_module.get_email_by_message_id(alice, "  <dup@x>  ")
    assert found is not None
    # Most recently processed row for THIS user wins.
    assert (found["folder"], found["uid"], found["decision"]) == \
        ("Alert", "9", "skip")
    # Another user's identical Message-ID is invisible.
    assert db_module.get_email_by_message_id(bob, "<dup@x>")["folder"] == "INBOX"
    assert db_module.get_email_by_message_id(alice, "<absent@x>") is None
    assert db_module.get_email_by_message_id(alice, "") is None
    assert db_module.get_email_by_message_id(alice, None) is None


def test_decided_examples_balanced_and_latest_first(clean_db):
    alice = clean_db.seed_user("alice@example.com")
    bob = clean_db.seed_user("bob@example.com")
    # 20 user-tracked, 5 user-skipped for alice; bob's row must not leak;
    # alice's undecided (NULL user_decision) row is excluded.
    for i in range(20):
        clean_db.execute(
            "INSERT INTO ai_inbox_emails (user_id, uid, folder, sender, "
            "subject, user_decision, processed_at) VALUES "
            "(%s,%s,'INBOX',%s,%s,'track',NOW() - INTERVAL %s DAY)",
            (alice, str(100 + i), f"track@{i}.x", f"T{i}", i))
    for i in range(5):
        clean_db.execute(
            "INSERT INTO ai_inbox_emails (user_id, uid, folder, sender, "
            "subject, user_decision, processed_at) VALUES "
            "(%s,%s,'INBOX',%s,%s,'skip',NOW() - INTERVAL %s DAY)",
            (alice, str(200 + i), f"skip@{i}.x", f"S{i}", i))
    clean_db.execute(
        "INSERT INTO ai_inbox_emails (user_id, uid, folder, sender, subject, "
        "user_decision) VALUES (%s,'300','INBOX','b@x','Bob track','track')",
        (bob,))
    clean_db.execute(
        "INSERT INTO ai_inbox_emails (user_id, uid, folder, sender, subject, "
        "user_decision) VALUES (%s,'400','INBOX','a@x','No verdict',NULL)",
        (alice,))

    examples = db_module.get_decided_email_examples(alice)
    decisions = [e["decision"] for e in examples]
    # Balanced 15 track + 5 skip, then topped up from the track side
    # with the remaining older tracks: all 25 decided rows, capped at 30.
    assert decisions.count("skip") == 5
    assert decisions.count("track") == 20
    assert len(examples) == 25
    assert all(set(e) == {"sender", "subject", "decision"} for e in examples)
    # Latest first within each decision group.
    track_subjects = [e["subject"] for e in examples if e["decision"] == "track"]
    assert track_subjects[0] == "T0"
    assert [e["subject"] for e in examples if e["decision"] == "skip"] == \
        ["S0", "S1", "S2", "S3", "S4"]
    assert db_module.get_decided_email_examples(alice, limit=0) == []


def test_add_and_update_set_priority_with_validation(clean_db):
    alice = clean_db.seed_user("alice@example.com")
    email = _decision_email(5, "INBOX")
    counts = db_module.apply_actions_and_record_emails(
        [{"op": "add", "title": "Urgent thing", "priority": "high",
          "source_folder": "INBOX", "source_uid": "5"},
         {"op": "add", "title": "Mystery priority", "priority": "urgent"}],
        [email], alice, Config.IMAP_FOLDER,
        valid_item_ids=set(), batch_uids={("INBOX", "5")}, today=TODAY)
    assert counts["added"] == 2
    items = {i["title"]: i for i in db_module.get_active_items(alice)}
    assert items["Urgent thing"]["priority"] == "high"
    assert items["Mystery priority"]["priority"] == "normal"  # invalid -> default

    counts = db_module.apply_actions_and_record_emails(
        [{"op": "update", "item_id": items["Urgent thing"]["id"],
          "priority": "low"}],
        [], alice, Config.IMAP_FOLDER,
        valid_item_ids={items["Urgent thing"]["id"]}, today=TODAY)
    assert counts["updated"] == 1
    item = [i for i in db_module.get_active_items(alice)
            if i["title"] == "Urgent thing"][0]
    assert item["priority"] == "low"


def test_add_for_plugin_inserted_item_updates_instead_of_duplicating(clean_db):
    """The plugin can insert items itself; an add for the same email
    (folder, uid) updates that item rather than creating a second."""
    alice = clean_db.seed_user("alice@example.com")
    plugin_item = clean_db.add_item_raw(
        alice, "Plugin's item", source_uid="5", source_folder="INBOX",
        source_subject="Original subject")

    counts = db_module.apply_actions_and_record_emails(
        [{"op": "add", "title": "Worker's richer title",
          "description": "details", "priority": "high",
          "source_folder": "INBOX", "source_uid": "5"}],
        [_decision_email(5, "INBOX")], alice, Config.IMAP_FOLDER,
        valid_item_ids={plugin_item}, batch_uids={("INBOX", "5")}, today=TODAY)

    assert counts == {"added": 0, "updated": 1, "cancelled": 0, "completed": 0}
    items = db_module.get_active_items(alice)
    assert len(items) == 1
    assert items[0]["id"] == plugin_item
    assert items[0]["title"] == "Worker's richer title"
    assert items[0]["priority"] == "high"


def test_none_op_applies_as_noop(clean_db):
    alice = clean_db.seed_user("alice@example.com")
    counts = db_module.apply_actions_and_record_emails(
        [{"op": "none", "source_folder": "INBOX", "source_uid": "5",
          "reason": "Already tracked"}],
        [_decision_email(5, "INBOX")], alice, Config.IMAP_FOLDER, today=TODAY)
    assert counts == {"added": 0, "updated": 0, "cancelled": 0, "completed": 0}
    assert db_module.get_active_items(alice) == []


def test_two_adds_for_one_email_create_two_items(clean_db):
    """Several adds for one email are all kept: the second add must not
    overwrite the item the first add just created in this batch."""
    alice = clean_db.seed_user("alice@example.com")
    counts = db_module.apply_actions_and_record_emails(
        [{"op": "add", "title": "First task",
          "source_folder": "INBOX", "source_uid": "5"},
         {"op": "add", "title": "Second task",
          "source_folder": "INBOX", "source_uid": "5"}],
        [_decision_email(5, "INBOX")], alice, Config.IMAP_FOLDER, today=TODAY)

    assert counts["added"] == 2 and counts["updated"] == 0
    assert [i["title"] for i in db_module.get_active_items(alice)] == [
        "First task", "Second task"]


def test_plugin_item_matched_once_second_add_creates_new_item(clean_db):
    """The add->update conversion matches items that existed before the
    batch, each at most once: with a plugin-inserted item present, the
    first add updates it and the second add creates its own item."""
    alice = clean_db.seed_user("alice@example.com")
    plugin_item = clean_db.add_item_raw(
        alice, "Plugin's item", source_uid="5", source_folder="INBOX")

    counts = db_module.apply_actions_and_record_emails(
        [{"op": "add", "title": "Worker title A",
          "source_folder": "INBOX", "source_uid": "5"},
         {"op": "add", "title": "Worker title B",
          "source_folder": "INBOX", "source_uid": "5"}],
        [_decision_email(5, "INBOX")], alice, Config.IMAP_FOLDER,
        valid_item_ids={plugin_item}, today=TODAY)

    assert counts["added"] == 1 and counts["updated"] == 1
    items = {i["id"]: i["title"] for i in db_module.get_active_items(alice)}
    assert items[plugin_item] == "Worker title A"  # pre-existing item updated
    assert "Worker title B" in items.values()      # second add inserted
    assert len(items) == 2


def test_update_after_in_chunk_complete_leaves_one_active_item(clean_db):
    """Spec example: an item is active; email 1 (none, item), email 2
    (complete), email 3 (update) -- all in one chunk. The validator
    turns email 3's update into an add (its item was already closed
    in this chunk), so applying the kept actions leaves exactly one
    active item -- the new one -- instead of a completed item plus
    an update that matched no active row."""
    alice = clean_db.seed_user("alice@example.com")
    item_id = clean_db.add_item_raw(alice, "Disk full")

    tracked = [
        _decision_email(1, "INBOX", subject="FIRING: disk full"),
        _decision_email(2, "INBOX", subject="RESOLVED: disk full"),
        _decision_email(3, "INBOX", subject="FIRING: disk full"),
    ]
    decisions = {
        worker._email_key(e): {"decision": "track", "priority": "normal",
                               "reason": "r"}
        for e in tracked}
    actions = [
        {"op": "none", "item_id": item_id, "source_uid": "1",
         "reason": "Same alert still tracked"},
        {"op": "complete", "item_id": item_id, "source_uid": "2"},
        {"op": "update", "item_id": item_id, "source_uid": "3",
         "title": "Disk full again", "priority": "high"},
    ]
    kept = worker._validate_reconcile_actions(
        actions, tracked, db_module.get_active_items(alice), set(), decisions)

    assert all(d["decision"] == "track" for d in decisions.values())
    db_module.apply_actions_and_record_emails(
        kept, tracked, alice, Config.IMAP_FOLDER,
        valid_item_ids={item_id}, batch_uids={"1", "2", "3"}, today=TODAY)

    assert clean_db.get_item(item_id)["status"] == "completed"
    active = db_module.get_active_items(alice)
    assert [i["title"] for i in active] == ["Disk full again"]
    assert active[0]["priority"] == "high"


def test_worker_applies_plugin_examples_without_duplicate_or_reopen(
        clean_db, monkeypatch):
    """End to end with real PHP-serialized preferences: a track entry
    records the email (user_decision=track) but creates no second
    item and does not reopen the plugin's completed one; a skip entry
    records skip; the LLM is never called; the preference key is
    left untouched."""
    import phpserialize

    plugin_emails = [
        {"decision": "track", "sender": "s@example.com",
         "subject": "Plan offsite", "message_id": "<p1@x>", "uid": "100",
         "folder": "INBOX"},
        {"decision": "skip", "sender": "s@example.com", "subject": "Sale",
         "message_id": "", "uid": "101", "folder": "INBOX"},
    ]
    prefs = phpserialize.dumps(
        {"ai_inbox_examples": plugin_emails}).decode("utf-8")

    tracked = _email(100, subject="Plan offsite")
    tracked["message_id"] = "<p1@x>"
    skipped = _email(101, subject="Sale")
    fetched = [tracked, skipped]

    def fetch(since, exclude_uids=None):
        exclude = {str(u) for u in (exclude_uids or set())}
        return [e for e in fetched if str(e["uid"]) not in exclude]

    alice = _patch_worker_common(clean_db, monkeypatch, fetch)
    clean_db.execute(
        "UPDATE users SET preferences = %s WHERE user_id = %s",
        (prefs, alice))
    # The item the plugin created for the track entry; the user has
    # since completed it.
    item_id = clean_db.add_item_raw(
        alice, "Plan offsite", status="completed", source_uid="100",
        source_folder="INBOX", source_subject="Plan offsite")

    calls = {"triage": 0, "reconcile": 0}

    def fake_triage(emails, **kwargs):
        calls["triage"] += 1
        return {}

    def fake_reconcile(tracked_emails, items, today=None, timezone_name=None):
        calls["reconcile"] += 1
        return ([], set())

    monkeypatch.setattr(worker.llm_client, "triage_emails", fake_triage)
    monkeypatch.setattr(worker.llm_client, "reconcile_actions", fake_reconcile)

    worker.run_once()

    assert calls == {"triage": 0, "reconcile": 0}
    rows = clean_db.query(
        "SELECT uid, decision, user_decision FROM ai_inbox_emails "
        "WHERE user_id = %s ORDER BY uid", (alice,))
    assert [(r["uid"], r["decision"], r["user_decision"]) for r in rows] == [
        ("100", "track", "track"), ("101", "skip", "skip")]
    items = clean_db.query(
        "SELECT id, status FROM ai_inbox_items WHERE user_id = %s", (alice,))
    assert len(items) == 1                      # no second item
    assert items[0]["id"] == item_id
    assert items[0]["status"] == "completed"    # not reopened
    # The worker never writes the preference key.
    saved = worker._parse_plugin_examples(
        db_module.get_user_preferences(alice)["ai_inbox_examples"])
    assert [e["decision"] for e in saved] == ["track", "skip"]
